from rest_framework import serializers

from .models import AppRelease

APK_MAGIC = b"PK\x03\x04"
MAX_VERSION_CODE = 2_100_000_000
MAX_NOTES_LENGTH = 2000


class AppReleaseSerializer(serializers.ModelSerializer):
    class Meta:
        model = AppRelease
        fields = [
            "version_code",
            "version_name",
            "sha256",
            "size",
            "notes",
            "created_at",
        ]
        read_only_fields = fields


class LatestAppReleaseSerializer(AppReleaseSerializer):
    update = serializers.SerializerMethodField(
        help_text="Whether the caller's version_code is older than this release; "
        "true when the caller sent none."
    )

    class Meta(AppReleaseSerializer.Meta):
        fields = [*AppReleaseSerializer.Meta.fields, "update"]
        read_only_fields = fields

    def get_update(self, obj) -> bool:
        installed = self.context.get("installed_version_code")
        return installed is None or obj.version_code > installed


class PublishAppReleaseSerializer(serializers.Serializer):
    apk = serializers.FileField(allow_empty_file=False)
    version_code = serializers.IntegerField(min_value=1, max_value=MAX_VERSION_CODE)
    # The version name ends up in the Content-Disposition header of the download.
    version_name = serializers.RegexField(r"^[0-9A-Za-z._+-]{1,64}$")
    notes = serializers.CharField(
        max_length=MAX_NOTES_LENGTH, allow_blank=True, default=""
    )

    def validate_apk(self, value):
        value.seek(0)
        head = value.read(len(APK_MAGIC))
        value.seek(0)
        if head != APK_MAGIC:
            raise serializers.ValidationError("The file is not an APK (zip) file.")
        return value
