from django.contrib import admin

from .models import AppRelease


@admin.register(AppRelease)
class AppReleaseAdmin(admin.ModelAdmin):
    """Read-only history of published releases.

    Deleting a row would let its version code be published again with other
    bytes, which breaks the immutable download URL and the app's per-version
    dismissal, so nothing here can be added, changed or deleted.
    """

    list_display = (
        "version_code",
        "version_name",
        "size",
        "created_at",
        "published_by",
        "pruned_at",
    )
    readonly_fields = (
        "version_code",
        "version_name",
        "sha256",
        "size",
        "chunk_count",
        "notes",
        "published_by",
        "created_at",
        "pruned_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
