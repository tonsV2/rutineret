"""Tests for per-user, per-local-date task status in routine and task responses."""

from datetime import UTC, date, datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APITestCase

from users.models import UserProfile

from .models import Routine, Task, TaskCompletion, user_local_today
from .serializers import RoutineSerializer, TaskSerializer

User = get_user_model()


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def frozen_now(instant):
    return mock.patch("django.utils.timezone.now", return_value=instant)


class TaskStatusTestBase(APITestCase):
    tz_name = "UTC"

    def setUp(self):
        self.user = User.objects.create_user(username="statususer", password="pw")
        self.user.profile.timezone = self.tz_name
        self.user.profile.save()
        self.client.force_authenticate(user=self.user)
        self.routine = Routine.objects.create(user=self.user, name="Morning")
        self.task = Task.objects.create(
            routine=self.routine, title="Stretch", recurrence_type="daily"
        )

    def complete(self, at):
        return TaskCompletion.objects.create(
            user=self.user, task=self.task, completed_at=at
        )

    def statuses(self):
        """is_completed_today of self.task as reported by each endpoint."""
        routine_list = self.client.get("/api/routines/routines/")
        routine_detail = self.client.get(f"/api/routines/routines/{self.routine.id}/")
        task_list = self.client.get(f"/api/routines/routines/{self.routine.id}/tasks/")
        task_detail = self.client.get(f"/api/routines/tasks/{self.task.id}/")
        for response in (routine_list, routine_detail, task_list, task_detail):
            self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {
            "routine_list": routine_list.data[0]["tasks"][0]["is_completed_today"],
            "routine_detail": routine_detail.data["tasks"][0]["is_completed_today"],
            "task_list": task_list.data[0]["is_completed_today"],
            "task_detail": task_detail.data["is_completed_today"],
        }

    def assert_all(self, expected):
        self.assertEqual(
            self.statuses(),
            dict.fromkeys(
                ["routine_list", "routine_detail", "task_list", "task_detail"],
                expected,
            ),
        )


