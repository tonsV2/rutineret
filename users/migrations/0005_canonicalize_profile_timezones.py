from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytz
from django.db import migrations


def canonicalize(apps, schema_editor):
    """Store timezones that differ from a valid name only by case canonically.

    pytz accepted "europe/copenhagen", but zoneinfo is case-sensitive. Values
    that are already valid or that no timezone matches are left alone.
    """
    UserProfile = apps.get_model("users", "UserProfile")
    for profile in UserProfile.objects.only("id", "timezone").iterator():
        value = profile.timezone
        try:
            ZoneInfo(value)
            continue
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
        try:
            name = pytz.timezone(value).zone
            ZoneInfo(name)
        except (pytz.UnknownTimeZoneError, ZoneInfoNotFoundError, ValueError):
            continue
        if name != value:
            UserProfile.objects.filter(pk=profile.pk, timezone=value).update(
                timezone=name
            )


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0004_userprofile_timezone_override"),
    ]

    operations = [
        migrations.RunPython(canonicalize, migrations.RunPython.noop),
    ]
