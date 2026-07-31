"""Tests for the reminder dispatch pipeline (dedup, window, push fan-out)."""

from datetime import date, time as dtime
from unittest import mock

import pytz
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.test import APITestCase

from users.models import DeviceToken

from . import push
from .models import ReminderDispatch, Routine, Task, TaskCompletion
from .tasks import check_pending_alarms

User = get_user_model()


def make_task(user, due_time=dtime(8, 0), minutes_before=15, **kwargs):
    routine = Routine.objects.create(user=user, name="Morning routine")
    return Task.objects.create(
        routine=routine,
        title="Stretch",
        recurrence_type="daily",
        due_time=due_time,
        alarm_enabled=True,
        alarm_minutes_before=minutes_before,
        **kwargs,
    )


def utc_at(hour, minute):
    """A fixed date at the given UTC wall time (profile tz defaults to UTC)."""
    return pytz.UTC.localize(
        dj_timezone.datetime(2026, 7, 9, hour, minute, 0)
    )


@mock.patch("routines.tasks.send_task_reminder_push.delay")
@mock.patch("routines.tasks.send_task_reminder_email.delay")
class CheckPendingAlarmsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="alice", email="alice@example.com", password="x"
        )
        # Alarm time = 08:00 - 15 min = 07:45
        self.task = make_task(self.user)

    def run_at(self, when):
        with mock.patch("routines.tasks.timezone.now", return_value=when):
            check_pending_alarms()

    def test_fires_once_within_window_and_dedups(self, email_mock, push_mock):
        self.run_at(utc_at(7, 45))
        self.run_at(utc_at(7, 46))  # next beat tick, still in window

        self.assertEqual(ReminderDispatch.objects.count(), 1)
        email_mock.assert_called_once_with(self.task.id, self.user.id)
        push_mock.assert_called_once_with(self.task.id, self.user.id, "2026-07-09")

    def test_catch_up_window_boundaries(self, email_mock, push_mock):
        self.run_at(utc_at(7, 44))  # 1 min early: no fire
        self.assertEqual(ReminderDispatch.objects.count(), 0)

        self.run_at(utc_at(7, 51))  # 6 min late: outside window
        self.assertEqual(ReminderDispatch.objects.count(), 0)

        self.run_at(utc_at(7, 49))  # 4 min late: catch-up fires
        self.assertEqual(ReminderDispatch.objects.count(), 1)
        email_mock.assert_called_once()
        push_mock.assert_called_once()

    def test_completed_task_not_dispatched(self, email_mock, push_mock):
        TaskCompletion.objects.create(
            user=self.user, task=self.task, completed_at=utc_at(7, 0)
        )
        self.run_at(utc_at(7, 45))

        self.assertEqual(ReminderDispatch.objects.count(), 0)
        email_mock.assert_not_called()
        push_mock.assert_not_called()


class SendReminderPushTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="bob", email="bob@example.com", password="x"
        )
        self.task = make_task(self.user)
        self.local_date = date(2026, 7, 9)

    def test_console_backend_counts_active_tokens_only(self):
        DeviceToken.objects.create(user=self.user, token="tok-a", platform="android")
        DeviceToken.objects.create(
            user=self.user, token="tok-b", platform="android", active=False
        )
        with self.settings(PUSH_BACKEND="console"):
            sent = push.send_reminder_push(self.task, self.user, self.local_date)
        self.assertEqual(sent, 1)

    def test_payload_shape(self):
        data = push._build_data_payload(self.task, self.user, self.local_date)
        self.assertEqual(data["type"], "task_reminder")
        self.assertEqual(data["task_id"], str(self.task.id))
        self.assertEqual(data["slot"], "0")  # daily tasks schedule in slot 0
        self.assertEqual(data["due_time"], "08:00")
        self.assertEqual(data["occurrence_key"], f"{self.task.id}:2026-07-09")
        self.assertTrue(all(isinstance(v, str) for v in data.values()))

    def test_slot_matches_app_fallback_scheme(self):
        # Must mirror alarmInstancesFor in the app: weekday for weekly and
        # workdays tasks, 0 otherwise. 2026-07-09 is a Thursday (weekday 3).
        for recurrence_type, expected in [
            ("daily", "0"),
            ("workdays", "3"),
            ("weekly", "3"),
            ("monthly", "0"),
            ("yearly", "0"),
        ]:
            self.task.recurrence_type = recurrence_type
            data = push._build_data_payload(self.task, self.user, self.local_date)
            self.assertEqual(data["slot"], expected, recurrence_type)

    def test_unregistered_and_invalid_tokens_are_deactivated(self):
        good = DeviceToken.objects.create(
            user=self.user, token="tok-good", platform="android"
        )
        gone = DeviceToken.objects.create(
            user=self.user, token="tok-gone", platform="android"
        )
        malformed = DeviceToken.objects.create(
            user=self.user, token="tok-malformed", platform="android"
        )

        from firebase_admin import exceptions as firebase_exceptions
        from firebase_admin import messaging

        results = [
            mock.Mock(success=True, exception=None),
            mock.Mock(
                success=False,
                exception=messaging.UnregisteredError(
                    "gone", cause=None, http_response=None
                ),
            ),
            mock.Mock(
                success=False,
                exception=firebase_exceptions.InvalidArgumentError(
                    "The registration token is not a valid FCM registration token"
                ),
            ),
        ]
        batch = mock.Mock(responses=results)

        with self.settings(PUSH_BACKEND="fcm"), mock.patch(
            "firebase_admin._apps", {"default": object()}
        ), mock.patch(
            "firebase_admin.messaging.send_each", return_value=batch
        ) as send_each:
            sent = push.send_reminder_push(self.task, self.user, self.local_date)

        self.assertEqual(sent, 1)
        self.assertEqual(len(send_each.call_args[0][0]), 3)
        good.refresh_from_db()
        gone.refresh_from_db()
        malformed.refresh_from_db()
        self.assertTrue(good.active)
        self.assertFalse(gone.active)
        self.assertFalse(malformed.active)


class DeviceEndpointTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="carol", email="carol@example.com", password="x"
        )
        self.other = User.objects.create_user(
            username="dave", email="dave@example.com", password="x"
        )
        self.client.force_authenticate(self.user)

    def test_register_upserts_by_token(self):
        payload = {"token": "tok-1", "platform": "android"}
        first = self.client.post("/api/auth/devices/", payload)
        second = self.client.post("/api/auth/devices/", payload)

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(DeviceToken.objects.count(), 1)

    def test_token_reassigned_when_device_switches_account(self):
        DeviceToken.objects.create(user=self.other, token="tok-1", platform="android")
        response = self.client.post(
            "/api/auth/devices/", {"token": "tok-1", "platform": "android"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        device = DeviceToken.objects.get(token="tok-1")
        self.assertEqual(device.user, self.user)
        self.assertTrue(device.active)

    def test_unregister_deactivates_own_token_only(self):
        DeviceToken.objects.create(user=self.user, token="mine", platform="android")
        DeviceToken.objects.create(user=self.other, token="theirs", platform="android")

        response = self.client.post("/api/auth/devices/unregister/", {"token": "mine"})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(DeviceToken.objects.get(token="mine").active)

        response = self.client.post("/api/auth/devices/unregister/", {"token": "theirs"})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(DeviceToken.objects.get(token="theirs").active)

    def test_requires_authentication(self):
        self.client.force_authenticate(None)
        response = self.client.post(
            "/api/auth/devices/", {"token": "tok", "platform": "android"}
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
