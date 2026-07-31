"""FCM push delivery for task reminders.

Mirrors the email setup: settings.PUSH_BACKEND selects "console" (print the
payload, no Firebase project needed) or "fcm" (real sends via firebase-admin,
credentials from GOOGLE_APPLICATION_CREDENTIALS).
"""

from datetime import timedelta

from django.conf import settings


def _slot_for(task, local_date):
    """The weekday slot the app used when scheduling the local fallback for
    this occurrence (task.id * 8 + slot): the weekday for weekly/workdays
    tasks, 0 for daily/monthly/yearly. Must stay in sync with
    alarmInstancesFor in the Flutter app's schedule_math.dart."""
    if task.recurrence_type in ("weekly", "workdays"):
        return local_date.weekday()
    return 0


def _build_data_payload(task, user, local_date):
    due_time = task.due_time.strftime("%H:%M") if task.due_time else ""
    body = f"{task.routine.name} · due at {due_time}" if due_time else task.routine.name
    return {
        "type": "task_reminder",
        "task_id": str(task.id),
        "slot": str(_slot_for(task, local_date)),
        "title": task.title,
        "body": body,
        "routine_id": str(task.routine_id),
        "routine_name": task.routine.name,
        "due_time": due_time,
        "date": local_date.isoformat(),
        "occurrence_key": f"{task.id}:{local_date.isoformat()}",
    }


def send_reminder_push(task, user, local_date):
    """Send a task reminder push to all of the user's active devices.

    Returns the number of successful sends. Tokens rejected by FCM as
    unregistered/invalid are deactivated.
    """
    tokens = list(user.device_tokens.filter(active=True))
    if not tokens:
        return 0

    data = _build_data_payload(task, user, local_date)

    if getattr(settings, "PUSH_BACKEND", "console") != "fcm":
        for device in tokens:
            print(f"[console push] to {device.platform} token ...{device.token[-8:]}: {data}")
        return len(tokens)

    import firebase_admin
    from firebase_admin import exceptions as firebase_exceptions
    from firebase_admin import messaging

    if not firebase_admin._apps:
        firebase_admin.initialize_app()

    messages = [
        messaging.Message(
            token=device.token,
            data=data,
            android=messaging.AndroidConfig(
                priority="high", ttl=timedelta(minutes=30)
            ),
            apns=messaging.APNSConfig(
                payload=messaging.APNSPayload(
                    aps=messaging.Aps(
                        alert=messaging.ApsAlert(title=data["title"], body=data["body"]),
                        sound="default",
                        content_available=True,
                    )
                )
            ),
        )
        for device in tokens
    ]

    response = messaging.send_each(messages)
    success_count = 0
    for device, result in zip(tokens, response.responses):
        if result.success:
            success_count += 1
            continue
        exception = result.exception
        # UnregisteredError: token was valid once but the app was uninstalled.
        # InvalidArgumentError: token is malformed/not a registration token.
        if isinstance(
            exception,
            (messaging.UnregisteredError, firebase_exceptions.InvalidArgumentError),
        ):
            device.active = False
            device.save(update_fields=["active"])
            print(f"Deactivated invalid device token for {user.email}")
        else:
            print(f"Push send failed for {user.email}: {exception}")
    return success_count
