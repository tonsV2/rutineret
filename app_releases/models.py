from django.conf import settings
from django.db import models


class AppRelease(models.Model):
    """A published Android build; its APK bytes live in AppReleaseChunk rows.

    Rows are never deleted, so a version code is never reused and the bytes
    behind it never change. Retention only deletes the chunks and sets
    pruned_at.
    """

    version_code = models.PositiveIntegerField(unique=True)
    version_name = models.CharField(max_length=64)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    chunk_count = models.PositiveIntegerField()
    notes = models.TextField(blank=True)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    pruned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version_code"]

    def __str__(self):
        return f"{self.version_name} ({self.version_code})"


class AppReleaseChunk(models.Model):
    release = models.ForeignKey(
        AppRelease, on_delete=models.CASCADE, related_name="chunks"
    )
    index = models.PositiveIntegerField()
    data = models.BinaryField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["release", "index"], name="app_release_chunk_unique_index"
            )
        ]

    def __str__(self):
        return f"{self.release_id}#{self.index}"