class CompletedTodayEndpointTests(TaskStatusTestBase):
    def test_uncompleted_then_completed(self):
        self.assert_all(False)

        response = self.client.post(f"/api/routines/tasks/{self.task.id}/complete/")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assert_all(True)

    def test_completion_yesterday_is_not_today(self):
        now = utc(2026, 6, 15, 12, 0)
        self.complete(utc(2026, 6, 14, 12, 0))
        with frozen_now(now):
            self.assert_all(False)

    def test_created_task_reports_not_completed(self):
        response = self.client.post(
            f"/api/routines/routines/{self.routine.id}/tasks/",
            {"title": "New", "recurrence_type": "daily"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIs(response.data["is_completed_today"], False)
        self.assertIs(response.data["is_due_today"], True)


class UtcPlus14Tests(TaskStatusTestBase):
    """Pacific/Kiritimati is UTC+14, so its local date is often a day ahead."""

    tz_name = "Pacific/Kiritimati"
    # 2026-06-15 20:00 UTC is Tuesday 2026-06-16 10:00 local.
    now = utc(2026, 6, 15, 20, 0)

    def test_completion_at_local_morning_counts_as_today(self):
        # Local 2026-06-16 08:00, which is still 2026-06-15 in UTC.
        self.complete(utc(2026, 6, 15, 18, 0))
        with frozen_now(self.now):
            self.assert_all(True)

    def test_completion_on_previous_local_day_does_not_count(self):
        # Local 2026-06-15 23:00, the same UTC date as now but yesterday locally.
        self.complete(utc(2026, 6, 15, 9, 0))
        with frozen_now(self.now):
            self.assert_all(False)

    def test_due_today_follows_local_date(self):
        self.task.recurrence_type = "weekly"
        self.task.recurrence_metadata = {"weekdays": [1]}  # Tuesday
        self.task.save()
        Task.objects.create(
            routine=self.routine,
            title="Monday only",
            recurrence_type="weekly",
            recurrence_metadata={"weekdays": [0]},
        )

        with frozen_now(self.now):
            routine_list = self.client.get("/api/routines/routines/")
            routine_detail = self.client.get(
                f"/api/routines/routines/{self.routine.id}/"
            )
            task_detail = self.client.get(f"/api/routines/tasks/{self.task.id}/")
            today = self.client.get("/api/routines/today/")

        self.assertEqual(routine_list.data[0]["due_today_count"], 1)
        self.assertEqual(routine_detail.data["due_today_count"], 1)
        by_title = {t["title"]: t for t in routine_detail.data["tasks"]}
        self.assertIs(by_title["Stretch"]["is_due_today"], True)
        self.assertIs(by_title["Monday only"]["is_due_today"], False)
        self.assertIs(task_detail.data["is_due_today"], True)

        self.assertEqual(today.data["date"], "2026-06-16")
        self.assertEqual([t["title"] for t in today.data["tasks"]], ["Stretch"])


class DstSwitchTests(TaskStatusTestBase):
    """Europe/Copenhagen switches to summer time at 2026-03-29 01:00 UTC."""

    tz_name = "Europe/Copenhagen"
    # 2026-03-29 22:30 UTC is 2026-03-30 00:30 CEST (UTC+2).
    now = utc(2026, 3, 29, 22, 30)

    def test_completion_after_local_midnight_counts(self):
        self.complete(utc(2026, 3, 29, 22, 15))  # 00:15 local on the 30th
        with frozen_now(self.now):
            self.assert_all(True)

    def test_completion_before_local_midnight_does_not_count(self):
        self.complete(utc(2026, 3, 29, 21, 45))  # 23:45 local on the 29th
        with frozen_now(self.now):
            self.assert_all(False)


class TodayEndpointTests(TaskStatusTestBase):
    def test_explicit_date_output_is_unchanged(self):
        """The Today endpoint's response for a fixed dataset, field by field."""
        created = utc(2026, 5, 1, 7, 0)
        with frozen_now(created):
            weekly = Task.objects.create(
                routine=self.routine,
                title="Monday review",
                description="Plan the week",
                recurrence_type="weekly",
                recurrence_metadata={"weekdays": [0]},
                due_time="09:30",
                alarm_enabled=True,
                alarm_minutes_before=10,
            )
            Task.objects.create(
                routine=self.routine,
                title="Weekend only",
                recurrence_type="weekly",
                recurrence_metadata={"weekdays": [5, 6]},
            )
        earlier = utc(2026, 5, 1, 6, 0)
        Task.objects.filter(id=self.task.id).update(
            created_at=earlier, updated_at=earlier
        )
        self.complete(utc(2026, 6, 15, 8, 0))  # Monday 2026-06-15

        response = self.client.get("/api/routines/today/?date=2026-06-15")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        def task_json(task, order, completed, **extra):
            data = {
                "id": task.id,
                "routine": self.routine.id,
                "routine_name": "Morning",
                "title": task.title,
                "description": "",
                "order": order,
                "recurrence_type": task.recurrence_type,
                "recurrence_metadata": task.recurrence_metadata,
                "due_time": None,
                "alarm_enabled": False,
                "alarm_minutes_before": 15,
                "is_due_today": True,
                "is_completed_today": completed,
                "completions_count": 1 if completed else 0,
                "created_at": "2026-05-01T07:00:00Z",
                "updated_at": "2026-05-01T07:00:00Z",
            }
            data.update(extra)
            return data

        expected = {
            "date": "2026-06-15",
            "tasks": [
                task_json(
                    self.task,
                    0,
                    True,
                    created_at="2026-05-01T06:00:00Z",
                    updated_at="2026-05-01T06:00:00Z",
                ),
                task_json(
                    weekly,
                    0,
                    False,
                    description="Plan the week",
                    due_time="09:30:00",
                    alarm_enabled=True,
                    alarm_minutes_before=10,
                ),
            ],
        }
        self.assertEqual(response.json(), expected)
        self.assertEqual(
            list(response.json()["tasks"][0].keys()),
            list(expected["tasks"][0].keys()),
        )

    def test_without_date_uses_user_local_date(self):
        self.user.profile.timezone = "Pacific/Kiritimati"
        self.user.profile.save()
        with frozen_now(utc(2026, 6, 15, 20, 0)):
            response = self.client.get("/api/routines/today/")
        self.assertEqual(response.data["date"], "2026-06-16")


class SerializerWithoutRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="norequest", password="pw")
        self.routine = Routine.objects.create(user=self.user, name="Evening")
        self.task = Task.objects.create(
            routine=self.routine, title="Read", recurrence_type="daily"
        )
        TaskCompletion.objects.create(user=self.user, task=self.task)

    def test_task_serializer_without_context(self):
        data = TaskSerializer(self.task).data
        self.assertIs(data["is_completed_today"], False)
        self.assertIs(data["is_due_today"], True)

    def test_routine_serializer_without_context(self):
        data = RoutineSerializer(self.routine).data
        self.assertEqual(data["due_today_count"], 1)
        self.assertIs(data["tasks"][0]["is_completed_today"], False)


class UserLocalTodayTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="localtoday", password="pw")

    def test_uses_profile_timezone(self):
        self.user.profile.timezone = "Pacific/Kiritimati"
        self.user.profile.save()
        with frozen_now(utc(2026, 6, 15, 20, 0)):
            self.assertEqual(user_local_today(self.user), date(2026, 6, 16))

    def test_unknown_timezone_falls_back_to_utc(self):
        self.user.profile.timezone = "Not/AZone"
        self.user.profile.save()
        with frozen_now(utc(2026, 6, 15, 20, 0)):
            with self.assertLogs("routines.models", level="WARNING") as logs:
                self.assertEqual(user_local_today(self.user), date(2026, 6, 15))
        self.assertIn("Not/AZone", logs.output[0])

    def test_empty_timezone_falls_back_to_utc_silently(self):
        self.user.profile.timezone = ""
        self.user.profile.save()
        with frozen_now(utc(2026, 6, 15, 20, 0)):
            with self.assertNoLogs("routines.models", level="WARNING"):
                self.assertEqual(user_local_today(self.user), date(2026, 6, 15))

    def test_user_without_profile_falls_back_to_utc(self):
        UserProfile.objects.filter(user=self.user).delete()
        user = User.objects.get(pk=self.user.pk)
        with frozen_now(utc(2026, 6, 15, 20, 0)):
            self.assertEqual(user_local_today(user), date(2026, 6, 15))


