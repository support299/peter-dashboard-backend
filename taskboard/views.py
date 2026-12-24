"""Task API (/api/tasks/). Open to everyone signed in; what each person may do is checked in taskboard.services."""

from __future__ import annotations

import json
from functools import wraps

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from taskboard import services


def respond(payload, status=200):
    return JsonResponse({"ok": True, **payload}, status=status, encoder=DjangoJSONEncoder)


def error(message, status=400):
    return JsonResponse({"ok": False, "error": message}, status=status)


def not_for_tv(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if services.is_tv_only(request.user):
            return error("This login is for the task TV board only.", status=403)
        return view(request, *args, **kwargs)

    return wrapper


def not_for_tv(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if services.is_tv_only(request.user):
            return error("This login is for the task TV board only.", status=403)
        return view(request, *args, **kwargs)

    return wrapper


def _body(request) -> dict:
    try:
        data = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _json_only(request):
    # Changes only as JSON: another website can't send that from someone's browser without CORS permission.
    if request.content_type != "application/json":
        return error("Send the changes as JSON.", status=415)
    return None


def _run(fn):
    try:
        return fn()
    except PermissionError as exc:
        return error(str(exc), status=403)
    except LookupError as exc:
        return error(str(exc), status=404)
    except ValueError as exc:
        return error(str(exc))


def _board(request, tv=False):
    q = request.GET
    return respond(
        services.board(
            request.user,
            scope="today" if tv else q.get("scope") or "today",
            department=q.get("department"),
            assignee=None if tv else q.get("assignee"),
            status="open" if tv else q.get("status") or "open",
            tv=tv,
        )
    )


@csrf_exempt
@require_http_methods(["GET"])
def board_view(request):
    return _board(request)


@csrf_exempt
@require_http_methods(["GET"])
def tv_view(request):
    """The office TV: read-only, no confidential tasks and nothing kept off the TV."""
    return _board(request, tv=True)


@csrf_exempt
@require_http_methods(["POST"])
def create_view(request):
    bad = _json_only(request)
    if bad:
        return bad

    def go():
        made = services.create_task(request.user, _body(request))
        task, series = made["task"], made["series"]
        now = timezone.now()
        soon = services.BoardSettings.current().due_soon_minutes
        return respond(
            {
                "task": services.serialize(task, request.user, now, soon) if task else None,
                "series": {"id": series.pk, "frequency": series.frequency, "start_date": series.start_date} if series else None,
            },
            status=201,
        )

    return _run(go)


@csrf_exempt
@require_http_methods(["GET", "PATCH"])
def task_view(request, pk):
    if request.method == "PATCH":
        bad = _json_only(request)
        if bad:
            return bad
        body = _body(request)

        def edit():
            services.update_task(request.user, pk, body)
            return respond({"task": services.task_detail(request.user, pk)})

        return _run(edit)
    return _run(lambda: respond({"task": services.task_detail(request.user, pk)}))


@csrf_exempt
@require_http_methods(["POST"])
def action_view(request, pk):
    bad = _json_only(request)
    if bad:
        return bad
    body = _body(request)

    def go():
        services.act(request.user, pk, str(body.get("action") or ""), body)
        return respond({"task": services.task_detail(request.user, pk)})

    return _run(go)


@csrf_exempt
@require_http_methods(["GET", "PUT"])
def settings_view(request):
    if request.method == "PUT":
        bad = _json_only(request)
        if bad:
            return bad
        return _run(lambda: respond(services.save_settings(request.user, _body(request))))
    if not services.is_admin(request.user):
        return error("Only the owner and admins can see the task settings.", status=403)
    return respond(services.settings_payload())
