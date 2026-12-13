import hashlib
import math
import threading
import warnings
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from .models import AppRelease, AppReleaseChunk

User = get_user_model()

CHUNK = 8
MAX_APK = 1024
LATEST_URL = "/api/app/android/latest/"
LATEST_APK_URL = "/api/app/android/latest/apk/"
PUBLISH_URL = "/api/app/android/releases/"


def apk_url(version_code):
    return f"/api/app/android/releases/{version_code}/apk/"


def fake_apk(payload=b"hello android release bytes"):
    return b"PK\x03\x04" + payload


def read_body(response):
    """Consume a StreamingHttpResponse over an async iterator synchronously.

    Django warns that it has to consume the async iterator to serve it
    synchronously; that only happens in the sync test client.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore", message="StreamingHttpResponse must consume asynchronous"
        )
        return b"".join(response)


def grant_publish(user):
    user.user_permissions.add(
        Permission.objects.get(
            codename="add_apprelease", content_type__app_label="app_releases"
        )
    )


@override_settings(APP_RELEASE_CHUNK_BYTES=CHUNK, APP_RELEASE_MAX_APK_BYTES=MAX_APK)
class AppReleaseAPITests(APITestCase):
    def setUp(self):
        self.publisher = User.objects.create_user(
            username="publisher", email="publisher@example.com", password="pw123456!"
        )
        grant_publish(self.publisher)
        self.user = User.objects.create_user(
            username="ordinary", email="ordinary@example.com", password="pw123456!"
        )
        self.admin = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="pw123456!"
        )

    def publish(self, version_code, apk=None, as_user=None, **fields):
        apk = fake_apk() if apk is None else apk
        self.client.force_authenticate(as_user or self.publisher)
        data = {
            "version_code": version_code,
            "version_name": fields.pop("version_name", f"1.0.{version_code}"),
            "notes": fields.pop("notes", "Fixes reminders"),
            **fields,
        }
        if apk is not False:
            data["apk"] = SimpleUploadedFile("app.apk", apk)
        response = self.client.post(PUBLISH_URL, data, format="multipart")
        self.client.force_authenticate(None)
        return response

    def assert_no_release_written(self, count=0):
        self.assertEqual(AppRelease.objects.count(), count)

    # 1
    def test_nothing_published(self):
        self.assertEqual(
            self.client.get(LATEST_URL).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.get(LATEST_APK_URL).status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.get(apk_url(1)).status_code, status.HTTP_404_NOT_FOUND
        )

    # 2
    def test_publish_stores_release_and_chunks(self):
        apk = fake_apk(b"x" * 37)
        response = self.publish(7, apk=apk)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        body = response.json()
        self.assertEqual(body["version_code"], 7)
        self.assertEqual(body["version_name"], "1.0.7")
        self.assertEqual(body["notes"], "Fixes reminders")
        self.assertEqual(body["size"], len(apk))
        self.assertEqual(body["sha256"], hashlib.sha256(apk).hexdigest())
        self.assertIn("created_at", body)
        self.assertNotIn("update", body)

        release = AppRelease.objects.get(version_code=7)
        expected_chunks = math.ceil(len(apk) / CHUNK)
        self.assertEqual(release.chunk_count, expected_chunks)
        self.assertEqual(release.chunks.count(), expected_chunks)
        self.assertEqual(release.published_by, self.publisher)
        stored = b"".join(
            bytes(c.data) for c in release.chunks.order_by("index").only("data")
        )
        self.assertEqual(stored, apk)

    # 3
    def test_latest_update_flag(self):
        self.publish(7)
        cases = {"6": True, "7": False, "8": False}
        for installed, expected in cases.items():
            response = self.client.get(LATEST_URL, {"version_code": installed})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertIs(response.json()["update"], expected, installed)
            self.assertEqual(response["Cache-Control"], "no-store")

        response = self.client.get(LATEST_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertIs(body["update"], True)
        self.assertEqual(body["version_code"], 7)
        self.assertEqual(
            set(body),
            {
                "version_code",
                "version_name",
                "sha256",
                "size",
                "notes",
                "created_at",
                "update",
            },
        )

        for bad in ["-1", "abc", "1.5", ""]:
            response = self.client.get(LATEST_URL, {"version_code": bad})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, bad)

    # 4
    def test_download_returns_exact_bytes_and_headers(self):
        apk = fake_apk(b"0123456789" * 5)
        self.publish(7, apk=apk, version_name="1.0.0-ab12cd3")

        response = self.client.get(
            apk_url(7), HTTP_ACCEPT="application/vnd.android.package-archive"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.streaming)
        self.assertEqual(read_body(response), apk)
        self.assertEqual(
            response["Content-Type"], "application/vnd.android.package-archive"
        )
        self.assertEqual(response["Content-Length"], str(len(apk)))
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="rutineret-1.0.0-ab12cd3.apk"',
        )
        self.assertEqual(response["ETag"], f'"{hashlib.sha256(apk).hexdigest()}"')
        self.assertEqual(
            response["Cache-Control"], "public, max-age=31536000, immutable"
        )
        self.assertNotIn("Accept-Ranges", response)

    def test_download_answers_304_for_matching_etag(self):
        apk = fake_apk(b"cached bytes")
        self.publish(7, apk=apk)
        etag = f'"{hashlib.sha256(apk).hexdigest()}"'

        for header in (etag, f"W/{etag}", f'"other", {etag}', "*"):
            for method in (self.client.get, self.client.head):
                response = method(apk_url(7), HTTP_IF_NONE_MATCH=header)
                self.assertEqual(
                    response.status_code, status.HTTP_304_NOT_MODIFIED, header
                )
                self.assertFalse(response.streaming)
                self.assertEqual(response.content, b"")
                self.assertNotIn("Content-Length", response)
                self.assertEqual(response["ETag"], etag)
                self.assertEqual(
                    response["Cache-Control"], "public, max-age=31536000, immutable"
                )

        response = self.client.get(apk_url(7), HTTP_IF_NONE_MATCH='"other"')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(read_body(response), apk)

    def test_head_sends_headers_without_reading_chunks(self):
        apk = fake_apk(b"head bytes")
        self.publish(7, apk=apk)
        with mock.patch(
            "app_releases.services.iter_apk_chunks",
            side_effect=AssertionError("chunks read"),
        ):
            response = self.client.head(apk_url(7))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, b"")
        self.assertEqual(response["Content-Length"], str(len(apk)))
        self.assertEqual(
            response["Content-Type"], "application/vnd.android.package-archive"
        )
        self.assertEqual(response["ETag"], f'"{hashlib.sha256(apk).hexdigest()}"')

    def test_admin_list_shows_releases(self):
        self.publish(7)
        self.client.force_login(self.admin)
        response = self.client.get("/admin/app_releases/apprelease/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertContains(response, "1.0.7")
        self.assertContains(response, "bytes")

    # 5
    def test_latest_apk_redirects_to_versioned_url(self):
        self.publish(7)
        self.publish(9)
        response = self.client.get(LATEST_APK_URL)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], apk_url(9))
        self.assertEqual(response["Cache-Control"], "no-store")

    # 6
    def test_publish_guards(self):
        response = self.client.post(
            PUBLISH_URL,
            {
                "version_code": 1,
                "version_name": "1",
                "apk": SimpleUploadedFile("a.apk", fake_apk()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        response = self.publish(1, as_user=self.user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_no_release_written()

        response = self.publish(1, as_user=self.admin)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(AppRelease.objects.get().published_by, self.admin)

    def test_publish_with_real_jwt(self):
        access = RefreshToken.for_user(self.publisher).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        response = self.client.post(
            PUBLISH_URL,
            {
                "version_code": 3,
                "version_name": "1.0.3",
                "apk": SimpleUploadedFile("a.apk", fake_apk()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["notes"], "")

    # 7
    def test_conflicts_leave_nothing_behind(self):
        self.publish(7)
        chunks_before = AppReleaseChunk.objects.count()

        response = self.publish(7, apk=fake_apk(b"other bytes"))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        body = response.json()
        self.assertEqual(body["code"], "version_taken")
        self.assertIn("7", body["detail"])
        # The stored release, so a retry after a lost reply can tell whether
        # its first attempt committed.
        stored = AppRelease.objects.get(version_code=7)
        self.assertEqual(body["sha256"], stored.sha256)
        self.assertEqual(body["sha256"], hashlib.sha256(fake_apk()).hexdigest())
        self.assertEqual(body["version_name"], "1.0.7")

        response = self.publish(6)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "version_not_newer")
        self.assertNotIn("sha256", response.json())
        self.assertEqual(
            response.json()["detail"], "version code 6 is below the latest, 7"
        )

        self.assert_no_release_written(count=1)
        self.assertEqual(AppReleaseChunk.objects.count(), chunks_before)

    def test_taken_code_that_is_no_longer_latest_reports_version_taken(self):
        apk = fake_apk(b"seven")
        self.publish(7, apk=apk)
        self.publish(8)

        response = self.publish(7, apk=apk)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        body = response.json()
        self.assertEqual(body["code"], "version_taken")
        self.assertEqual(body["sha256"], hashlib.sha256(apk).hexdigest())
        self.assertEqual(body["version_name"], "1.0.7")
        self.assert_no_release_written(count=2)

    # 8
    def test_validation_errors(self):
        cases = [
            ("missing apk", {"apk": False}),
            ("empty file", {"apk": b""}),
            ("not a zip", {"apk": b"MZ\x90\x00 not an apk"}),
            ("space in name", {"version_name": "a b"}),
            ("quote in name", {"version_name": 'x"y'}),
            ("name too long", {"version_name": "a" * 65}),
            ("notes too long", {"notes": "n" * 2001}),
        ]
        for label, overrides in cases:
            response = self.publish(5, **overrides)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, label)

        for version_code in [0, -1, 2_100_000_001, "abc"]:
            response = self.publish(version_code)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, version_code
            )
        self.assert_no_release_written()

    # 9
    def test_too_large_file(self):
        response = self.publish(5, apk=fake_apk(b"x" * MAX_APK))
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        self.assert_no_release_written()

        response = self.publish(5, apk=fake_apk(b"x" * (MAX_APK - 4)))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_too_large_content_length_is_refused_before_multipart_parsing(self):
        # The server has the body already; this only avoids the parser writing
        # a second copy of the upload.
        self.client.force_authenticate(self.publisher)
        with mock.patch(
            "rest_framework.parsers.MultiPartParser.parse",
            side_effect=AssertionError("body was parsed"),
        ) as parse:
            response = self.client.post(
                PUBLISH_URL,
                {
                    "version_code": 5,
                    "version_name": "1",
                    "apk": SimpleUploadedFile("a.apk", fake_apk()),
                },
                format="multipart",
                CONTENT_LENGTH=str(MAX_APK + 1024 * 1024 + 1),
            )
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        parse.assert_not_called()
        self.assert_no_release_written()

    # 10
    def test_failed_chunk_insert_rolls_back_everything(self):
        real_create = AppReleaseChunk.objects.create
        calls = {"n": 0}

        def failing_create(**kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("disk full")
            return real_create(**kwargs)

        self.client.force_authenticate(self.publisher)
        with mock.patch.object(
            AppReleaseChunk.objects, "create", side_effect=failing_create
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    PUBLISH_URL,
                    {
                        "version_code": 5,
                        "version_name": "1",
                        "apk": SimpleUploadedFile("a.apk", fake_apk(b"x" * 40)),
                    },
                    format="multipart",
                )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(AppRelease.objects.count(), 0)
        self.assertEqual(AppReleaseChunk.objects.count(), 0)

    # 11
    def test_retention_keeps_two_newest(self):
        apks = {code: fake_apk(f"release {code}".encode() * 3) for code in (1, 2, 3)}
        for code, apk in apks.items():
            self.assertEqual(
                self.publish(code, apk=apk).status_code, status.HTTP_201_CREATED
            )

        first = AppRelease.objects.get(version_code=1)
        self.assertIsNotNone(first.pruned_at)
        self.assertEqual(first.chunks.count(), 0)
        response = self.client.get(apk_url(1))
        self.assertEqual(response.status_code, status.HTTP_410_GONE)
        self.assertIn("detail", response.json())

        for code in (2, 3):
            release = AppRelease.objects.get(version_code=code)
            self.assertIsNone(release.pruned_at)
            response = self.client.get(apk_url(code))
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(read_body(response), apks[code])

        # Pruning is not repeated for already pruned releases.
        pruned_at = first.pruned_at
        self.publish(4)
        first.refresh_from_db()
        self.assertEqual(first.pruned_at, pruned_at)
        self.assertIsNotNone(AppRelease.objects.get(version_code=2).pruned_at)

    def test_download_stops_when_chunks_vanish(self):
        apk = fake_apk(b"y" * 30)
        self.publish(7, apk=apk)
        response = self.client.get(apk_url(7))
        AppReleaseChunk.objects.filter(release__version_code=7, index__gte=2).delete()
        self.assertEqual(read_body(response), apk[: 2 * CHUNK])

    # 12
    def test_garbage_bearer_token_is_ignored_on_public_routes(self):
        self.publish(7)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer x")
        self.assertEqual(self.client.get(LATEST_URL).status_code, status.HTTP_200_OK)
        response = self.client.get(apk_url(7))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        read_body(response)
        self.assertEqual(
            self.client.get(LATEST_APK_URL).status_code, status.HTTP_302_FOUND
        )

    # 14
    def test_schema_lists_the_paths(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/schema/", {"format": "json"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        paths = response.json()["paths"]
        for path in (
            LATEST_URL,
            LATEST_APK_URL,
            PUBLISH_URL,
            "/api/app/android/releases/{version_code}/apk/",
        ):
            self.assertIn(path, paths)
        self.assertIn("LatestAppRelease", response.json()["components"]["schemas"])


# 13
@skipUnless(connection.vendor == "postgresql", "needs PostgreSQL advisory locks")
@override_settings(APP_RELEASE_CHUNK_BYTES=CHUNK, APP_RELEASE_MAX_APK_BYTES=MAX_APK)
class ConcurrentPublishTests(TransactionTestCase):
    def test_same_version_code_twice_at_once(self):
        publisher = User.objects.create_user(
            username="publisher", email="publisher@example.com", password="pw123456!"
        )
        grant_publish(publisher)
        barrier = threading.Barrier(2)
        statuses = []

        def publish(payload):
            try:
                client = APIClient()
                client.force_authenticate(publisher)
                barrier.wait()
                response = client.post(
                    PUBLISH_URL,
                    {
                        "version_code": 5,
                        "version_name": "1.0.5",
                        "apk": SimpleUploadedFile("a.apk", fake_apk(payload * 20)),
                    },
                    format="multipart",
                )
                statuses.append(response.status_code)
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=publish, args=(payload,))
            for payload in (b"a", b"b")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(
            sorted(statuses), [status.HTTP_201_CREATED, status.HTTP_409_CONFLICT]
        )
        self.assertEqual(AppRelease.objects.filter(version_code=5).count(), 1)
        release = AppRelease.objects.get(version_code=5)
        self.assertEqual(release.chunks.count(), release.chunk_count)

    def test_lower_and_higher_code_at_once_never_store_lower_after_higher(self):
        publisher = User.objects.create_user(
            username="publisher", email="publisher@example.com", password="pw123456!"
        )
        grant_publish(publisher)

        for round_ in range(6):
            low, high = 10 * round_ + 1, 10 * round_ + 2
            barrier = threading.Barrier(2)
            statuses = {}

            def publish(version_code, barrier=barrier, statuses=statuses):
                try:
                    client = APIClient()
                    client.force_authenticate(publisher)
                    barrier.wait()
                    response = client.post(
                        PUBLISH_URL,
                        {
                            "version_code": version_code,
                            "version_name": f"1.0.{version_code}",
                            "apk": SimpleUploadedFile(
                                "a.apk", fake_apk(b"%d" % version_code * 20)
                            ),
                        },
                        format="multipart",
                    )
                    statuses[version_code] = (
                        response.status_code,
                        response.json().get("code"),
                    )
                finally:
                    connections.close_all()

            threads = [
                threading.Thread(target=publish, args=(code,)) for code in (low, high)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            # The higher code always wins.
            self.assertEqual(statuses[high], (status.HTTP_201_CREATED, None))
            stored_high = AppRelease.objects.get(version_code=high)
            if statuses[low][0] == status.HTTP_201_CREATED:
                # Allowed only if the lower one committed first.
                stored_low = AppRelease.objects.get(version_code=low)
                self.assertLess(stored_low.id, stored_high.id)
            else:
                self.assertEqual(
                    statuses[low], (status.HTTP_409_CONFLICT, "version_not_newer")
                )
                self.assertFalse(AppRelease.objects.filter(version_code=low).exists())

        # No release was ever stored after a higher one.
        codes_in_insert_order = list(
            AppRelease.objects.order_by("id").values_list("version_code", flat=True)
        )
        self.assertEqual(codes_in_insert_order, sorted(codes_in_insert_order))
