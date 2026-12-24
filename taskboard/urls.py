from django.urls import path

from accounts.authz import protect
from taskboard import views


def staff_side(view):
    """Everything but the TV feed: refused for the office TV login (a shared password on a screen in the office)."""
    return protect(views.not_for_tv(view))


urlpatterns = [
    path("board/", staff_side(views.board_view)),
    path("tv/", protect(views.tv_view)),
    path("tasks/", staff_side(views.create_view)),
    path("tasks/<int:pk>/", staff_side(views.task_view)),
    path("tasks/<int:pk>/action/", staff_side(views.action_view)),
    path("settings/", staff_side(views.settings_view)),
]
