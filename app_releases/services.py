"""Publishing and reading Android releases.

All handling of the APK bytes lives here, so moving them to object storage
later touches only this module.
"""

import hashlib
import logging

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from .models import AppRelease, AppReleaseChunk

logger = logging.getLogger(__name__)

# Key of the transaction-level advisory lock that serializes publishes on
# PostgreSQL, so the "is it newer" check and retention see every committed
# release. Any fixed 64-bit value works; this one is "apprels" in ASCII.
PUBLISH_ADVISORY_LOCK_KEY = 0x61707072656C73


class ReleaseConflictError(Exception):
    """The version code cannot be published; code is the API error code."""

    def __init__(self, code, detail, release=None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        # The already published release, for version_taken: a publisher whose
        # earlier attempt committed but lost its reply can compare sha256.
        self.release = release


def latest_release():
    """The newest release, or None when nothing is published."""
    return AppRelease.objects.order_by("-version_code").first()


def publish_release(file, version_code, version_name, notes, user):
    """Store an uploaded APK as a new release, in one transaction.

    Raises ReleaseConflictError when version_code is already published or below
    the newest release.
    """
    chunk_bytes = settings.APP_RELEASE_CHUNK_BYTES

    digest = hashlib.sha256()
    size = 0
    for chunk in _read_chunks(file, chunk_bytes):
        digest.update(chunk)
        size += len(chunk)
    sha256 = digest.hexdigest()

    try:
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(%s)", [PUBLISH_ADVISORY_LOCK_KEY]
                    )

            # A taken code wins over "not newer", even when it is no longer
            # the latest: a retry after a lost reply must get the stored sha256.
            existing = AppRelease.objects.filter(version_code=version_code).first()
            if existing is not None:
                raise _version_taken(existing)

            latest = latest_release()
            if latest is not None:
                if latest.version_code > version_code:
                    raise ReleaseConflictError(
                        "version_not_newer",
                        f"version code {version_code} is below the latest, "
                        f"{latest.version_code}",
                    )

            release = AppRelease.objects.create(
                version_code=version_code,
                version_name=version_name,
                sha256=sha256,
                size=size,
                chunk_count=0,
                notes=notes,
                published_by=user,
            )

            index = 0
            for chunk in _read_chunks(file, chunk_bytes):
                AppReleaseChunk.objects.create(release=release, index=index, data=chunk)
                index += 1
            release.chunk_count = index
            release.save(update_fields=["chunk_count"])

            _prune_old_releases()
    except IntegrityError as exc:
        # Backstop for the unique version code if the advisory lock is ever
        # bypassed (or on SQLite, where it is not taken).
        existing = AppRelease.objects.filter(version_code=version_code).first()
        if existing is not None:
            raise _version_taken(existing) from exc
        raise

    logger.info(
        "published android release version_code=%s size=%s by=%s",
        version_code,
        size,
        getattr(user, "pk", None),
    )
    return release


def _version_taken(release):
    return ReleaseConflictError(
        "version_taken",
        f"version code {release.version_code} is already published",
        release=release,
    )


def _read_chunks(file, chunk_bytes):
    """Yield the file from the start in chunk_bytes pieces (the last shorter).

    Reads with read(n) rather than UploadedFile.chunks(), which yields an
    in-memory upload as one piece; the stored chunk size must not depend on
    how Django buffered the upload.
    """
    file.seek(0)
    while chunk := file.read(chunk_bytes):
        yield chunk


def _prune_old_releases():
    """Delete the bytes of all but the newest APP_RELEASE_KEEP_APKS releases."""
    keep = settings.APP_RELEASE_KEEP_APKS
    old_ids = list(
        AppRelease.objects.order_by("-version_code").values_list("id", flat=True)[keep:]
    )
    to_prune = list(
        AppRelease.objects.filter(id__in=old_ids, pruned_at__isnull=True).values_list(
            "id", flat=True
        )
    )
    if not to_prune:
        return
    AppReleaseChunk.objects.filter(release_id__in=to_prune).delete()
    AppRelease.objects.filter(id__in=to_prune).update(pruned_at=timezone.now())


def _read_chunk(release_id, index):
    data = (
        AppReleaseChunk.objects.filter(release_id=release_id, index=index)
        .values_list("data", flat=True)
        .first()
    )
    # Under ASGI the request keeps its DB connection until the response is
    # finished; a slow download must not hold a Postgres connection for
    # minutes, so give it back after every chunk. Inside a transaction (tests)
    # the connection must stay.
    if not connection.in_atomic_block:
        connection.close()
    return data


async def iter_apk_chunks(release_id, chunk_count):
    """Stream a release's APK bytes, one chunk in memory at a time.

    Async so Django's ASGI handler streams it instead of collecting a sync
    iterator into memory first. Stops early if a chunk has been pruned
    meanwhile; the response is then shorter than Content-Length and clients
    fail their size/sha256 check and retry.
    """
    for index in range(chunk_count):
        data = await sync_to_async(_read_chunk)(release_id, index)
        if data is None:
            logger.warning(
                "android release %s chunk %s vanished during download",
                release_id,
                index,
            )
            return
        yield bytes(data)
