from django.contrib import admin
from django.template.defaultfilters import filesizeformat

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
        "size_display",
        "created_at",
        "published_by",
        "pruned_at",
    )
    list_select_related = ("published_by",)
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

    @admin.display(description="size", ordering="size")
    def size_display(self, obj):
        return filesizeformat(obj.size)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
