from celery import shared_task
from django.core.management import call_command


@shared_task
def flush_expired_tokens():
    """Delete expired outstanding and blacklisted refresh tokens."""
    call_command("flushexpiredtokens")
