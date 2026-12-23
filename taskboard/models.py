"""
Task management (Peter, Dec 21 2026): one central task store for every dashboard.

Phase 1 shows it at the bottom of the Manager Overview and on an office TV board. Later the CEO/Admin task
dashboard, the Employee Hub and automatic tasks (Insights alerts, Jobber) use these same records through
taskboard.services, so nothing is built twice. `source` / `source_ref` are there for those automatic tasks.

Peter's choices (Dec 22 2026):
- tasks are assigned to people who log into Insights;
- departments: Office, Sales, Operations, Admin, Quality Control, Inventory, Marketing, Accounting, Advertising,
  Automations, Misc Tasks;
- the owner, admins and the people given "can create and assign" create and assign tasks; everyone updates
  and completes their own;
- targets are per department, the company target is their total;
- tasks needing approval are approved by the people given "can approve" (Cassidy, admins Peter picks).
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

PRIORITY_URGENT, PRIORITY_HIGH, PRIORITY_NORMAL, PRIORITY_LOW = "urgent", "high", "normal", "low"
PRIORITY_CHOICES = [(PRIORITY_URGENT, "Urgent"), (PRIORITY_HIGH, "High"), (PRIORITY_NORMAL, "Normal"), (PRIORITY_LOW, "Low")]

STATUS_TODO = "todo"
STATUS_IN_PROGRESS = "in_progress"
STATUS_BLOCKED = "blocked"
STATUS_PENDING = "pending_approval"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
STATUS_CHOICES = [
    (STATUS_TODO, "To do"),
    (STATUS_IN_PROGRESS, "In progress"),
    (STATUS_BLOCKED, "Blocked"),
    (STATUS_PENDING, "Pending approval"),
    (STATUS_COMPLETED, "Completed"),
    (STATUS_CANCELLED, "Cancelled"),
]
OPEN_STATUSES = (STATUS_TODO, STATUS_IN_PROGRESS, STATUS_BLOCKED, STATUS_PENDING)

REPEAT_DAILY, REPEAT_WEEKLY, REPEAT_MONTHLY = "daily", "weekly", "monthly"
REPEAT_CHOICES = [(REPEAT_DAILY, "Daily"), (REPEAT_WEEKLY, "Weekly"), (REPEAT_MONTHLY, "Monthly")]

DEPARTMENTS = [
    "Office",
    "Sales",
    "Operations",
    "Admin",
    "Quality Control",
    "Inventory",
    "Marketing",
    "Accounting",
    "Advertising",
    "Automations",
    "Misc Tasks",
]


class Department(models.Model):
    name = models.CharField(max_length=60, unique=True)
    order = models.PositiveIntegerField(default=0)
    daily_target = models.PositiveIntegerField(null=True, blank=True, help_text="Tasks to complete per day. Empty = no target.")
    weekly_target = models.PositiveIntegerField(null=True, blank=True, help_text="Tasks to complete per week (Sunday–Saturday). Empty = no target.")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class TaskRole(models.Model):
    """What a person may do beyond their own tasks. The owner and admins always create and assign."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="task_role")
    can_manage = models.BooleanField(default=False, help_text="Create, assign, edit and cancel any task.")
    can_approve = models.BooleanField(default=False, help_text="Approve tasks marked “Manager approval required”.")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user} · manage={self.can_manage} approve={self.can_approve}"


class BoardSettings(models.Model):
    """One row (pk=1): board-wide settings."""

    due_soon_minutes = models.PositiveIntegerField(default=120, help_text="A task due within this many minutes sorts right after overdue ones.")
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def current(cls) -> "BoardSettings":
        row, _ = cls.objects.get_or_create(pk=1)
        return row


class TaskFields(models.Model):
    """What a task and a repeating task's template share."""

    title = models.CharField(max_length=200)
    instructions = models.TextField(blank=True, default="")
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default=PRIORITY_NORMAL)
    due_time = models.TimeField(null=True, blank=True)
    show_on_tv = models.BooleanField(default=True)
    confidential = models.BooleanField(default=False)
    needs_approval = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class TaskSeries(TaskFields):
    """A repeating task: one Task is made for each day it falls on (daily / same weekday / same day of the month)."""

    frequency = models.CharField(max_length=10, choices=REPEAT_CHOICES)
    start_date = models.DateField()
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.title} ({self.frequency})"


class Task(TaskFields):
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_TODO, db_index=True)
    due_date = models.DateField(null=True, blank=True, db_index=True)
    series = models.ForeignKey(TaskSeries, on_delete=models.SET_NULL, null=True, blank=True, related_name="tasks")
    series_day = models.DateField(
        null=True, blank=True, help_text="For a repeating task: the day of the repeat it was made for. Its due date can be moved; this stays."
    )
    blocked_reason = models.TextField(blank=True, default="")
    follow_up_date = models.DateField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True, help_text="Marked done, waiting for approval.")
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    completed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Automatic tasks later (Insights alerts, Jobber): where it came from, so the same one isn't made twice.
    source = models.CharField(max_length=40, default="manual")
    source_ref = models.CharField(max_length=120, blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["series", "series_day"], name="taskboard_one_task_per_series_day")]

    def __str__(self):
        return self.title


class TaskEvent(models.Model):
    """Every change: created, edited, status, deadline, assignee. The log Peter asked for."""

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="events")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    kind = models.CharField(max_length=30)
    detail = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-at", "-id"]
