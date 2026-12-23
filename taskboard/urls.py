from django.urls import path

from accounts.authz import protect
from taskboard import views

urlpatterns = [
    path("board/", protect(views.board_view)),
    path("tv/", protect(views.tv_view)),
    path("tasks/", protect(views.create_view)),
    path("tasks/<int:pk>/", protect(views.task_view)),
    path("tasks/<int:pk>/action/", protect(views.action_view)),
    path("settings/", protect(views.settings_view)),
]