class DateParameterTests(TaskStatusTestBase):
    """All status endpoints accept the client's local date as ``?date=``."""

    def urls(self):
        return [
            "/api/routines/today/",
            "/api/routines/routines/",
            f"/api/routines/routines/{self.routine.id}/",
            f"/api/routines/routines/{self.routine.id}/tasks/",
            f"/api/routines/tasks/{self.task.id}/",
        ]

    def test_new_york_client_date_agrees_across_endpoints(self):
        # A New York user whose profile timezone was left at the default UTC.
        # They complete the task at 10:00 EST on 2026-12-10 and look again at
        # 20:00 EST, which is already 2026-12-11 in UTC.
        self.complete(utc(2026, 12, 10, 15, 0))
        with frozen_now(utc(2026, 12, 11, 1, 0)):
            today = self.client.get("/api/routines/today/?date=2026-12-10")
            detail = self.client.get(
                f"/api/routines/routines/{self.routine.id}/?date=2026-12-10"
            )
            routine_list = self.client.get("/api/routines/routines/?date=2026-12-10")
            task_list = self.client.get(
                f"/api/routines/routines/{self.routine.id}/tasks/?date=2026-12-10"
            )
            task_detail = self.client.get(
                f"/api/routines/tasks/{self.task.id}/?date=2026-12-10"
            )
            without_date = self.client.get(f"/api/routines/routines/{self.routine.id}/")

        self.assertIs(today.data["tasks"][0]["is_completed_today"], True)
        self.assertIs(detail.data["tasks"][0]["is_completed_today"], True)
        self.assertIs(routine_list.data[0]["tasks"][0]["is_completed_today"], True)
        self.assertIs(task_list.data[0]["is_completed_today"], True)
        self.assertIs(task_detail.data["is_completed_today"], True)
        # Without the parameter the profile timezone (UTC) decides: 2026-12-11.
        self.assertIs(without_date.data["tasks"][0]["is_completed_today"], False)

    def test_date_drives_due_status_and_count(self):
        self.task.recurrence_type = "weekly"
        self.task.recurrence_metadata = {"weekdays": [0]}  # Monday
        self.task.save()
        monday = self.client.get("/api/routines/routines/?date=2026-06-15")
        tuesday = self.client.get("/api/routines/routines/?date=2026-06-16")
        self.assertEqual(monday.data[0]["due_today_count"], 1)
        self.assertIs(monday.data[0]["tasks"][0]["is_due_today"], True)
        self.assertEqual(tuesday.data[0]["due_today_count"], 0)
        self.assertIs(tuesday.data[0]["tasks"][0]["is_due_today"], False)

    def test_malformed_date_is_rejected_everywhere(self):
        for url in self.urls():
            response = self.client.get(f"{url}?date=15-06-2026")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, url)
            self.assertEqual(
                response.json(), {"error": "Invalid date format. Use YYYY-MM-DD"}
            )

    def test_target_date_is_computed_once_per_request(self):
        for i in range(4):
            Task.objects.create(
                routine=self.routine, title=f"Extra {i}", recurrence_type="daily"
            )
        for url in self.urls():
            with mock.patch(
                "routines.views.user_local_today", wraps=user_local_today
            ) as spy:
                response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK, url)
            self.assertEqual(spy.call_count, 1, url)


class QueryCountTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="queries", password="pw")
        self.client.force_authenticate(user=self.user)

    def make_routines(self, tasks_per_routine):
        Routine.objects.all().delete()
        routines = []
        for r in range(3):
            routine = Routine.objects.create(user=self.user, name=f"Routine {r}")
            for t in range(tasks_per_routine):
                task = Task.objects.create(
                    routine=routine, title=f"Task {t}", recurrence_type="daily"
                )
                TaskCompletion.objects.create(user=self.user, task=task)
            routines.append(routine)
        return routines

    def count_queries(self, url_for):
        routines = self.make_routines(2)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(self.client.get(url_for(routines)).status_code, 200)
        routines = self.make_routines(6)
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(url_for(routines))
        self.assertEqual(response.status_code, 200)
        return len(small.captured_queries), len(large.captured_queries), response

    def test_routine_list_query_count_does_not_grow_with_tasks(self):
        small, large, response = self.count_queries(
            lambda routines: "/api/routines/routines/"
        )
        self.assertEqual(small, large)
        task = response.data[0]["tasks"][0]
        self.assertIs(task["is_completed_today"], True)
        self.assertEqual(task["completions_count"], 1)
        self.assertEqual(response.data[0]["tasks_count"], 6)

    def test_routine_detail_query_count_does_not_grow_with_tasks(self):
        small, large, _ = self.count_queries(
            lambda routines: f"/api/routines/routines/{routines[0].id}/"
        )
        self.assertEqual(small, large)

    def test_task_list_query_count_does_not_grow_with_tasks(self):
        small, large, _ = self.count_queries(
            lambda routines: f"/api/routines/routines/{routines[0].id}/tasks/"
        )
        self.assertEqual(small, large)

    def test_today_query_count_does_not_grow_with_tasks(self):
        small, large, response = self.count_queries(
            lambda routines: "/api/routines/today/"
        )
        self.assertEqual(small, large)
        self.assertEqual(len(response.data["tasks"]), 18)
        self.assertTrue(all(t["is_completed_today"] for t in response.data["tasks"]))


