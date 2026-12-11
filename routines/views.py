from datetime import date, datetime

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
    local_day_bounds,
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


MIN_TARGET_DATE = date(1900, 1, 1)
MAX_TARGET_DATE = date(9998, 12, 31)


def request_target_date(request, honour_param=None):
    """The date "today" means for this request, computed once per request.

    ``?date=YYYY-MM-DD`` (the client's local date) wins; otherwise the date in
    the user's profile timezone. The parameter is read only on safe methods,
    unless ``honour_param`` says otherwise, so it can never block a write. A
    malformed or out-of-range date raises a 400.
    """
    cached = getattr(request, "_routines_target_date", None)
    if cached is not None:
        return cached
    if honour_param is None:
        honour_param = request.method in permissions.SAFE_METHODS
    date_param = request.query_params.get("date") if honour_param else None
    if date_param:
        try:
            target_date = datetime.strptime(date_param, "%Y-%m-%d").date()
            if not MIN_TARGET_DATE <= target_date <= MAX_TARGET_DATE:
                raise ValueError(date_param)
            local_day_bounds(request.user, target_date)
        except (ValueError, OverflowError):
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

    def update(self, request, *args, **kwargs):
        # Like UpdateModelMixin.update, but the response is serialized from a
        # fresh fetch through the annotated queryset: saving drops the
        # prefetched tasks, which would cost queries per task.
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        instance = self.get_queryset().get(pk=instance.pk)
        return Response(self.get_serializer(instance).data)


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
        parameters=[
            OpenApiParameter(
                name="date",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description=(
                    "Day whose completion is removed (YYYY-MM-DD, the client's "
                    "local date; defaults to today in the user's timezone)"
                ),
            )
        ],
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

        start, end = local_day_bounds(
            request.user, request_target_date(request, honour_param=True)
        )

        today_completion = TaskCompletion.objects.filter(
            user=request.user,
            task=task,
            completed_at__gte=start,
            completed_at__lt=end,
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
