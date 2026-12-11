from datetime import datetime

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import APIException
from rest_framework.generics import (
    ListAPIView,
    RetrieveUpdateDestroyAPIView,
)
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import (
    Routine,
    Task,
    TaskCompletion,
    annotate_task_status,
    user_local_today,
)
from .serializers import (
    RoutineSerializer,
    TaskCompleteSerializer,
    TaskCompletionListSerializer,
    TaskReorderSerializer,
    TaskSerializer,
    TodayRoutineSerializer,
)


class InvalidDateParameter(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = {"error": "Invalid date format. Use YYYY-MM-DD"}
    default_code = "invalid_date"


def request_target_date(request):
    """The date "today" means for this request, computed once per request.

    ``?date=YYYY-MM-DD`` (the client's local date) wins; otherwise the date in
    the user's profile timezone. A malformed date raises a 400.
    """
    cached = getattr(request, "_routines_target_date", None)
    if cached is not None:
        return cached
    date_param = request.query_params.get("date")
    if date_param:
        try:
            target_date = datetime.strptime(date_param, "%Y-%m-%d").date()
        except ValueError:
            raise InvalidDateParameter() from None
    else:
        target_date = user_local_today(request.user)
    request._routines_target_date = target_date
    return target_date


def status_context(request):
    return {"request": request, "target_date": request_target_date(request)}


def annotated_tasks(request, queryset=None):
    if queryset is None:
        queryset = Task.objects.all()
    return annotate_task_status(queryset, request.user, request_target_date(request))


def routines_with_tasks(request):
    return (
        Routine.objects.filter(user=request.user)
        .select_related("user")
        .prefetch_related(Prefetch("tasks", queryset=annotated_tasks(request)))
    )


DATE_PARAMETER = OpenApiParameter(
    name="date",
    type=OpenApiTypes.DATE,
    location=OpenApiParameter.QUERY,
    description=(
        "Date that due and completion status refer to (YYYY-MM-DD, the "
        "client's local date; defaults to today in the user's timezone)"
    ),
)


class RoutineListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        parameters=[DATE_PARAMETER],
        responses={200: RoutineSerializer(many=True)},
        summary="List User's Routines",
        description="Get all routines for the authenticated user",
    )
    def get(self, request):
        serializer = RoutineSerializer(
            routines_with_tasks(request), many=True, context=status_context(request)
        )
        return Response(serializer.data)

    @extend_schema(
        request=RoutineSerializer,
        responses={201: RoutineSerializer},
        summary="Create New Routine",
        description="Create a new routine for the authenticated user",
    )
    def post(self, request):
        serializer = RoutineSerializer(
            data=request.data, context=status_context(request)
        )
        if serializer.is_valid():
            serializer.save(user=request.user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@extend_schema_view(get=extend_schema(parameters=[DATE_PARAMETER]))
class RoutineDetailView(RetrieveUpdateDestroyAPIView):
    serializer_class = RoutineSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return routines_with_tasks(self.request)

    def get_serializer_context(self):
        return {**super().get_serializer_context(), **status_context(self.request)}

    def perform_update(self, serializer):
        serializer.save(user=self.request.user)


class TaskListCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        parameters=[DATE_PARAMETER],
        responses={200: TaskSerializer(many=True)},
        summary="List Tasks in Routine",
        description="Get all tasks for a specific routine",
    )
    def get(self, request, routine_id):
        tasks = annotated_tasks(
            request,
            Task.objects.filter(
                routine_id=routine_id, routine__user=request.user
            ).select_related("routine"),
        )
        serializer = TaskSerializer(tasks, many=True, context=status_context(request))
        return Response(serializer.data)

    @extend_schema(
        request=TaskSerializer,
        responses={201: TaskSerializer},
        summary="Create Task in Routine",
        description="Add a new task to a specific routine",
    )
    def post(self, request, routine_id):
        try:
            routine = Routine.objects.get(id=routine_id, user=request.user)
        except Routine.DoesNotExist:
            return Response(
                {"error": "Routine not found"}, status=status.HTTP_404_NOT_FOUND
            )

        serializer = TaskSerializer(data=request.data, context=status_context(request))
        if serializer.is_valid():
            serializer.save(routine=routine)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@extend_schema_view(get=extend_schema(parameters=[DATE_PARAMETER]))
class TaskDetailView(RetrieveUpdateDestroyAPIView):
    serializer_class = TaskSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return annotated_tasks(
            self.request,
            Task.objects.filter(routine__user=self.request.user).select_related(
                "routine"
            ),
        )

    def get_serializer_context(self):
        return {**super().get_serializer_context(), **status_context(self.request)}


class TaskCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=TaskCompleteSerializer,
        responses={201: OpenApiResponse(description="Task marked as complete")},
        summary="Mark Task as Complete",
        description="Mark a task as completed for the current date/time",
    )
    def post(self, request, task_id):
        try:
            task = Task.objects.get(id=task_id, routine__user=request.user)
        except Task.DoesNotExist:
            return Response(
                {"error": "Task not found"}, status=status.HTTP_404_NOT_FOUND
            )

        serializer = TaskCompleteSerializer(data=request.data)
        if serializer.is_valid():
            completion_time = serializer.validated_data.get(
                "completion_time", timezone.now()
            )

            TaskCompletion.objects.create(
                user=request.user, task=task, completed_at=completion_time
            )

            return Response(status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        responses={204: OpenApiResponse(description="Task marked as incomplete")},
        summary="Mark Task as Uncompleted",
        description="Remove a completion for this task from today only",
    )
    def delete(self, request, task_id):
        try:
            task = Task.objects.get(id=task_id, routine__user=request.user)
        except Task.DoesNotExist:
            return Response(
                {"error": "Task not found"}, status=status.HTTP_404_NOT_FOUND
            )

        import pytz

        try:
            user_tz = pytz.timezone(request.user.profile.timezone)
        except (AttributeError, pytz.UnknownTimeZoneError):
            user_tz = pytz.UTC

        now_utc = timezone.now()
        now_user_tz = now_utc.astimezone(user_tz)
        target_date = now_user_tz.date()

        start_of_day_local = datetime.combine(target_date, datetime.min.time())
        end_of_day_local = datetime.combine(target_date, datetime.max.time())

        start_of_day_utc = user_tz.localize(start_of_day_local).astimezone(pytz.UTC)
        end_of_day_utc = user_tz.localize(end_of_day_local).astimezone(pytz.UTC)

        today_completion = TaskCompletion.objects.filter(
            user=request.user,
            task=task,
            completed_at__gte=start_of_day_utc,
            completed_at__lte=end_of_day_utc,
        ).first()

        if today_completion is None:
            return Response(
                {
                    "error": "No completions found for today. You can only uncomplete tasks that were completed today."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        today_completion.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TaskReorderView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=TaskReorderSerializer,
        responses={
            200: {"type": "object", "properties": {"message": {"type": "string"}}}
        },
        summary="Reorder Tasks",
        description="Reorder tasks within a routine",
    )
    def post(self, request, routine_id):
        try:
            routine = Routine.objects.get(id=routine_id, user=request.user)
        except Routine.DoesNotExist:
            return Response(
                {"error": "Routine not found"}, status=status.HTTP_404_NOT_FOUND
            )

        serializer = TaskReorderSerializer(data=request.data)
        if serializer.is_valid():
            task_ids = serializer.validated_data["task_ids"]

            # Verify all tasks belong to this routine
            tasks = Task.objects.filter(id__in=task_ids, routine=routine)
            if tasks.count() != len(task_ids):
                return Response(
                    {"error": "One or more tasks do not belong to this routine"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Update task orders in a transaction
            with transaction.atomic():
                for index, task_id in enumerate(task_ids):
                    Task.objects.filter(id=task_id).update(order=index + 1)

            return Response({"message": "Tasks reordered successfully"})

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="date",
            type=OpenApiTypes.DATE,
            location=OpenApiParameter.QUERY,
            description="Date to check for due tasks (YYYY-MM-DD format, defaults to today)",
        )
    ],
    responses={200: TodayRoutineSerializer()},
    summary="Get Today's Routine",
    description="Get all tasks due today",
)
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def today_routine(request):
    target_date = request_target_date(request)

    all_tasks = annotated_tasks(
        request,
        Task.objects.filter(routine__user=request.user)
        .select_related("routine")
        .order_by("order", "created_at"),
    )

    due_tasks = [task for task in all_tasks if task.is_due_today(target_date)]

    serializer = TodayRoutineSerializer(
        {"date": target_date, "tasks": due_tasks},
        context=status_context(request),
    )

    return Response(serializer.data)


class TaskCompletionListView(ListAPIView):
    serializer_class = TaskCompletionListSerializer
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="task_id",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter by specific task ID",
            ),
            OpenApiParameter(
                name="routine_id",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter by specific routine ID",
            ),
        ],
        summary="List Task Completions",
        description="Get paginated list of task completions for the authenticated user",
    )
    def get_queryset(self):
        queryset = (
            TaskCompletion.objects.filter(user=self.request.user)
            .select_related("task", "task__routine")
            .order_by("-completed_at")
        )

        task_id = self.request.query_params.get("task_id")
        if task_id:
            queryset = queryset.filter(task_id=task_id)

        routine_id = self.request.query_params.get("routine_id")
        if routine_id:
            queryset = queryset.filter(task__routine_id=routine_id)

        return queryset