class ProfileEdgeCaseTests(TaskStatusTestBase):
    def test_odd_timezones_do_not_fail(self):
        for tz in ["", "Not/AZone", "utc", "EST5EDT", "Etc/GMT+12"]:
            UserProfile.objects.filter(user=self.user).update(timezone=tz)
            self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            for url in ["/api/routines/routines/", "/api/routines/today/"]:
                self.assertEqual(self.client.get(url).status_code, 200, (tz, url))

    def test_user_without_profile(self):
        UserProfile.objects.filter(user=self.user).delete()
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        for url in ["/api/routines/routines/", "/api/routines/today/"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_anonymous_is_rejected(self):
        self.client.force_authenticate(user=None)
        for url in [
            "/api/routines/routines/",
            f"/api/routines/tasks/{self.task.id}/",
            "/api/routines/today/?date=bad",
        ]:
            self.assertEqual(self.client.get(url).status_code, 401, url)


class UncompleteDateTests(TaskStatusTestBase):
    def test_new_york_client_uncompletes_between_local_and_utc_midnight(self):
        # Profile left at UTC; the client is in New York. Completed at 10:00 EST
        # on 2026-12-10, uncompleted at 20:00 EST, already 2026-12-11 in UTC.
        self.complete(utc(2026, 12, 10, 15, 0))
        url = f"/api/routines/tasks/{self.task.id}/complete/"
        with frozen_now(utc(2026, 12, 11, 1, 0)):
            without_date = self.client.delete(url)
            with_date = self.client.delete(f"{url}?date=2026-12-10")
        self.assertEqual(without_date.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(with_date.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(TaskCompletion.objects.exists())

    def test_completion_at_next_local_midnight_is_not_removed(self):
        self.complete(utc(2026, 12, 11, 0, 0))  # first instant of 2026-12-11 UTC
        url = f"/api/routines/tasks/{self.task.id}/complete/?date=2026-12-10"
        with frozen_now(utc(2026, 12, 11, 1, 0)):
            response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(TaskCompletion.objects.exists())

    def test_malformed_date_is_rejected(self):
        self.complete(utc(2026, 12, 10, 15, 0))
        response = self.client.delete(
            f"/api/routines/tasks/{self.task.id}/complete/?date=bad"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(TaskCompletion.objects.exists())


class ExtremeDateTests(TaskStatusTestBase):
    def test_out_of_range_dates_are_rejected(self):
        for tz in ["UTC", "Pacific/Kiritimati", "Etc/GMT+12"]:
            UserProfile.objects.filter(user=self.user).update(timezone=tz)
            self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
            for value in ["0001-01-01", "1899-12-31", "9999-12-31"]:
                response = self.client.get(f"/api/routines/routines/?date={value}")
                self.assertEqual(response.status_code, 400, (tz, value))
                self.assertEqual(
                    response.json(), {"error": "Invalid date format. Use YYYY-MM-DD"}
                )
            for value in ["1900-01-01", "9998-12-31"]:
                response = self.client.get(f"/api/routines/routines/?date={value}")
                self.assertEqual(response.status_code, 200, (tz, value))


class WritesIgnoreDateParameterTests(TaskStatusTestBase):
    def test_bad_date_does_not_block_writes(self):
        routine_url = f"/api/routines/routines/{self.routine.id}/?date=bad"
        task_url = f"/api/routines/tasks/{self.task.id}/?date=bad"
        responses = [
            self.client.patch(task_url, {"title": "Renamed"}, format="json"),
            self.client.put(
                task_url,
                {"title": "Put", "recurrence_type": "daily"},
                format="json",
            ),
            self.client.patch(routine_url, {"name": "Renamed"}, format="json"),
            self.client.post(
                "/api/routines/routines/?date=bad", {"name": "New"}, format="json"
            ),
            self.client.post(
                f"/api/routines/routines/{self.routine.id}/tasks/?date=bad",
                {"title": "New", "recurrence_type": "daily"},
                format="json",
            ),
        ]
        self.assertEqual([r.status_code for r in responses], [200, 200, 200, 201, 201])
        self.assertEqual(Task.objects.get(pk=self.task.pk).title, "Put")
        self.assertEqual(Routine.objects.get(pk=self.routine.pk).name, "Renamed")

        self.assertEqual(self.client.delete(task_url).status_code, 204)
        self.assertEqual(self.client.delete(routine_url).status_code, 204)

    def test_writes_report_status_for_the_profile_date(self):
        self.user.profile.timezone = "Pacific/Kiritimati"
        self.user.profile.save()
        self.complete(utc(2026, 6, 15, 18, 0))  # local 2026-06-16 08:00
        with frozen_now(utc(2026, 6, 15, 20, 0)):
            response = self.client.patch(
                f"/api/routines/tasks/{self.task.id}/?date=2026-06-15",
                {"title": "Renamed"},
                format="json",
            )
        self.assertIs(response.data["is_completed_today"], True)


class RoutineUpdateQueryCountTests(TaskStatusTestBase):
    def test_patch_response_is_annotated(self):
        def patch_queries(extra_tasks):
            for i in range(extra_tasks):
                task = Task.objects.create(
                    routine=self.routine, title=f"Extra {i}", recurrence_type="daily"
                )
                TaskCompletion.objects.create(user=self.user, task=task)
            with CaptureQueriesContext(connection) as queries:
                response = self.client.patch(
                    f"/api/routines/routines/{self.routine.id}/",
                    {"name": "Renamed"},
                    format="json",
                )
            self.assertEqual(response.status_code, 200)
            return len(queries.captured_queries), response

        small, _ = patch_queries(1)
        large, response = patch_queries(5)
        self.assertEqual(small, large)
        self.assertEqual(response.data["name"], "Renamed")
        self.assertEqual(response.data["tasks_count"], 7)
        extra = [t for t in response.data["tasks"] if t["title"].startswith("Extra")]
        self.assertTrue(all(t["is_completed_today"] for t in extra))
        self.assertTrue(all(t["completions_count"] == 1 for t in extra))


class MidnightTransitionTests(TaskStatusTestBase):
    """America/Havana changes clocks at midnight."""

    tz_name = "America/Havana"

    def test_fall_back_at_midnight(self):
        # 2026-11-01 01:00 CDT falls back to 00:00 CST, so 00:00-01:00 occurs
        # twice. 04:30 UTC is 00:30 CDT, the first occurrence, on 2026-11-01.
        self.complete(utc(2026, 11, 1, 4, 30))
        url = f"/api/routines/tasks/{self.task.id}/"
        self.assertIs(
            self.client.get(f"{url}?date=2026-10-31").data["is_completed_today"], False
        )
        self.assertIs(
            self.client.get(f"{url}?date=2026-11-01").data["is_completed_today"], True
        )

    def test_spring_forward_at_midnight(self):
        # 2026-03-08 00:00 CST jumps to 01:00 CDT (05:00 UTC); 04:59 UTC is
        # still 2026-03-07 locally and 05:00 UTC is the start of 2026-03-08.
        url = f"/api/routines/tasks/{self.task.id}/"
        self.complete(utc(2026, 3, 8, 4, 59))
        self.assertIs(
            self.client.get(f"{url}?date=2026-03-08").data["is_completed_today"], False
        )
        self.complete(utc(2026, 3, 8, 5, 0))
        self.assertIs(
            self.client.get(f"{url}?date=2026-03-08").data["is_completed_today"], True
        )
