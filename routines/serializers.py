from datetime import date

from django.db import models
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .models import Routine, Task, TaskCompletion, user_local_today


# Resolves the request user and the date that "today" means for them. The views
# put ``target_date`` in the context (from ``?date=`` or the user's local date).
# Without it, the request user's local date is used, or the server date when
# there is no authenticated request user (admin, Celery, shell); that fallback is
# computed once and cached in the shared root context. A comment rather than a
# docstring, since drf-spectacular would publish a docstring in the schema.
class LocalDateContextMixin:
    def _user(self):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return user if user is not None and user.is_authenticated else None

    def _target_date(self):
        context = self.context  # the root serializer's context dict
        target = context.get("target_date")
        if target is None:
            user = self._user()
            target = user_local_today(user) if user else date.today()
            context["target_date"] = target
        return target


class TaskCompletionSerializer(serializers.ModelSerializer):
    user = serializers.StringRelatedField(read_only=True)
    task_title = serializers.CharField(source="task.title", read_only=True)

    class Meta:
        model = TaskCompletion
        fields = ["id", "user", "task", "task_title", "completed_at"]
        read_only_fields = ["id", "user", "completed_at"]


class TaskSerializer(LocalDateContextMixin, serializers.ModelSerializer):
    routine_name = serializers.CharField(source="routine.name", read_only=True)
    is_due_today = serializers.SerializerMethodField()
    is_completed_today = serializers.SerializerMethodField()
    completions_count = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = [
            "id",
            "routine",
            "routine_name",
            "title",
            "description",
            "order",
            "recurrence_type",
            "recurrence_metadata",
            "due_time",
            "alarm_enabled",
            "alarm_minutes_before",
            "is_due_today",
            "is_completed_today",
            "completions_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "routine", "created_at", "updated_at"]

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_is_due_today(self, obj):
        return obj.is_due_today(self._target_date())

    @extend_schema_field(OpenApiTypes.BOOL)
    def get_is_completed_today(self, obj):
        user = self._user()
        if user is None:
            return False
        # Annotated by the views (annotate_task_status) for the same user and date.
        annotated = getattr(obj, "completed_on_day", None)
        if annotated is not None:
            return annotated
        return obj.is_completed_today(user, self._target_date())

    def get_completions_count(self, obj):
        """Get total number of completions for this task."""
        annotated = getattr(obj, "completions_total", None)
        if annotated is not None:
            return annotated
        return obj.completions.count()

    def validate_recurrence_metadata(self, value):
        """Validate recurrence metadata based on recurrence type."""
        recurrence_type = self.initial_data.get("recurrence_type")

        if recurrence_type == "weekly":
            weekdays = value.get("weekdays", [])
            if not weekdays:
                raise serializers.ValidationError(
                    "Weekly tasks must have at least one weekday specified"
                )
            if not all(isinstance(day, int) and 0 <= day <= 6 for day in weekdays):
                raise serializers.ValidationError(
                    "Weekdays must be integers between 0 (Monday) and 6 (Sunday)"
                )
            if len(set(weekdays)) != len(weekdays):
                raise serializers.ValidationError("Weekdays must be unique")

        elif recurrence_type == "monthly":
            day_of_month = value.get("day_of_month")
            if not day_of_month:
                raise serializers.ValidationError(
                    "Monthly tasks must specify day_of_month"
                )
            if not isinstance(day_of_month, int) or not (1 <= day_of_month <= 31):
                raise serializers.ValidationError(
                    "day_of_month must be an integer between 1 and 31"
                )

        elif recurrence_type == "yearly":
            month = value.get("month")
            day = value.get("day")
            if not month or not day:
                raise serializers.ValidationError(
                    "Yearly tasks must specify both month and day"
                )
            if not isinstance(month, int) or not (1 <= month <= 12):
                raise serializers.ValidationError(
                    "Month must be an integer between 1 and 12"
                )
            if not isinstance(day, int) or not (1 <= day <= 31):
                raise serializers.ValidationError(
                    "Day must be an integer between 1 and 31"
                )
            # Validate day/month combinations (e.g., February 30th)
            if month == 2 and day > 29:
                raise serializers.ValidationError(
                    "February cannot have more than 29 days"
                )
            elif month in [4, 6, 9, 11] and day > 30:
                raise serializers.ValidationError(
                    f"Month {month} cannot have more than 30 days"
                )

        return value

    def create(self, validated_data):
        """Set order automatically if not provided."""
        if "order" not in validated_data or validated_data["order"] == 0:
            # Get the highest order for this routine and increment
            max_order = (
                Task.objects.filter(routine=validated_data["routine"]).aggregate(
                    models.Max("order")
                )["order__max"]
                or 0
            )
            validated_data["order"] = max_order + 1

        return super().create(validated_data)


class RoutineSerializer(LocalDateContextMixin, serializers.ModelSerializer):
    user = serializers.StringRelatedField(read_only=True)
    tasks = TaskSerializer(many=True, read_only=True)
    tasks_count = serializers.SerializerMethodField()
    due_today_count = serializers.SerializerMethodField()

    class Meta:
        model = Routine
        fields = [
            "id",
            "user",
            "name",
            "description",
            "tasks",
            "tasks_count",
            "due_today_count",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "user", "created_at", "updated_at"]

    def get_tasks_count(self, obj):
        """Get total number of tasks in this routine."""
        return obj.tasks.count()

    def get_due_today_count(self, obj):
        """Get number of tasks due today for this routine."""
        today = self._target_date()
        due_count = 0
        for task in obj.tasks.all():
            if task.is_due_today(today):
                due_count += 1
        return due_count


class TaskReorderSerializer(serializers.Serializer):
    """Serializer for reordering tasks within a routine."""

    task_ids = serializers.ListField(
        child=serializers.IntegerField(), help_text="Ordered list of task IDs"
    )

    def validate_task_ids(self, value):
        """Validate that all task IDs belong to the same routine."""
        if not value:
            raise serializers.ValidationError("Task IDs list cannot be empty")

        # Check if all tasks exist and belong to the same routine
        tasks = Task.objects.filter(id__in=value)
        if tasks.count() != len(value):
            raise serializers.ValidationError("One or more task IDs are invalid")

        # Check if all tasks belong to the same routine
        routines = tasks.values_list("routine_id", flat=True).distinct()
        if len(set(routines)) > 1:
            raise serializers.ValidationError(
                "All tasks must belong to the same routine"
            )

        return value


class TaskCompleteSerializer(serializers.Serializer):
    """Serializer for marking a task as complete."""

    completion_time = serializers.DateTimeField(
        required=False, help_text="Optional custom completion time (defaults to now)"
    )

    def validate_completion_time(self, value):
        """Validate completion time is not in the future."""
        if value and value > timezone.now():
            raise serializers.ValidationError("Completion time cannot be in the future")
        return value


class TodayRoutineSerializer(serializers.Serializer):
    """Serializer for today's routine response."""

    date = serializers.DateField(read_only=True)
    tasks = TaskSerializer(many=True, read_only=True)

    def validate_date(self, value):
        """Validate date field to ensure it's not in the future."""
        if value and value > date.today():
            raise serializers.ValidationError("Date cannot be in the future")
        return value


class TaskCompletionListSerializer(serializers.ModelSerializer):
    """Detailed serializer for completion lists with pagination."""

    task_title = serializers.CharField(source="task.title", read_only=True)
    routine_name = serializers.CharField(source="task.routine.name", read_only=True)
    user = serializers.StringRelatedField(read_only=True)

    class Meta:
        model = TaskCompletion
        fields = ["id", "user", "task", "task_title", "routine_name", "completed_at"]
        read_only_fields = ["id", "user", "completed_at"]
