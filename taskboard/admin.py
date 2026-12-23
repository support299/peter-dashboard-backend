from django.contrib import admin

from taskboard.models import BoardSettings, Department, Task, TaskEvent, TaskRole, TaskSeries


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ("name", "order", "daily_target", "weekly_target", "is_active")
    list_editable = ("order", "daily_target", "weekly_target", "is_active")


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ("title", "department", "assignee", "priority", "status", "due_date", "due_time", "completed_at")
    list_filter = ("status", "priority", "department")
    search_fields = ("title",)
    raw_id_fields = ("assignee", "created_by", "completed_by", "approved_by", "series")


@admin.register(TaskSeries)
class TaskSeriesAdmin(admin.ModelAdmin):
    list_display = ("title", "frequency", "start_date", "department", "assignee", "is_active")
    list_filter = ("frequency", "is_active")


@admin.register(TaskEvent)
class TaskEventAdmin(admin.ModelAdmin):
    list_display = ("task", "kind", "user", "at")
    list_filter = ("kind",)
    raw_id_fields = ("task", "user")


admin.site.register(TaskRole)
admin.site.register(BoardSettings)
