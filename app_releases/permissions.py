from rest_framework import permissions


class CanPublishAppRelease(permissions.BasePermission):
    """Allows users holding app_releases.add_apprelease (superusers implicitly)."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and user.has_perm("app_releases.add_apprelease")
        )
