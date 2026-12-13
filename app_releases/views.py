import re

from django.conf import settings
from django.http import (
    HttpResponse,
    HttpResponseNotModified,
    HttpResponseRedirect,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.http import parse_etags
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import permissions, status
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import AppRelease
from .permissions import CanPublishAppRelease
from .serializers import (
    AppReleaseSerializer,
    LatestAppReleaseSerializer,
    PublishAppReleaseSerializer,
)

APK_CONTENT_TYPE = "application/vnd.android.package-archive"
# Room for the multipart boundaries and the small form fields around the APK.
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
VERSION_CODE_PATTERN = re.compile(r"[0-9]{1,10}")


class Gone(APIException):
    status_code = status.HTTP_410_GONE
    default_detail = "This release is no longer available; download the latest."
    default_code = "gone"


class IgnoreClientContentNegotiation(BaseContentNegotiation):
    """Answer errors as JSON whatever the client accepts.

    Download clients send Accept headers such as the APK media type, which no
    renderer offers; without this DRF would answer 406 instead of the APK.
    """

    def select_parser(self, request, parsers):
        return parsers[0]

    def select_renderer(self, request, renderers, format_suffix=None):
        return (renderers[0], renderers[0].media_type)


class PublicAppReleaseView(APIView):
    # No authentication at all, not just AllowAny: the clients send a Bearer
    # token when they have one, and an expired token would otherwise turn
    # these public endpoints into a 401.
    authentication_classes = []
    permission_classes = [permissions.AllowAny]


class LatestAndroidReleaseView(PublicAppReleaseView):
    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="version_code",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="The caller's installed versionCode; decides `update`.",
            )
        ],
        responses={
            200: LatestAppReleaseSerializer,
            400: OpenApiResponse(description="version_code is not an integer >= 0"),
            404: OpenApiResponse(description="Nothing is published"),
        },
        summary="Latest Android release",
        description="The newest published Android release and whether the "
        "caller's version should update to it. Public.",
    )
    def get(self, request):
        installed = request.query_params.get("version_code")
        if installed is not None:
            if not VERSION_CODE_PATTERN.fullmatch(installed):
                raise ValidationError(
                    {"version_code": "Must be an integer greater than or equal to 0."}
                )
            installed = int(installed)

        release = services.latest_release()
        if release is None:
            raise NotFound("No Android release is published.")

        serializer = LatestAppReleaseSerializer(
            release, context={"installed_version_code": installed}
        )
        return Response(serializer.data, headers={"Cache-Control": "no-store"})


class AndroidApkDownloadView(PublicAppReleaseView):
    content_negotiation_class = IgnoreClientContentNegotiation

    @extend_schema(
        responses={
            (200, APK_CONTENT_TYPE): OpenApiTypes.BINARY,
            304: OpenApiResponse(description="If-None-Match matched the ETag"),
            404: OpenApiResponse(description="No release with this version code"),
            410: OpenApiResponse(
                description="The release's APK was removed by retention"
            ),
        },
        summary="Download an Android release",
        description="The APK of one release. The bytes behind a version code "
        "never change, so the response is cacheable forever. Public.",
    )
    def get(self, request, version_code):
        release = get_object_or_404(AppRelease, version_code=version_code)
        if release.pruned_at is not None:
            raise Gone()

        etag = f'"{release.sha256}"'
        if _etag_matches(request, etag):
            response = HttpResponseNotModified()
        elif request.method == "HEAD":
            response = HttpResponse(content_type=APK_CONTENT_TYPE)
        else:
            response = StreamingHttpResponse(
                services.iter_apk_chunks(release.id, release.chunk_count),
                content_type=APK_CONTENT_TYPE,
            )
        if response.status_code == status.HTTP_200_OK:
            response["Content-Length"] = str(release.size)
            response["Content-Disposition"] = (
                f'attachment; filename="rutineret-{release.version_name}.apk"'
            )
        response["ETag"] = etag
        response["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _etag_matches(request, etag):
    header = request.headers.get("If-None-Match")
    if not header:
        return False
    candidates = parse_etags(header)
    # Weak comparison, as RFC 9110 prescribes for If-None-Match.
    return "*" in candidates or any(
        candidate.removeprefix("W/") == etag for candidate in candidates
    )


class LatestAndroidApkView(PublicAppReleaseView):
    content_negotiation_class = IgnoreClientContentNegotiation

    @extend_schema(
        responses={
            302: OpenApiResponse(description="Redirect to the latest release's APK"),
            404: OpenApiResponse(description="Nothing is published"),
        },
        summary="Download the latest Android release",
        description="A stable link to share; redirects to the versioned APK URL. "
        "Public.",
    )
    def get(self, request):
        release = services.latest_release()
        if release is None:
            raise NotFound("No Android release is published.")
        response = HttpResponseRedirect(
            reverse(
                "app_releases:android_release_apk",
                kwargs={"version_code": release.version_code},
            )
        )
        response["Cache-Control"] = "no-store"
        return response


class PayloadTooLarge(APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = "The APK is too large."
    default_code = "too_large"


class PublishAndroidReleaseView(APIView):
    permission_classes = [CanPublishAppRelease]
    parser_classes = [MultiPartParser]

    @extend_schema(
        request={"multipart/form-data": PublishAppReleaseSerializer},
        responses={
            201: AppReleaseSerializer,
            400: OpenApiResponse(description="Invalid or missing field or APK"),
            401: OpenApiResponse(description="Not authenticated"),
            403: OpenApiResponse(
                description="Missing permission app_releases.add_apprelease"
            ),
            409: OpenApiResponse(
                description="code version_taken (already published; the body "
                "also carries the stored release's version_name and sha256) or "
                "version_not_newer (below the latest release)"
            ),
            413: OpenApiResponse(description="The APK is too large"),
        },
        summary="Publish an Android release",
        description="Upload a signed APK as a new release. Requires the "
        "app_releases.add_apprelease permission.",
    )
    def post(self, request):
        max_bytes = settings.APP_RELEASE_MAX_APK_BYTES

        # Checked before request.data is touched. The server has already
        # received the body by now (under ASGI Django spools it to a temp file
        # before the view runs), so this does not save that upload; it saves
        # the multipart parser writing a second copy of the APK to disk.
        try:
            content_length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            content_length = 0
        if content_length > max_bytes + MULTIPART_OVERHEAD_BYTES:
            raise PayloadTooLarge()

        apk = request.FILES.get("apk")
        if apk is not None and apk.size > max_bytes:
            raise PayloadTooLarge()

        serializer = PublishAppReleaseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            release = services.publish_release(
                file=data["apk"],
                version_code=data["version_code"],
                version_name=data["version_name"],
                notes=data["notes"],
                user=request.user,
            )
        except services.ReleaseConflictError as conflict:
            body = {"code": conflict.code, "detail": conflict.detail}
            if conflict.release is not None:
                body["version_name"] = conflict.release.version_name
                body["sha256"] = conflict.release.sha256
            return Response(body, status=status.HTTP_409_CONFLICT)

        return Response(
            AppReleaseSerializer(release).data, status=status.HTTP_201_CREATED
        )
