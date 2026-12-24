"""
The task rules, in one place, for every dashboard (Manager Overview and TV now; CEO/Admin, Hub, automation later).

Order (Peter's design, Dec 2026): urgent > overdue > due soon (2 hours, configurable) > high > due today >
upcoming normal > upcoming low > completed (latest first). Within each group the earliest deadline first, tasks
with no date last. A task with a date but no time is due at the end of that day.

Counting: a task counts as completed in the day/week it was completed (approved, for tasks needing approval).
Reopening clears that, so a task is never counted twice. Cancelled and pending-approval tasks don't count as
completed. Outstanding = open tasks due by the end of the day/week, overdue or with no date. Percentage =
completed / target x 100, remaining = max(target - completed, 0), no target = N/A.

Recurring: daily = Monday to Friday, weekly = same weekday, monthly = same date. Each day it falls on gets its own task (its own id). Days are made when the board is
opened (and at creation for the first day), never twice for the same day. Days nobody opened the board on are
made too (up to a month back, never before the repeat was created), so a weekly or monthly task can't be
skipped. Unfinished tasks carry forward: they stay on the list, overdue, until done.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.access import TASK_TV_PAGE
from taskboard.models import (
    OPEN_STATUSES,
    PRIORITY_CHOICES,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    PRIORITY_URGENT,
    REPEAT_CHOICES,
    STATUS_BLOCKED,
    STATUS_CANCELLED,
    STATUS_CHOICES,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    STATUS_PENDING,
    STATUS_TODO,
    BoardSettings,
    Department,
    Task,
    TaskEvent,
    TaskRole,
    TaskSeries,
)

PRIORITIES = dict(PRIORITY_CHOICES)
STATUSES = dict(STATUS_CHOICES)
REPEATS = dict(REPEAT_CHOICES)
REPEAT_LABELS = {"daily": "Every weekday (Mon–Fri)"}  # what the form shows; the stored value stays "daily"
SCOPES = ("today", "week", "all")
END_OF_DAY = time(23, 59, 59)
MAX_LIST = 500
MAX_TITLE, MAX_TEXT = 200, 5000
MAX_TARGET = 10000

# Rank of each group in the list (lower first).
RANK_URGENT, RANK_OVERDUE, RANK_SOON, RANK_HIGH, RANK_TODAY, RANK_NORMAL, RANK_LOW, RANK_DONE, RANK_CANCELLED = range(9)
FLAGS = {
    RANK_URGENT: "urgent",
    RANK_OVERDUE: "overdue",
    RANK_SOON: "due_soon",
    RANK_HIGH: "high",
    RANK_TODAY: "due_today",
    RANK_NORMAL: "normal",
    RANK_LOW: "low",
    RANK_DONE: "done",
    RANK_CANCELLED: "cancelled",
}


# ---------------------------------------------------------------- people and permissions


def is_admin(user) -> bool:
    return bool(user and (user.is_superuser or user.is_staff))


def is_tv_only(user) -> bool:
    """The office TV login (Users page: only "Task TV board only"): it may read the TV feed and nothing else."""
    if not user or user.is_staff or user.is_superuser:
        return False
    access = getattr(user, "page_access", None)
    return bool(access) and access.pages == [TASK_TV_PAGE]


def _role(user):
    try:
        return user.task_role
    except (ObjectDoesNotExist, AttributeError):
        return None


def can_manage(user) -> bool:
    """Create, assign, edit and cancel any task: the owner, admins and the people given the right."""
    role = _role(user)
    return is_admin(user) or bool(role and role.can_manage)


def can_approve(user) -> bool:
    """The people given "can approve". Until anyone is given it, admins approve, so nothing gets stuck."""
    role = _role(user)
    if role and role.can_approve:
        return True
    return is_admin(user) and not TaskRole.objects.filter(can_approve=True, user__is_active=True).exists()


def person(user) -> dict | None:
    if not user:
        return None
    return {"id": user.pk, "name": user.get_full_name() or user.email or user.username}


def people():
    """Who tasks can be assigned to. Not a login made only for the office TV (Users page: "Task TV board only")."""
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(page_access__pages=[TASK_TV_PAGE])
        .order_by("first_name", "last_name", "email")
    )


def visible_tasks(user, tv: bool = False):
    qs = Task.objects.select_related("department", "assignee", "completed_by", "approved_by", "series", "created_by")
    if tv:  # the TV never shows confidential tasks or ones kept off the TV
        return qs.filter(show_on_tv=True, confidential=False)
    if can_manage(user) or can_approve(user):
        return qs
    return qs.filter(Q(confidential=False) | Q(assignee=user) | Q(created_by=user))


def _can_act(user, task, manage: bool | None = None) -> bool:
    if manage is None:
        manage = can_manage(user)
    return manage or (task.assignee_id is not None and task.assignee_id == user.pk)


def permissions(user) -> dict:
    """Worked out once per request, not once per task (a board can list hundreds)."""
    return {"can_manage": can_manage(user), "can_approve": can_approve(user), "is_admin": is_admin(user)}


# ---------------------------------------------------------------- dates, order and counters


def _aware(day: date, at: time = time.min) -> datetime:
    return timezone.make_aware(datetime.combine(day, at))


def deadline(task) -> datetime | None:
    if not task.due_date:
        return None
    return _aware(task.due_date, task.due_time or END_OF_DAY)


def rank(task, now: datetime, soon_minutes: int) -> int:
    if task.status == STATUS_COMPLETED:
        return RANK_DONE
    if task.status == STATUS_CANCELLED:
        return RANK_CANCELLED
    if task.priority == PRIORITY_URGENT:
        return RANK_URGENT
    due = deadline(task)
    if due and due < now:
        return RANK_OVERDUE
    if due and due <= now + timedelta(minutes=soon_minutes):
        return RANK_SOON
    if task.priority == PRIORITY_HIGH:
        return RANK_HIGH
    if task.due_date and task.due_date == timezone.localtime(now).date():
        return RANK_TODAY
    return RANK_LOW if task.priority == PRIORITY_LOW else RANK_NORMAL


def sort_key(task, now: datetime, soon_minutes: int):
    group = rank(task, now, soon_minutes)
    if group in (RANK_DONE, RANK_CANCELLED):  # latest first
        stamp = task.completed_at or task.updated_at
        return (group, -(stamp.timestamp() if stamp else 0), task.pk)
    due = deadline(task)
    return (group, due.timestamp() if due else float("inf"), task.pk)


def bounds(scope: str, today: date) -> tuple[date, date | None]:
    """First and last day of the scope. Weeks are Sunday–Saturday, like the rest of the dashboard."""
    if scope == "week":
        first = today - timedelta(days=(today.weekday() + 1) % 7)
        return first, first + timedelta(days=6)
    if scope == "all":
        return today, None
    return today, today


def _completed_between(qs, first: date, last: date):
    return qs.filter(status=STATUS_COMPLETED, completed_at__gte=_aware(first), completed_at__lt=_aware(last + timedelta(days=1)))


def _open_in_scope(qs, last: date | None):
    qs = qs.filter(status__in=OPEN_STATUSES)
    return qs if last is None else qs.filter(Q(due_date__isnull=True) | Q(due_date__lte=last))


def _overdue(qs, now: datetime):
    local = timezone.localtime(now)
    return qs.filter(status__in=OPEN_STATUSES).filter(Q(due_date__lt=local.date()) | Q(due_date=local.date(), due_time__lt=local.time()))


def _target(departments, scope: str) -> int | None:
    field = "weekly_target" if scope == "week" else "daily_target"
    values = [getattr(d, field) for d in departments if getattr(d, field) is not None]
    return sum(values) if values else None


def progress(completed: int, target: int | None) -> dict:
    if not target:
        return {"completed": completed, "target": None, "percent": None, "remaining": None}
    return {"completed": completed, "target": target, "percent": round(completed / target * 100), "remaining": max(target - completed, 0)}


def counters(qs, scope: str, now: datetime, departments, with_target: bool = True) -> dict:
    """The four numbers and the progress bar. `scope` "all" counts like today."""
    today = timezone.localtime(now).date()
    first, last = bounds("week" if scope == "week" else "today", today)
    open_qs = _open_in_scope(qs, last)
    completed = _completed_between(qs, first, last).count()
    return {
        **progress(completed, _target(departments, scope) if with_target else None),
        "outstanding": open_qs.count(),
        "urgent": open_qs.filter(priority=PRIORITY_URGENT).count(),
        "overdue": _overdue(qs, now).count(),
        "period": "week" if scope == "week" else "today",
    }


def department_progress(qs, scope: str, now: datetime, departments) -> list[dict]:
    """Completed vs target per department (the TV's bars). Departments with no target and nothing done are left out."""
    today = timezone.localtime(now).date()
    first, last = bounds("week" if scope == "week" else "today", today)
    done = {}
    for dept_id in _completed_between(qs, first, last).values_list("department_id", flat=True):
        done[dept_id] = done.get(dept_id, 0) + 1
    rows = []
    for dept in departments:
        target = _target([dept], scope)
        if target is None and not done.get(dept.pk):
            continue
        rows.append({"id": dept.pk, "name": dept.name, **progress(done.get(dept.pk, 0), target)})
    return rows


# ---------------------------------------------------------------- recurring tasks


def falls_on(series: TaskSeries, day: date) -> bool:
    """Daily = every weekday, Monday to Friday (Peter, Dec 24 2026). Weekly = same weekday. Monthly = same date."""
    if day < series.start_date:
        return False
    if series.frequency == "daily":
        return day.weekday() < 5
    if series.frequency == "weekly":
        return day.weekday() == series.start_date.weekday()
    if series.frequency == "monthly":  # the 31st falls on the last day of shorter months
        return day.day == min(series.start_date.day, calendar.monthrange(day.year, day.month)[1])
    return True


def _make_from_series(series: TaskSeries, day: date):
    try:
        with transaction.atomic():
            task = Task.objects.create(
                series=series,
                series_day=day,
                due_date=day,
                **{f: getattr(series, f) for f in ("title", "instructions", "department", "assignee", "priority", "due_time", "show_on_tv", "confidential", "needs_approval", "created_by")},
            )
    except IntegrityError:  # made at the same moment by another request
        return None
    TaskEvent.objects.create(task=task, user=None, kind="created", detail={"repeat": series.frequency})
    return task


CATCH_UP_DAYS = 31


def ensure_recurring(today: date | None = None) -> int:
    """Makes the task for every day a repeating task fell on, up to today, that wasn't made yet. Safe to call often.

    Not only today: if nobody opened the board on a day (a weekend, a holiday), that day's task is made the next
    time, so it shows as overdue instead of never existing. Never before the repeat was created, never more than
    CATCH_UP_DAYS back.
    """
    today = today or timezone.localdate()
    oldest = today - timedelta(days=CATCH_UP_DAYS)
    # By the day each copy was made for (series_day), not its due date: moving a copy to another day doesn't
    # bring back the day it was moved from, nor block the day it was moved to.
    made_days = set(Task.objects.filter(series__isnull=False, series_day__gte=oldest).values_list("series_id", "series_day"))
    made = 0
    for series in TaskSeries.objects.filter(is_active=True, start_date__lte=today).select_related("department"):
        if not series.department.is_active:
            continue
        created = timezone.localtime(series.created_at).date() if series.created_at else series.start_date
        day = max(series.start_date, created, oldest)
        while day <= today:
            if (series.pk, day) not in made_days and falls_on(series, day):
                made += bool(_make_from_series(series, day))
            day += timedelta(days=1)
    return made


# ---------------------------------------------------------------- reading


def serialize(task, user, now: datetime, soon_minutes: int, tv: bool = False, perms: dict | None = None) -> dict:
    group = rank(task, now, soon_minutes)
    due = deadline(task)
    row = {
        "id": task.pk,
        "title": task.title,
        "department": {"id": task.department_id, "name": task.department.name},
        "assignee": person(task.assignee),
        "priority": task.priority,
        "status": task.status,
        "status_label": STATUSES.get(task.status, task.status),
        "due_date": task.due_date,
        "due_time": task.due_time.strftime("%H:%M") if task.due_time else None,
        "deadline": due,
        "flag": FLAGS[group],
        "rank": group,
        "repeat": task.series.frequency if task.series_id else None,
        "completed_at": task.completed_at,
    }
    if tv:
        return row
    perms = perms or permissions(user)
    row.update(
        {
            "instructions": task.instructions,
            "show_on_tv": task.show_on_tv,
            "confidential": task.confidential,
            "needs_approval": task.needs_approval,
            "blocked_reason": task.blocked_reason,
            "follow_up_date": task.follow_up_date,
            "submitted_at": task.submitted_at,
            "completed_by": person(task.completed_by),
            "approved_by": person(task.approved_by),
            "created_by": person(task.created_by),
            "created_at": task.created_at,
            "series_id": task.series_id,
            "series_active": bool(task.series_id and task.series.is_active),
            "can_edit": perms["can_manage"],
            "can_act": _can_act(user, task, perms["can_manage"]),
            "can_approve": perms["can_approve"],
        }
    )
    return row


def _int(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def board(user, *, scope="today", department=None, assignee=None, status="open", tv=False, now=None) -> dict:
    """Everything the board shows: the list (sorted), the counters, the departments' progress and the choices."""
    now = now or timezone.now()
    today = timezone.localtime(now).date()
    ensure_recurring(today)
    soon = BoardSettings.current().due_soon_minutes
    scope = scope if scope in SCOPES else "today"
    departments = list(Department.objects.filter(is_active=True))
    base = visible_tasks(user, tv)
    dept_id, assignee_id = _int(department), _int(assignee)
    if dept_id:
        base = base.filter(department_id=dept_id)
    if assignee_id:
        base = base.filter(assignee_id=assignee_id)
    shown_departments = [d for d in departments if d.pk == dept_id] if dept_id else departments

    first, last = bounds(scope, today)
    done_first, done_last = (first, last) if scope == "week" else (today, today)
    if status == "completed":
        rows = _completed_between(base, done_first, done_last)
    elif status == "cancelled":
        rows = base.filter(status=STATUS_CANCELLED, updated_at__gte=_aware(done_first))
    elif status == "overdue":
        rows = _overdue(base, now)
    elif status == "urgent":
        rows = _open_in_scope(base, last).filter(priority=PRIORITY_URGENT)
    elif status in OPEN_STATUSES:
        rows = _open_in_scope(base, last).filter(status=status)
    elif status == "all":
        rows = _open_in_scope(base, last) | _completed_between(base, done_first, done_last) | base.filter(status=STATUS_CANCELLED, updated_at__gte=_aware(done_first))
    else:  # open (default): what's left to do, then what was done in the period, struck out
        status = "open"
        rows = _open_in_scope(base, last) | _completed_between(base, done_first, done_last)
    tasks = sorted(rows.distinct()[: MAX_LIST * 2], key=lambda t: sort_key(t, now, soon))[:MAX_LIST]
    perms = {"can_manage": False, "can_approve": False, "is_admin": False} if tv else permissions(user)

    return {
        "now": now,
        "today": today,
        "scope": scope,
        "status": status,
        "tasks": [serialize(t, user, now, soon, tv, perms) for t in tasks],
        "counters": counters(base, scope, now, shown_departments, with_target=not assignee_id),
        "departments_progress": department_progress(base, scope, now, shown_departments),
        "due_soon_minutes": soon,
        "options": {
            "departments": [{"id": d.pk, "name": d.name} for d in departments],
            "people": [] if tv else [person(u) for u in people()],
            "priorities": [{"key": k, "label": v} for k, v in PRIORITY_CHOICES],
            "statuses": [{"key": k, "label": v} for k, v in STATUS_CHOICES],
            "repeats": [{"key": k, "label": REPEAT_LABELS.get(k, v)} for k, v in REPEAT_CHOICES],
        },
        "me": perms,
    }


def task_detail(user, pk) -> dict:
    task = visible_tasks(user).filter(pk=pk).first()
    if not task:
        raise LookupError("This task doesn't exist or isn't visible to you.")
    now = timezone.now()
    row = serialize(task, user, now, BoardSettings.current().due_soon_minutes)
    row["history"] = [
        {"at": e.at, "kind": e.kind, "user": person(e.user), "detail": e.detail} for e in task.events.select_related("user")[:100]
    ]
    return row


# ---------------------------------------------------------------- writing


def _text(value, label, limit, required=False) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"Enter a {label}.")
    if len(text) > limit:
        raise ValueError(f"The {label} is too long (at most {limit} characters).")
    return text


def _date(value, label="date"):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise ValueError(f"Enter a valid {label}.") from None


def _time(value):
    if value in (None, ""):
        return None
    try:
        return time.fromisoformat(str(value)[:5])
    except ValueError:
        raise ValueError("Enter a valid due time, like 14:00.") from None


def _bool(value) -> bool:
    return value is True or str(value).lower() in ("1", "true", "yes", "on")


def _department(value):
    dept = Department.objects.filter(pk=_int(value), is_active=True).first()
    if not dept:
        raise ValueError("Choose a department.")
    return dept


def _assignee(value):
    user = people().filter(pk=_int(value)).first()  # active, and not the office TV login
    if not user:
        raise ValueError("Choose who the task is assigned to.")
    return user


def _priority(value):
    if value not in PRIORITIES:
        raise ValueError("Choose a priority.")
    return value


def clean(data: dict) -> dict:
    """A full task from the form. Raises ValueError with a message for the person filling it in."""
    repeat = data.get("repeat") or ""
    if repeat and repeat not in REPEATS:
        raise ValueError("Choose how often it repeats.")
    # A time with no date would be dropped quietly (no deadline, never "due soon" or overdue).
    # A repeating task with no start date starts today, so its time is kept.
    if data.get("due_time") not in (None, "") and data.get("due_date") in (None, "") and not repeat:
        raise ValueError("Pick a due date for the due time, or clear the time.")
    return {
        "title": _text(data.get("title"), "task title", MAX_TITLE, required=True),
        "instructions": _text(data.get("instructions"), "instructions", MAX_TEXT),
        "department": _department(data.get("department")),
        "assignee": _assignee(data.get("assignee")),
        "priority": _priority(data.get("priority") or PRIORITY_NORMAL),
        "due_date": _date(data.get("due_date"), "due date"),
        "due_time": _time(data.get("due_time")),
        "show_on_tv": _bool(data.get("show_on_tv", True)),
        "confidential": _bool(data.get("confidential")),
        "needs_approval": _bool(data.get("needs_approval")),
        "repeat": repeat,
    }


def log(task, user, kind, **detail):
    TaskEvent.objects.create(task=task, user=user, kind=kind, detail=detail)


@transaction.atomic
def create_task(user, data: dict) -> dict:
    """Returns {"task": Task | None, "series": TaskSeries | None}. A repeating task's first day is made right away."""
    if not can_manage(user):
        raise PermissionError("Only the owner, admins and the people allowed to assign tasks can create them.")
    fields = clean(data)
    repeat = fields.pop("repeat")
    if not repeat:
        task = Task.objects.create(created_by=user, **fields)
        log(task, user, "created")
        return {"task": task, "series": None}
    today = timezone.localdate()
    start = fields.pop("due_date") or today
    series = TaskSeries.objects.create(created_by=user, frequency=repeat, start_date=start, **fields)
    # The first day it falls on, from the start date (or today, for a start date in the past): a daily task
    # starting on a Saturday begins on Monday.
    begin = max(start, today)
    first_day = next((begin + timedelta(days=i) for i in range(0, 62) if falls_on(series, begin + timedelta(days=i))), None)
    task = _make_from_series(series, first_day) if first_day else None
    if task:
        TaskEvent.objects.filter(task=task).update(user=user)
    return {"task": task, "series": series}


EDITABLE = ("title", "instructions", "department", "assignee", "priority", "due_date", "due_time", "show_on_tv", "confidential", "needs_approval")


@transaction.atomic
def update_task(user, pk, data: dict) -> Task:
    if not can_manage(user):
        raise PermissionError("Only the owner, admins and the people allowed to assign tasks can edit them.")
    task = Task.objects.select_for_update().filter(pk=pk).first()
    if not task:
        raise LookupError("This task doesn't exist.")
    merged = {f: getattr(task, f) for f in EDITABLE}
    merged["department"], merged["assignee"] = task.department_id, task.assignee_id
    merged["due_date"] = task.due_date.isoformat() if task.due_date else None
    merged["due_time"] = task.due_time.strftime("%H:%M") if task.due_time else None
    merged.update({k: v for k, v in data.items() if k in EDITABLE})
    fields = clean(merged)
    fields.pop("repeat")
    changed = {}
    for name, value in fields.items():
        old = getattr(task, name)
        if old != value:
            changed[name] = (old, value)
            setattr(task, name, value)
    if not changed:
        return task
    task.save()
    if "due_date" in changed or "due_time" in changed:
        log(task, user, "deadline", before=_deadline_text(changed, task, "before"), after=_deadline_text(changed, task, "after"))
    if "assignee" in changed:
        before, after = changed["assignee"]
        log(task, user, "assigned", before=(person(before) or {}).get("name"), after=(person(after) or {}).get("name"))
    others = [n for n in changed if n not in ("due_date", "due_time", "assignee")]
    if others:
        log(task, user, "edited", fields=others)
    if task.series_id and _bool(data.get("apply_to_series")):
        series = task.series
        for name in ("title", "instructions", "department", "assignee", "priority", "due_time", "show_on_tv", "confidential", "needs_approval"):
            setattr(series, name, getattr(task, name))
        series.save()
        log(task, user, "series_updated")
    return task


def _deadline_text(changed, task, which):
    index = 0 if which == "before" else 1
    day = changed["due_date"][index] if "due_date" in changed else task.due_date
    at = changed["due_time"][index] if "due_time" in changed else task.due_time
    if not day:
        return "No date"
    return f"{day:%b} {day.day}" + (f", {at:%H:%M}" if at else "")


ACTIONS = ("start", "complete", "reopen", "block", "approve", "reject", "cancel", "stop_repeating")


@transaction.atomic
def act(user, pk, action: str, data: dict | None = None) -> Task:
    """Changes a task's status. Raises ValueError (bad request), PermissionError or LookupError."""
    data = data or {}
    if action not in ACTIONS:
        raise ValueError("Unknown action.")
    task = Task.objects.select_for_update().filter(pk=pk).first()
    if not task or not visible_tasks(user).filter(pk=pk).exists():
        raise LookupError("This task doesn't exist or isn't visible to you.")
    now = timezone.now()
    before = task.status

    if action in ("approve", "reject"):
        if not can_approve(user):
            raise PermissionError("Only the people allowed to approve tasks can do this.")
        if task.status != STATUS_PENDING:
            raise ValueError("This task isn't waiting for approval.")
        if action == "approve":
            task.status, task.completed_at, task.approved_by = STATUS_COMPLETED, now, user
            task.completed_by = task.completed_by or user
        else:
            task.status, task.submitted_at, task.completed_by = STATUS_IN_PROGRESS, None, None
        task.save()
        log(task, user, action, before=before, after=task.status, note=_text(data.get("note"), "note", 1000))
        return task

    if action in ("cancel", "stop_repeating"):
        if not can_manage(user):
            raise PermissionError("Only the owner, admins and the people allowed to assign tasks can do this.")
        if action == "stop_repeating":
            if not task.series_id or not task.series.is_active:
                raise ValueError("This task doesn't repeat.")
            TaskSeries.objects.filter(pk=task.series_id).update(is_active=False)
            log(task, user, "stop_repeating")
            return task
        if task.status not in OPEN_STATUSES:
            raise ValueError("Only an open task can be cancelled.")
        task.status = STATUS_CANCELLED
        task.save()
        log(task, user, "status", before=before, after=task.status, note=_text(data.get("note"), "note", 1000))
        return task

    if not _can_act(user, task):
        raise PermissionError("You can only update tasks assigned to you.")

    if action == "start":
        if task.status not in (STATUS_TODO, STATUS_BLOCKED):
            raise ValueError("Only a task to do or blocked can be started.")
        task.status, task.blocked_reason, task.follow_up_date = STATUS_IN_PROGRESS, "", None
    elif action == "block":
        if task.status not in (STATUS_TODO, STATUS_IN_PROGRESS):
            raise ValueError("Only a task to do or in progress can be blocked.")
        reason = _text(data.get("reason"), "reason", 1000, required=True)
        follow_up = _date(data.get("follow_up_date"), "follow-up date")
        if not follow_up:
            raise ValueError("Enter a follow-up date.")
        task.status, task.blocked_reason, task.follow_up_date = STATUS_BLOCKED, reason, follow_up
    elif action == "complete":
        if task.status not in (STATUS_TODO, STATUS_IN_PROGRESS, STATUS_BLOCKED):
            raise ValueError("This task is already done or waiting for approval.")
        task.completed_by = user
        task.blocked_reason, task.follow_up_date = "", None
        if task.needs_approval and not can_approve(user):
            task.status, task.submitted_at = STATUS_PENDING, now
        else:
            task.status, task.completed_at, task.submitted_at = STATUS_COMPLETED, now, task.submitted_at
            task.approved_by = user if task.needs_approval else None
    elif action == "reopen":
        if task.status == STATUS_CANCELLED and not can_manage(user):
            raise PermissionError("Only the owner, admins and the people allowed to assign tasks can reopen a cancelled task.")
        if task.status not in (STATUS_COMPLETED, STATUS_CANCELLED, STATUS_PENDING):
            raise ValueError("This task is still open.")
        task.status = STATUS_TODO
        task.completed_at = task.submitted_at = None
        task.completed_by = task.approved_by = None
    task.save()
    log(task, user, "status", before=before, after=task.status, reason=task.blocked_reason if action == "block" else "")
    return task


# ---------------------------------------------------------------- settings (owner and admins)


def settings_payload() -> dict:
    roles = {r.user_id: r for r in TaskRole.objects.all()}
    return {
        "departments": [
            {"id": d.pk, "name": d.name, "daily_target": d.daily_target, "weekly_target": d.weekly_target} for d in Department.objects.filter(is_active=True)
        ],
        "people": [
            {
                **person(u),
                "email": u.email or u.username,
                "is_admin": is_admin(u),
                "can_manage": is_admin(u) or bool(roles.get(u.pk) and roles[u.pk].can_manage),
                "can_approve": bool(roles.get(u.pk) and roles[u.pk].can_approve),
            }
            for u in people()
        ],
        "due_soon_minutes": BoardSettings.current().due_soon_minutes,
    }


def _target_value(value, label):
    if value in (None, ""):
        return None
    try:
        number = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{label}: enter a whole number, or leave it empty for no target.") from None
    if number < 0 or number > MAX_TARGET:
        raise ValueError(f"{label}: enter a number between 0 and {MAX_TARGET}.")
    return number


@transaction.atomic
def save_settings(user, data: dict) -> dict:
    if not is_admin(user):
        raise PermissionError("Only the owner and admins can change the task settings.")
    for key in ("departments", "people"):
        rows = data.get(key)
        if rows is not None and (not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)):
            raise ValueError("Send the settings as lists.")
    departments = {d.pk: d for d in Department.objects.filter(is_active=True)}
    for row in data.get("departments") or []:
        dept = departments.get(_int(row.get("id")))
        if not dept:
            raise ValueError("Unknown department.")
        dept.daily_target = _target_value(row.get("daily_target"), f"{dept.name} daily target")
        dept.weekly_target = _target_value(row.get("weekly_target"), f"{dept.name} weekly target")
        dept.save(update_fields=["daily_target", "weekly_target"])
    users = {u.pk: u for u in people()}
    for row in data.get("people") or []:
        target = users.get(_int(row.get("id")))
        if not target:
            raise ValueError("Unknown person.")
        role = _role(target)
        # Admins always create and assign: keep what was stored for them, so it doesn't stick if they stop being admin.
        manage = bool(role and role.can_manage) if is_admin(target) else _bool(row.get("can_manage"))
        TaskRole.objects.update_or_create(user=target, defaults={"can_manage": manage, "can_approve": _bool(row.get("can_approve"))})
    if data.get("due_soon_minutes") not in (None, ""):
        minutes = _int(data.get("due_soon_minutes"))
        if minutes is None or minutes < 0 or minutes > 24 * 60:
            raise ValueError("“Due soon” must be between 0 and 1,440 minutes.")
        board_settings = BoardSettings.current()
        board_settings.due_soon_minutes = minutes
        board_settings.save(update_fields=["due_soon_minutes", "updated_at"])
    return settings_payload()
