"""Drill-down lists: the records behind a Master Dashboard number."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import quote
from decimal import Decimal

from django.db.models import Max, Min, Q, Sum
from django.utils import timezone

from analytics.hub_models import HubComplaint, HubServiceCancellation
from financials.metrics import DRILL_PARTS, expense_drill
from insights.metrics import Metrics, allocated_visit_value
from insights.models import PAUSED_STATUSES, PRICING_INVOICE, STATUS_ACTIVE, STATUS_CANCELLED, RecurringPlan
from insights.periods import SHORT_KINDS, Period, aware
from operations.models import (
    CANCELLATION_JOB,
    CANCELLATION_REASON_CHOICES,
    CANCELLATION_REASON_GROUPS,
    CANCELLATION_VISIT,
    DIVISION_CHOICES,
    REVENUE_CATEGORY_CHOICES,
    CancellationRecord,
    Client,
    Invoice,
    Visit,
)

LIMIT = 1000
DIVISIONS = dict(DIVISION_CHOICES)
CATEGORIES = dict(REVENUE_CATEGORY_CHOICES)
REASONS = dict(CANCELLATION_REASON_CHOICES)


def col(key, label, kind="text"):
    return {"key": key, "label": label, "kind": kind}


def _local(dt):
    return timezone.localtime(dt).date() if dt else None


def _client_name(client):
    if not client:
        return "—"
    return client.name or client.company_name or " ".join(p for p in [client.first_name, client.last_name] if p) or "—"


def _person(employee) -> str:
    """A Jobber user's name ("Peter " in Jobber shows as "Peter"); blank when there's none, never an id."""
    if not employee:
        return ""
    return (employee.full_name or " ".join(p for p in [employee.first_name, employee.last_name] if p)).strip()


def _result(title, columns, rows, total_rows=None, **extra):
    return {"title": title, "columns": columns, "rows": rows[:LIMIT], "total_rows": total_rows if total_rows is not None else len(rows), **extra}


def drill(metrics: Metrics, key: str, period: Period, *, category: str = "") -> dict:
    handler = HANDLERS.get(key)
    if not handler:
        return _result("Not available", [], [], note="This number has no list behind it yet.")
    return handler(metrics, period, category=category)


# ——— revenue ———
def _revenue(metrics: Metrics, period: Period, category=""):
    lines = metrics._lines(period)
    title = "Revenue"
    if category:
        lines = lines.filter(revenue_category=category)
        title = f"Revenue · {CATEGORIES.get(category, category)}"
    rows = (
        lines.values(
            "invoice_id",
            "invoice__invoice_number",
            "invoice__issued_date",
            "invoice__client__name",
            "invoice__client__company_name",
            "invoice__invoice_status",
            "invoice__jobber_web_uri",
        )
        .annotate(net=Sum("net_total"), gross=Sum("total"), division=Max("division"))
        .order_by("-invoice__issued_date")
    )
    out = [
        {
            "id": row["invoice_id"],
            "kind": "invoices",
            "number": row["invoice__invoice_number"],
            "date": _local(row["invoice__issued_date"]),
            "client": row["invoice__client__name"] or row["invoice__client__company_name"] or "—",
            "division": DIVISIONS.get(row["division"], row["division"] or "—"),
            "status": (row["invoice__invoice_status"] or "").replace("_", " ").title(),
            "amount": row["net"],
            "link": row["invoice__jobber_web_uri"],
        }
        for row in rows
    ]
    total = sum((row["amount"] or Decimal(0) for row in out), Decimal(0))
    return _result(
        title,
        [col("number", "Invoice"), col("date", "Date", "date"), col("client", "Client"), col("division", "Division"), col("status", "Status"), col("amount", "Net revenue", "currency")],
        out,
        total=total,
    )


def _receivables(metrics: Metrics, period: Period, overdue=False, **_):
    qs = metrics._receivables().select_related("client")
    if overdue:
        qs = qs.filter(due_date__lt=aware(timezone.localdate()))
    rows = [
        {
            "id": inv.id,
            "kind": "invoices",
            "number": inv.invoice_number,
            "client": _client_name(inv.client),
            "issued": _local(inv.issued_date),
            "due": _local(inv.due_date),
            "status": (inv.invoice_status or "").replace("_", " ").title(),
            "balance": inv.balance,
            "link": inv.jobber_web_uri,
        }
        for inv in qs.order_by("due_date")
    ]
    return _result(
        "Overdue receivables" if overdue else "Accounts receivable",
        [col("number", "Invoice"), col("client", "Client"), col("issued", "Issued", "date"), col("due", "Due", "date"), col("status", "Status"), col("balance", "Balance", "currency")],
        rows,
        total=sum((r["balance"] or Decimal(0) for r in rows), Decimal(0)),
    )


def _top_clients(metrics: Metrics, period: Period, **_):
    revenue = metrics.value("revenue", period) or Decimal(0)
    rows = []
    for index, row in enumerate(metrics.top_clients(period, 25), start=1):
        rows.append(
            {
                "rank": index,
                "client": row["client"],
                "invoices": row["invoices"],
                "revenue": row["revenue"],
                "share": (row["revenue"] / revenue * 100).quantize(Decimal("0.1")) if revenue else None,
            }
        )
    return _result(
        "Top clients by revenue",
        [col("rank", "#", "count"), col("client", "Client"), col("invoices", "Invoices", "count"), col("revenue", "Revenue", "currency"), col("share", "% of revenue", "percent")],
        rows,
    )


# ——— visits ———
def _visit_value(visit):
    """Line-item price, or the visit's share of the monthly price for accounts priced from invoices."""
    plan = getattr(visit.job, "recurring_plan", None) if visit.job_id else None
    if plan and plan.pricing_source == PRICING_INVOICE:
        return allocated_visit_value(plan.effective_monthly_value, plan.visits_per_month)
    return visit.price_per_visit


def _web_link(*urls) -> str:
    """The first usable https link: anything else (empty, javascript:, …) is never shown as a button."""
    return next((url for url in urls if isinstance(url, str) and url.startswith("https://")), "")


def _visit_rows(qs):
    return [
        {
            "id": v.id,
            "ignore_key": v.external_id,  # what an ignore on "Visits to rebook" is stored by
            "kind": "visits",
            "date": _local(v.start_at),
            "client": _client_name(v.client),
            "title": v.title,
            "division": DIVISIONS.get(v.division, v.division or "—"),
            "team_leader": v.team_leader.full_name if v.team_leader else "",
            "amount": _visit_value(v),
            # Jobber has no page per visit: the job's page lists its visits (reschedule from there).
            "open": _web_link(v.job.jobber_web_uri if v.job_id else "", v.client.jobber_web_uri if v.client_id else ""),
            "open_label": "Open in Jobber ↗",
        }
        for v in qs.select_related("client", "team_leader", "job__recurring_plan").order_by("-start_at")[:LIMIT]
    ]


VISIT_COLUMNS = [col("open", "", "link"), col("date", "Date", "date"), col("client", "Client"), col("title", "Visit"), col("division", "Division"), col("team_leader", "Team leader"), col("amount", "Value", "currency")]


def _visits_completed(metrics, period, **_):
    qs = metrics._visits(period).filter(is_complete=True)
    return _result("Completed visits", VISIT_COLUMNS, _visit_rows(qs), total_rows=qs.count())


def _visits_planned(metrics, period, **_):
    qs = metrics._visits(period.whole()).filter(is_cancelled=False)
    return _result("Planned visits", VISIT_COLUMNS, _visit_rows(qs), total_rows=qs.count())


REBOOK_COLUMNS = [*VISIT_COLUMNS[:2], col("state", "Status"), *VISIT_COLUMNS[2:]]
# The Needs-attention lists an item can be ignored on (AttentionIgnore.list), as their titles read.
IGNORE_LISTS = {"visits_to_rebook": "Visits to rebook", "first_visits_to_confirm": "First visits to confirm", "complaints_overdue": "Overdue complaints"}


def _ignore_log_link(which: str, label: str) -> dict:
    return {"metric": "attention_ignore_log", "category": which, "title": f"Ignored · {IGNORE_LISTS[which]}", "label": label}


def _visits_to_rebook(metrics, period, **_):
    from insights.attention import REBOOK_DAYS, visits_to_rebook

    qs, older = visits_to_rebook(metrics)
    rows = _visit_rows(qs)
    for row in rows:
        row["state"] = "Not completed" if row["date"] else "Unscheduled"
    note = (
        f"Past visits never completed (last {REBOOK_DAYS} days), and unscheduled visits (no date in Jobber). "
        + (f"{older} older past visits aren't listed. " if older else "")
        + "Ignore takes a visit off the list; it is logged and can be undone."
    )
    return _result(
        "Visits to rebook", REBOOK_COLUMNS, rows, total_rows=qs.count(), note=note, kicker="As of today",
        editable="attention", ignore_list="visits_to_rebook", related=_ignore_log_link("visits_to_rebook", "Log of ignored visits"),
    )


def _revenue_expected(metrics, period, **_):
    from insights.targets import expected_visits

    qs = expected_visits(metrics)
    return _result("Bookings still to invoice this month", VISIT_COLUMNS, _visit_rows(qs), total_rows=qs.count(), kicker="This month")


CAPACITY_COLUMNS = [
    col("open", "", "link"),
    col("time", "Time"),
    col("client", "Client"),
    col("title", "Visit"),
    col("hours", "Hours (from instructions)"),
    col("check", "Check"),
    col("team_leader", "Team leader"),
]
def _clock(moment) -> str:
    """9:30 AM (works on every OS, unlike strftime's %-I)."""
    return f"{moment.hour % 12 or 12}:{moment:%M} {'AM' if moment.hour < 12 else 'PM'}"


HOURS_STATUS = {"ok": "", "range": "Range: higher number used", "missing": "No hours written", "unclear": "Several different numbers"}


def _capacity_rows(qs):
    from insights.capacity import parse_hours

    rows = []
    for v in qs.select_related("client", "team_leader", "job").order_by("start_at"):
        hours, status = parse_hours(v.instructions)
        start = timezone.localtime(v.start_at)
        end = timezone.localtime(v.end_at) if v.end_at else None
        rows.append(
            {
                "id": v.id,
                "date": start.date(),
                "time": _clock(start) + (f" – {_clock(end)}" if end else ""),
                "client": _client_name(v.client),
                "title": v.title,
                "hours": f"{hours:g} h" if hours is not None else "—",
                "check": HOURS_STATUS.get(status, status),
                "team_leader": v.team_leader.full_name if v.team_leader else "",
                "open": _web_link(v.job.jobber_web_uri if v.job_id else "", v.client.jobber_web_uri if v.client_id else ""),
                "open_label": "Open in Jobber ↗",
            }
        )
    return rows


def _capacity_visits(metrics, start, end):
    qs = Visit.objects.filter(integration=metrics.integration, start_at__gte=aware(start), start_at__lt=aware(end + timedelta(days=1)), is_cancelled=False).exclude(
        client__is_internal=True
    )
    return qs.filter(division=metrics.division) if metrics.division else qs


def _capacity_day(metrics, period, category="", **_):
    """One day of the forecast: the cleaners on the Available Cleaners task and the visits (time slots) behind the number."""
    from datetime import date as _date

    from analytics.hub_models import HubLeaveRequest
    from insights.capacity import _adjust_for_leave, capacity_days

    try:
        day = _date.fromisoformat(category)
    except ValueError:
        return _result("Day not found", [], [], note="Pick a day in the capacity view.")
    row = capacity_days(metrics.integration, day, day, metrics.division)[0]
    leave = list(HubLeaveRequest.objects.filter(status__in=["approved", "pending"], start_date__lte=day, end_date__gte=day))
    _adjust_for_leave(row, [r for r in leave if r.status == "approved"], [r for r in leave if r.status == "pending"])
    people = ", ".join(row["cleaners"]) or "no Available Cleaners task for this day"
    note = f"Available cleaners: {people}."
    if row["on_leave"]:
        note += f" Off (approved time off): {', '.join(row['on_leave'])}."
    if row["pending_leave"]:
        note += f" Time off waiting for approval: {', '.join(row['pending_leave'])}."
    if row["task_notes"]:
        note += f" Task notes (not counted): {row['task_notes']}"
    return _result(f"{day:%A, %B} {day.day}", CAPACITY_COLUMNS, _capacity_rows(_capacity_visits(metrics, day, day)), note=note, kicker="Capacity")


REVENUE_DAY_COLUMNS = [
    col("open", "", "link"),
    col("time", "Time"),
    col("client", "Client"),
    col("title", "Visit"),
    col("status", "Status"),
    col("division", "Division"),
    col("team_leader", "Team leader"),
    col("amount", "Value before tax", "currency"),
]


def _revenue_day(metrics, period, category="", **_):
    """One day of Revenue by day: its visits and their value. Past days count completed visits only."""
    from datetime import date as _date

    from insights.daily_revenue import minimums, scope_of

    try:
        day = _date.fromisoformat(category)
    except ValueError:
        return _result("Day not found", [], [], note="Pick a day in Revenue by day.")
    today = timezone.localdate()
    qs = Visit.objects.filter(integration=metrics.integration, is_cancelled=False, start_at__gte=aware(day), start_at__lt=aware(day + timedelta(days=1))).exclude(
        client__is_internal=True
    )
    if metrics.division:
        qs = qs.filter(division=metrics.division)
    rows = []
    for v in qs.select_related("client", "team_leader", "job__recurring_plan").order_by("start_at", "id"):
        start, end = timezone.localtime(v.start_at), timezone.localtime(v.end_at) if v.end_at else None
        rows.append(
            {
                "id": v.id,
                "time": _clock(start) + (f" – {_clock(end)}" if end else ""),
                "client": _client_name(v.client),
                "title": v.title,
                "status": "Completed" if v.is_complete else ("Not completed" if day < today else "Scheduled"),
                "division": DIVISIONS.get(v.division, v.division or "—"),
                "team_leader": v.team_leader.full_name if v.team_leader else "",
                "amount": _visit_value(v),
                "open": _web_link(v.job.jobber_web_uri if v.job_id else "", v.client.jobber_web_uri if v.client_id else ""),
                "open_label": "Open in Jobber ↗",
            }
        )
    if day < today:
        note = "Day already over: only completed visits count. Visits not marked completed in Jobber are listed but not added."
    else:
        note = "Every visit not cancelled counts. A visit with no price in Jobber counts as $0: add its price in Jobber."
    mins = minimums(scope_of(metrics.division))
    if day.weekday() < 5 and (mins["revenue"] is not None or mins["visits"] is not None):
        parts = ([f"${mins['revenue']:,.0f}"] if mins["revenue"] is not None else []) + ([f"{mins['visits']} visits"] if mins["visits"] is not None else [])
        note += f" Minimum: {' and '.join(parts)} per weekday."
    return _result(f"{day:%A, %B} {day.day}", REVENUE_DAY_COLUMNS, rows, note=note, kicker="Revenue by day")


HOURS_FIX_COLUMNS = [
    col("open", "", "link"),
    col("client", "Client"),
    col("job", "Job"),
    col("check", "Problem"),
    col("visits", "Visits affected", "count"),
    col("next", "Next visit", "date"),
    col("written", "Instructions now"),
]


def _capacity_review(metrics, period, **_):
    """
    Hours for the manager to fix in Jobber (Peter, Nov 26 2026): jobs with visits in the next 4 weeks
    whose instructions have no hours or several different numbers. One row per job, since writing the
    hours in the job's instructions is how it's fixed; visits without a job are listed on their own.
    """
    from insights.capacity import FORECAST_WEEKS, NEEDS_FIX, parse_hours

    today = timezone.localdate()
    end = today - timedelta(days=(today.weekday() + 1) % 7) + timedelta(days=7 * FORECAST_WEEKS - 1)
    groups = {}
    for v in _capacity_visits(metrics, today, end).select_related("client", "job").order_by("start_at"):
        _, status = parse_hours(v.instructions)
        if status not in NEEDS_FIX:
            continue
        key = v.job_id or f"visit-{v.id}"
        row = groups.get(key)
        if row is None:
            text = " ".join((v.instructions or "").split())
            row = groups[key] = {
                "id": key,
                "client": _client_name(v.client),
                "job": (v.job.title if v.job_id else "") or v.title,
                "statuses": set(),
                "visits": 0,
                "next": timezone.localtime(v.start_at).date(),
                "written": (text[:90] + "…") if len(text) > 90 else (text or "(empty)"),
                "open": _web_link(v.job.jobber_web_uri if v.job_id else "", v.client.jobber_web_uri if v.client_id else ""),
                "open_label": "Open in Jobber ↗",
            }
        row["statuses"].add(status)
        row["visits"] += 1
    rows = []
    for row in groups.values():
        statuses = row.pop("statuses")
        row["check"] = HOURS_STATUS["unclear" if "unclear" in statuses else "missing"]
        rows.append(row)
    rows.sort(key=lambda r: (r["next"], r["client"]))
    note = (
        "These count 0 hours in the capacity forecast. Open the job in Jobber and add a line with the cleaner-hours to its "
        "instructions, like “Hours: 6” (any other numbers are then ignored), making sure its upcoming visits have them too. A job drops off this list "
        "once Jobber sends the change (within minutes, or by the nightly sync)."
    )
    return _result("Hours to fix in Jobber", HOURS_FIX_COLUMNS, rows, note=note, kicker="Next 4 weeks")


def _touch_ups(metrics, period, **_):
    qs = metrics._visits(period).filter(is_touch_up=True, is_cancelled=False)
    return _result("Touch-up / redo visits", VISIT_COLUMNS, _visit_rows(qs), total_rows=qs.count())


BOOKING_COLUMNS = [col("date", "Approved", "date"), col("client", "Client"), col("source", "Booked through"), col("title", "Quote / services"), col("kind", "Type"), col("amount", "Amount", "currency")]


def _booking_rows(bookings):
    return [
        {
            "id": f"{b.source}-{b.id}",
            "ignore_key": f"{b.source}-{b.id}",
            "date": _local(b.approved),
            "client": b.name or "—",
            "source": b.reference,
            "title": b.title,
            "kind": b.kind,
            "amount": b.amount,
            "link": b.link,
        }
        for b in bookings
    ]


def _bookings_won(metrics, period, **_):
    rows = _booking_rows(reversed(metrics.won_bookings(period)))
    return _result("Bookings won", BOOKING_COLUMNS, rows, note="Accepted Jobber quotes and Pricing Calculator bookings the client approved, except those that became a recurring job.")


def _first_visits_to_confirm(metrics, period, **_):
    from insights.attention import first_visits_to_confirm
    from insights.bookings import CONFIRM_DAYS

    rows = _booking_rows(first_visits_to_confirm(metrics))
    return _result(
        "First visits to confirm", BOOKING_COLUMNS, rows, kicker="As of today",
        note=f"Bookings approved in the last {CONFIRM_DAYS} days with no visit scheduled in Jobber yet. Ignore takes one off the list; it is logged and can be undone.",
        editable="attention", ignore_list="first_visits_to_confirm", related=_ignore_log_link("first_visits_to_confirm", "Log of ignored bookings"),
    )


RECURRING_QUOTE_COLUMNS = [
    col("open", "", "link"),
    col("date", "Clean date", "date"),
    col("client", "Client"),
    col("title", "Visit"),
    col("division", "Division"),
    col("team_leader", "Team leader"),
    col("waiting", "Waiting"),
]


def _waiting(since, now) -> str:
    days = (now - since).days
    return f"{days} days" if days > 1 else "1 day"


def _needs_recurring_quote(metrics, period, **_):
    from insights.attention import RECURRING_QUOTE_DAYS, _done_at, needs_recurring_quote

    now = timezone.now()
    rows = [
        {
            "id": v.id,
            "date": _local(v.start_at),
            "client": _client_name(v.client),
            "title": v.title,
            "division": DIVISIONS.get(v.division, v.division or "—"),
            "team_leader": v.team_leader.full_name if v.team_leader else "",
            "waiting": _waiting(_done_at(v), now),
            # The client's page in Jobber is where the quote gets created.
            "open": _web_link(v.client.jobber_web_uri, v.job.jobber_web_uri if v.job_id else ""),
            "open_label": "Open in Jobber ↗",
        }
        for v in needs_recurring_quote(metrics, now)
    ]
    note = (
        f"One-off first and deep cleans (\"First Clean\", \"Deep Clean\", \"Premier\") completed more than 24 hours ago (last {RECURRING_QUOTE_DAYS} days) "
        "with no \"Recurring Service\" quote sent since they were booked, for clients with no recurring job. A client leaves the list "
        "once the quote is sent in Jobber, or declined (archived). Ignore takes a client off by hand; it is logged, can be undone, "
        "and a new first or deep clean brings them back."
    )
    return _result(
        "Needs recurring quote", RECURRING_QUOTE_COLUMNS, rows, note=note, kicker="As of today", editable="recurring_quote",
        related={"metric": "recurring_quote_log", "title": "Ignored clients · log", "label": "Log of ignored clients"},
    )


RECURRING_QUOTE_LOG_COLUMNS = [
    col("ignored_at", "Ignored on", "date"),
    col("client", "Client"),
    col("title", "Clean"),
    col("date", "Clean date", "date"),
    col("reason", "Reason"),
    col("by", "Ignored by"),
    col("status", "Status"),
]


def _recurring_quote_log(metrics, period, **_):
    """Every client taken off "Needs recurring quote" by hand, latest first, with who undid it."""
    from insights.models import RecurringQuoteIgnore

    qs = RecurringQuoteIgnore.objects.filter(integration=metrics.integration)
    rows = [
        {
            "id": row.id,
            "ignored_at": _local(row.ignored_at),
            "client": row.client_name,
            "title": row.visit_title,
            "date": _local(row.covers_until),
            "reason": row.reason,
            "by": row.ignored_by_name,
            "status": f"Undone by {row.undone_by_name or 'someone'}, {_local(row.undone_at):%b} {_local(row.undone_at).day}" if row.undone_at else "Ignored",
            "can_undo": not row.undone_at,
        }
        for row in qs[:LIMIT]
    ]
    note = "Clients taken off \"Needs recurring quote\" by hand. Undo puts the client back on the list (if they still need a quote)."
    return _result(
        "Ignored clients · log", RECURRING_QUOTE_LOG_COLUMNS, rows, total_rows=qs.count(), note=note, kicker="Needs recurring quote",
        editable="recurring_quote_log",
        related={"metric": "needs_recurring_quote", "title": "Needs recurring quote", "label": "← Back to the list"},
    )


# ——— clients ———
def _client_rows(metrics: Metrics, ids):
    stats = (
        Visit.objects.filter(integration=metrics.integration, client_id__in=ids, is_cancelled=False)
        .values("client_id")
        .annotate(
            last=Max("start_at", filter=Q(is_complete=True)),
            next=Min("start_at", filter=Q(is_complete=False, start_at__gte=timezone.now())),
        )
    )
    by_client = {row["client_id"]: row for row in stats}
    first = metrics.first_visit_dates()
    rows = []
    for client in Client.objects.filter(id__in=ids).order_by("name"):
        info = by_client.get(client.id, {})
        rows.append(
            {
                "id": client.id,
                "kind": "clients",
                "client": _client_name(client),
                "division": DIVISIONS.get(client.division, client.division or "—"),
                "first_visit": first.get(client.id),
                "last_visit": _local(info.get("last")),
                "next_visit": _local(info.get("next")),
            }
        )
    return rows


CLIENT_COLUMNS = [col("client", "Client"), col("division", "Division"), col("first_visit", "First visit", "date"), col("last_visit", "Last completed visit", "date"), col("next_visit", "Next visit", "date")]


def _client_set(name, title):
    def handler(metrics, period, **_):
        ids = metrics.client_flows(period)[name]
        return _result(title, CLIENT_COLUMNS, _client_rows(metrics, ids))

    return handler


# ——— recurring plans ———
def plan_row(plan: RecurringPlan) -> dict:
    return {
        "id": plan.id,
        "client": plan.name,
        "client_id": plan.client_id,
        "division": DIVISIONS.get(plan.division, plan.division or "—"),
        "service": plan.service,
        "frequency": plan.frequency,
        "visit_value": plan.visit_value,
        "monthly_value": plan.effective_monthly_value,
        "pricing_source": plan.pricing_source,
        "pricing_label": plan.get_pricing_source_display(),
        "detected_monthly_value": plan.monthly_value,
        "manual_monthly_value": plan.manual_monthly_value,
        "status": plan.status,
        "detected_status": plan.detected_status,
        "status_override": plan.status_override,
        "pause_reason": plan.pause_reason,
        "pause_start": plan.pause_start,
        "expected_return": plan.expected_return,
        "manual_note": plan.manual_note,
        "start_date": plan.start_date,
        "end_date": plan.end_date,
        # Jobs are synced without their Jobber link, so fall back to the client's Jobber page.
        "link": (plan.job.jobber_web_uri if plan.job_id else "") or (plan.client.jobber_web_uri if plan.client_id else ""),
        "old_tab": _old_tab(plan),
    }


def _old_tab(plan):
    """What the old MRR tab recorded for this plan (sales person, reason it ended…), if it's linked."""
    booking = next(iter(plan.old_bookings.all()), None) if plan.pk else None
    if not booking:
        return None
    return {
        "id": booking.id,
        "status": booking.status,
        "monthly_value": booking.monthly_value,
        "start_date": booking.start_date,
        "end_date": booking.end_date,
        "sales_person": booking.sales_person,
        "method": booking.method,
        "cancellation_reason": booking.cancellation_reason,
        "notes": booking.notes or booking.client_comments,
    }


PLAN_COLUMNS = [
    col("client", "Client"),
    col("service", "Service"),
    col("frequency", "Frequency"),
    col("visit_value", "Price", "currency"),
    col("pricing_label", "Priced from"),
    col("monthly_value", "MRR", "currency"),
    col("status", "Status", "status"),
    col("start_date", "Start", "date"),
    col("end_date", "End", "date"),
]


def _effective(qs, statuses):
    q = Q(status_override__in=statuses) | Q(status_override="", detected_status__in=statuses)
    return qs.filter(q)


def _plans(title, statuses):
    def handler(metrics, period, **_):
        qs = _effective(metrics.plans().select_related("job", "client").prefetch_related("old_bookings"), statuses).order_by("name")
        return _result(title, PLAN_COLUMNS, [plan_row(p) for p in qs], editable="plans")

    return handler


def _new_recurring_jobs(metrics, period, **_):
    qs = metrics.plans().select_related("job", "client").prefetch_related("old_bookings").filter(start_date__gte=period.start, start_date__lte=period.end).order_by("start_date")
    return _result("New recurring jobs", PLAN_COLUMNS, [plan_row(p) for p in qs], editable="plans")


def _cancelled_recurring_jobs(metrics, period, **_):
    qs = _effective(metrics.plans().select_related("job", "client").prefetch_related("old_bookings"), [STATUS_CANCELLED]).filter(
        end_date__gte=period.start, end_date__lte=period.end
    )
    return _result("Cancelled recurring jobs", PLAN_COLUMNS, [plan_row(p) for p in qs.order_by("end_date")], editable="plans")


# Peter (Nov 24, 2026): "Created" is the day the job was made in Jobber; "Booked date" is the day the
# cleaning is booked for (its first visit that isn't cancelled), blank while it isn't scheduled.
# "Created by" is the job's Salesperson: Jobber doesn't share who made a job, so the team sets the
# Salesperson when creating one (Peter agreed, Nov 25, 2026). Blank when it isn't set.
ONE_OFF_COLUMNS = [
    col("created", "Created", "date"),
    col("booked", "Booked date", "date"),
    col("client", "Client"),
    col("job", "Job"),
    col("created_by", "Created by"),
    col("division", "Division"),
    col("status", "Status"),
    col("value", "Value before tax", "currency"),
    col("priced_from", "Price from"),
]


def _new_one_off_jobs(metrics, period, **_):
    values = metrics.one_off_values(period)
    invoiced = metrics.one_off_invoiced(period)
    jobs = list(metrics.new_one_off_jobs(period).select_related("client", "salesperson").order_by("source_created_at"))
    first_visit = dict(
        Visit.objects.filter(job__in=jobs, is_cancelled=False, start_at__isnull=False)
        .values("job_id").annotate(first=Min("start_at")).values_list("job_id", "first")
    )
    rows = [
        {
            "created": timezone.localtime(job.source_created_at).date() if job.source_created_at else None,
            "booked": timezone.localtime(first_visit[job.id]).date() if job.id in first_visit else None,
            "client": _client_name(job.client),
            "job": job.title,
            "created_by": _person(job.salesperson),
            "division": DIVISIONS.get(job.division, job.division or "—"),
            "status": (job.job_status or "").replace("_", " ").capitalize(),
            "value": values.get(job.id, Decimal(0)),
            "priced_from": "Invoice" if job.id in invoiced else "Job price (not invoiced yet)",
        }
        for job in jobs
    ]
    return _result("One-off jobs created", ONE_OFF_COLUMNS, rows, total=sum((row["value"] for row in rows), Decimal(0)))


MOVEMENT_COLUMNS = [
    col("client", "Client"),
    col("month", "Month", "month"),
    col("last_visit", "Last cleaning", "date"),
    col("service", "Frequency"),
    col("division", "Division"),
    col("before", "MRR before", "currency"),
    col("after", "MRR after", "currency"),
    col("change", "Change", "currency"),
    col("reason", "Cancellation reason"),
]


def _movement(title, kinds):
    def handler(metrics, period, **_):
        result = metrics.mrr(period)
        rows = [dict(row) for row in result.rows if row["type"] in kinds] if result.available else []
        _attach_reasons(metrics, rows, period)
        _attach_last_visits(metrics, rows)
        for row in rows:
            row["division"] = DIVISIONS.get(row["division"], row["division"] or "—")
        total = sum((row["change"] for row in rows), Decimal(0))
        # A day or week lists each start or cancellation on its date, not by month.
        columns = [col("month", "Date", "date") if c["key"] == "month" else c for c in MOVEMENT_COLUMNS] if period.kind in SHORT_KINDS else MOVEMENT_COLUMNS
        return _result(title, columns, rows, total=total)

    return handler


def _norm(name):
    return " ".join((name or "").lower().split())


def _attach_reasons(metrics: Metrics, rows, period: Period):
    """
    Reason a recurring client left: the Hub's Service Cancellation Form first
    (matched by Jobber client id, else by name, within ~2 months of the period),
    then the reason set on the Jobber 'Cancelled Job' record.
    """
    churned = [row for row in rows if row.get("client_id") and row["type"] == "churned"]
    reasons = {}
    if churned:
        client_ids = [row["client_id"] for row in churned]
        # Jobber's "Cancelled job" / "Cancelled visit" tasks are a secondary signal: the team doesn't use
        # them consistently (a client who stopped may be logged as a cancelled visit), so take either,
        # within two months of the period.
        nearby = CancellationRecord.objects.filter(
            integration=metrics.integration, client_id__in=client_ids,
            task_date__gte=period.start - timedelta(days=60), task_date__lte=period.end + timedelta(days=31),
        ).order_by("task_date")
        for client_id, reason, notes in nearby.values_list("client_id", "reason", "notes"):
            reasons[client_id] = REASONS.get(reason) or notes or reasons.get(client_id) or "Cancellation task in Jobber"
        clients = {c.id: c for c in Client.objects.filter(id__in=client_ids).only("id", "external_id", "name")}
        by_jobber = {c.external_id: c.id for c in clients.values()}
        by_name = {_norm(c.name): c.id for c in clients.values() if c.name}
        forms = HubServiceCancellation.objects.filter(
            submitted_date__gte=period.start - timedelta(days=60), submitted_date__lte=period.end + timedelta(days=31)
        ).order_by("submitted_at")
        for form in forms:
            client_id = by_jobber.get(form.client_jobber_id) or by_name.get(_norm(form.client_name))
            if client_id:
                detail = ", ".join(form.sub_reasons or [])
                reasons[client_id] = f"{form.reason} ({detail})" if detail else form.reason
    for row in rows:
        row["reason"] = reasons.get(row.get("client_id"), "")


CANCELLED_COLUMNS = [
    col("client", "Client"),
    col("closed", "Closed in Jobber", "date"),
    col("last_visit", "Last cleaning", "date"),
    col("service", "Frequency"),
    col("division", "Division"),
    col("monthly_value", "Monthly value", "currency"),
    col("reason", "Cancellation reason"),
]


def _cancelled_recurring_clients(metrics, period, **_):
    rows = [dict(row, type="churned") for row in metrics.cancelled_clients(period)]
    _attach_reasons(metrics, rows, period)
    _attach_last_visits(metrics, rows)
    for row in rows:
        row["division"] = DIVISIONS.get(row["division"], row["division"] or "—")
    return _result("Cancelled jobs (clients lost)", CANCELLED_COLUMNS, rows, total=sum((row["monthly_value"] for row in rows), Decimal(0)))


def _attach_last_visits(metrics: Metrics, rows):
    ids = {row["client_id"] for row in rows if row.get("client_id")}
    last = dict(
        Visit.objects.filter(integration=metrics.integration, client_id__in=ids, is_complete=True)
        .values("client_id")
        .annotate(last=Max("start_at"))
        .values_list("client_id", "last")
    )
    for row in rows:
        when = last.get(row.get("client_id"))
        row["last_visit"] = timezone.localtime(when).date() if when else None


def _lost_recurring_clients(metrics, period, **_):
    result = metrics.mrr(period)
    rows = [dict(row) for row in result.rows if row["type"] == "churned"] if result.available else []
    _attach_reasons(metrics, rows, period)
    _attach_last_visits(metrics, rows)
    for row in rows:
        row["division"] = DIVISIONS.get(row["division"], row["division"] or "—")
    columns = [col("month", "Closed", "date") if c["key"] == "month" else c for c in MOVEMENT_COLUMNS] if period.kind in SHORT_KINDS else MOVEMENT_COLUMNS
    return _result("Recurring clients lost", columns, rows, total=sum((row["change"] for row in rows), Decimal(0)))


# ——— cancellations ———
def cancellation_row(record) -> dict:
    return {
        "id": record.id,
        "type": "Visit" if record.cancellation_type == CANCELLATION_VISIT else "Recurring job",
        "date": record.task_date,
        "client": record.client_name or _client_name(record.client),
        "division": DIVISIONS.get(record.division, record.division or "—"),
        "value": record.value,
        "reason": record.reason,
        "reason_label": REASONS.get(record.reason, ""),
        "reason_group": CANCELLATION_REASON_GROUPS.get(record.reason, ""),
        "reason_notes": record.reason_notes,
        "notes": record.notes,
    }


CANCEL_COLUMNS = [
    col("date", "Date", "date"),
    col("type", "Type"),
    col("client", "Client"),
    col("division", "Division"),
    col("value", "Value", "currency"),
    col("reason_label", "Reason"),
    col("reason_notes", "Notes"),
]


def _cancellations(title, kind, internal=False):
    def handler(metrics, period, **_):
        qs = metrics.cancellations(period, kind).select_related("client")
        if internal:
            qs = qs.filter(reason__in=[r for r, g in CANCELLATION_REASON_GROUPS.items() if g == "internal"])
        rows = [cancellation_row(r) for r in qs.order_by("-task_date", "-id")]
        return _result(title, CANCEL_COLUMNS, rows, total=sum((r["value"] or Decimal(0) for r in rows), Decimal(0)), editable="cancellations")

    return handler


# ——— Hub: feedback, Google, complaints, hours, absences, service cancellations ———
def _names(people):
    return ", ".join(p.get("name") or "" for p in people or [] if p.get("name"))


REVIEW_COLUMNS = [
    col("date", "Date", "date"),
    col("source", "Source"),
    col("client", "Client"),
    col("rating", "Rating", "count"),
    col("cleaners", "Cleaners"),
    col("comment", "Comment"),
]
REVIEW_SOURCES = {"how_are_we_doing": "How are we doing?", "review_your_recent_experience": "Recent experience", "google": "Google"}


def _review_rows(qs):
    return [
        {
            "id": r.id,
            "date": r.submitted_date,
            "source": REVIEW_SOURCES.get(r.source, r.source),
            "client": r.client_name,
            "rating": r.rating,
            "cleaners": _names(r.cleaners),
            "comment": " · ".join(t for t in [r.comment, r.improvement_area] if t),
        }
        for r in qs.order_by("-submitted_at")
    ]


def _feedback(metrics, period, **_):
    return _result("Hub feedback", REVIEW_COLUMNS, _review_rows(metrics.feedback(period)))


def _google_new(metrics, period, **_):
    qs = metrics.google().filter(submitted_date__gte=period.start, submitted_date__lte=period.end)
    return _result("New Google reviews", REVIEW_COLUMNS, _review_rows(qs))


def _google_all(metrics, period, **_):
    return _result("Google reviews", REVIEW_COLUMNS, _review_rows(metrics.google().filter(submitted_date__lte=period.end)))


# Opens the complaint's edit dialog in the Hub (log in first if needed), to update or resolve it.
HUB_SUBMISSION_URL = "https://hub.cleanonthego.com/admin/submissions/{id}"

COMPLAINT_COLUMNS = [
    col("open", "", "link"),
    col("date", "Date", "date"),
    col("client", "Client"),
    col("type", "Type"),
    col("team_leader", "Team leader"),
    col("responsible", "Responsible"),
    col("team", "Team"),
    col("status", "Status"),
    col("resolved", "Resolved", "date"),
    col("days", "Days to resolve", "count"),
    col("what_happened", "What happened"),
    col("how_fixed", "How it was fixed"),
]


def _complaint_rows(qs):
    rows = []
    for c in qs.order_by("-event_date", "-id"):
        rows.append(
            {
                "id": c.id,
                "ignore_key": c.external_id,
                "date": c.event_date,
                "client": c.client_name,
                "type": c.complaint_type,
                "team_leader": (c.team_leader or {}).get("name") or "Not recorded",
                "responsible": _names(c.responsible),
                "team": _names(c.team),
                "status": (c.status or "").replace("_", " ").capitalize(),
                "resolved": c.resolved_date,
                "days": (c.resolved_date - c.event_date).days if c.resolved_date and c.event_date else None,
                "what_happened": c.what_happened,
                "how_fixed": c.how_fixed,
                "open": HUB_SUBMISSION_URL.format(id=quote(str(c.external_id), safe="")) if c.external_id else "",
                "open_label": "Open in Hub ↗",
            }
        )
    return rows


def _complaints(metrics, period, **_):
    return _result("Complaints", COMPLAINT_COLUMNS, _complaint_rows(metrics.complaints(period)))


def _complaints_open(metrics, period, **_):
    qs = metrics.complaints(period).exclude(status=HubComplaint.STATUS_RESOLVED)
    return _result("Complaints not resolved yet", COMPLAINT_COLUMNS, _complaint_rows(qs))


def _complaints_overdue(metrics, period, **_):
    from insights.attention import overdue_complaints

    return _result(
        "Overdue complaints", COMPLAINT_COLUMNS, _complaint_rows(overdue_complaints(metrics)), kicker="As of today",
        note="Open for more than 1 business day, until marked resolved in the Hub. Ignore takes one off the list; it is logged and can be undone.",
        editable="attention", ignore_list="complaints_overdue", related=_ignore_log_link("complaints_overdue", "Log of ignored complaints"),
    )


IGNORE_LOG_COLUMNS = [
    col("ignored_at", "Ignored on", "date"),
    col("client", "Client"),
    col("title", "Item"),
    col("date", "Date", "date"),
    col("reason", "Reason"),
    col("by", "Ignored by"),
    col("status", "Status"),
]


def _attention_ignore_log(metrics, period, category="", **_):
    """Everything taken off one Needs-attention list by hand, latest first, with who undid it."""
    from insights.models import AttentionIgnore

    if category not in IGNORE_LISTS:
        return _result("Not available", [], [], note="This list has no log.")
    qs = AttentionIgnore.objects.filter(integration=metrics.integration, list=category)
    rows = [
        {
            "id": row.id,
            "ignored_at": _local(row.ignored_at),
            "client": row.client_name,
            "title": row.title,
            "date": row.item_date,
            "reason": row.reason,
            "by": row.ignored_by_name,
            "status": f"Undone by {row.undone_by_name or 'someone'}, {_local(row.undone_at):%b} {_local(row.undone_at).day}" if row.undone_at else "Ignored",
            "can_undo": not row.undone_at,
        }
        for row in qs[:LIMIT]
    ]
    return _result(
        f"Ignored · {IGNORE_LISTS[category]}", IGNORE_LOG_COLUMNS, rows, total_rows=qs.count(), kicker="Log",
        note=f"Taken off \"{IGNORE_LISTS[category]}\" by hand. Undo puts it back on the list (if it still needs attention).",
        editable="attention_log",
        related={"metric": category, "title": IGNORE_LISTS[category], "label": "← Back to the list"},
    )


def _complaints_resolved(metrics, period, **_):
    qs = metrics._hub_clients(HubComplaint.objects.filter(resolved_date__gte=period.start, resolved_date__lte=period.end))
    return _result("Complaints resolved", COMPLAINT_COLUMNS, _complaint_rows(qs))


def _labour_hours(metrics, period, **_):
    rows = [
        {
            "date": h.date,
            "employee": h.employee_name,
            "hours": h.hours_worked,
            "regular": h.regular_hours,
            "drive": h.drive_time_hours,
            "overtime": h.overtime_hours,
            "source": h.source.capitalize(),
        }
        for h in metrics.hours(period).order_by("-date", "employee_name")
    ]
    return _result(
        "Labour hours (Jobber timesheets via the Hub)",
        [
            col("date", "Date", "date"),
            col("employee", "Employee"),
            col("hours", "Hours worked", "count"),
            col("regular", "Regular", "count"),
            col("drive", "Drive time", "count"),
            col("overtime", "Overtime", "count"),
            col("source", "Source"),
        ],
        rows,
        total=None,
    )


def _late_arrivals(metrics, period, **_):
    rows = [
        {"date": row.date, "employee": row.employee_name, "comment": row.comment}
        for row in metrics.late_arrivals(period).order_by("-date", "employee_name")[:LIMIT]
    ]
    return _result("Late arrivals", [col("date", "Date", "date"), col("employee", "Employee"), col("comment", "Comment")], rows, total=None)


def _absences(metrics, period, **_):
    """One row per person per day, the way Absence days counts them."""
    from analytics.hub_models import HubAbsence

    rows = []
    for (_, day), source in metrics.absence_person_days(period).items():
        if isinstance(source, HubAbsence):
            kind, how, note = source.type_label or source.type.capitalize(), "New Absence form", source.comment
        else:
            kind, how, note = "Absent", "Time-off request", (source.status or "").capitalize()
        rows.append({"date": day, "employee": source.employee_name, "type": kind, "how": how, "note": note})
    rows.sort(key=lambda row: (row["date"], row["employee"]), reverse=True)
    return _result(
        "Absences",
        [col("date", "Date", "date"), col("employee", "Employee"), col("type", "Type"), col("how", "Reported through"), col("note", "Comment")],
        rows,
        note="Sick and absent entries from the Hub's New Absence form, plus Absent time-off requests that weren't rejected (weekdays). The same person on the same day counts once.",
    )


def _service_cancellations(metrics, period, **_):
    rows = [
        {
            "date": f.submitted_date,
            "client": f.client_name,
            "frequency": f.frequency,
            "plan": f.plan_type,
            "reason": f.reason,
            "details": ", ".join(f.sub_reasons or []),
            "comments": f.comments,
        }
        for f in metrics.service_cancellations(period).order_by("-submitted_at")
    ]
    return _result(
        "Service cancellation forms",
        [
            col("date", "Date", "date"),
            col("client", "Client"),
            col("frequency", "Frequency"),
            col("plan", "Plan"),
            col("reason", "Reason"),
            col("details", "Details"),
            col("comments", "Comments"),
        ],
        rows,
    )


HANDLERS = {
    "revenue": _revenue,
    "receivables": _receivables,
    "receivables_overdue": lambda m, p, **kw: _receivables(m, p, overdue=True),
    "top_clients": _top_clients,
    "visits_completed": _visits_completed,
    "visits_planned": _visits_planned,
    "touch_ups": _touch_ups,
    "active_clients": _client_set("end", "Active clients at end of period"),
    "active_clients_start": _client_set("start", "Active clients at start of period"),
    "new_clients": _client_set("new", "New clients"),
    "returning_clients": _client_set("returning", "Returning clients"),
    "gained_clients": _client_set("gained", "Clients gained"),
    "lost_clients": _client_set("lost", "Lost clients"),
    "recurring_clients": _plans("Active and paused recurring plans", [STATUS_ACTIVE, *PAUSED_STATUSES]),
    "mrr_plans": _plans("Active recurring plans", [STATUS_ACTIVE]),
    "paused_clients": _plans("Paused recurring plans", list(PAUSED_STATUSES)),
    "new_recurring_jobs": _new_recurring_jobs,
    "new_one_off_jobs": _new_one_off_jobs,
    "cancelled_recurring_jobs": _cancelled_recurring_jobs,
    "lost_recurring_clients": _lost_recurring_clients,
    "cancelled_recurring_clients": _cancelled_recurring_clients,
    "mrr_new": _movement("New MRR", {"new"}),
    "mrr_expansion": _movement("Expansion MRR", {"expansion"}),
    "mrr_reactivated": _movement("Reactivated MRR", {"reactivated"}),
    "mrr_contraction": _movement("Contraction MRR", {"contraction"}),
    "mrr_churned": _movement("Lost MRR", {"churned"}),
    "mrr_paused": _movement("Paused / resumed MRR", {"paused", "resumed"}),
    "mrr_untracked": _movement("MRR changes before tracking started", {"untracked"}),
    "cancelled_visits": _cancellations("Cancelled visits", CANCELLATION_VISIT),
    "cancelled_visits_internal": _cancellations("Cancellations caused internally", CANCELLATION_VISIT, internal=True),
    "cancelled_jobs": _cancellations("Cancelled recurring jobs (Jobber tasks)", CANCELLATION_JOB),
    "feedback": _feedback,
    "google_reviews": _google_all,
    "google_new_reviews": _google_new,
    "complaints": _complaints,
    "complaints_open": _complaints_open,
    "complaints_overdue": _complaints_overdue,
    "visits_to_rebook": _visits_to_rebook,
    "revenue_expected": _revenue_expected,
    "bookings_won": _bookings_won,
    "capacity_day": _capacity_day,
    "capacity_review": _capacity_review,
    "revenue_day": _revenue_day,
    "first_visits_to_confirm": _first_visits_to_confirm,
    "needs_recurring_quote": _needs_recurring_quote,
    "recurring_quote_log": _recurring_quote_log,
    "attention_ignore_log": _attention_ignore_log,
    "complaints_resolved": _complaints_resolved,
    "labour_hours": _labour_hours,
    "late_arrivals": _late_arrivals,
    "absences": _absences,
    "service_cancellations": _service_cancellations,
    **{key: (lambda k: lambda m, p, **kw: expense_drill(m, p, k))(key) for key in DRILL_PARTS},
}


# ——— sales funnel & payments ———
LEAD_STAGE_FILTERS = {
    "leads": ("Leads", lambda lead: True),
    "leads_prospects": ("New prospects", lambda lead: not lead.existing_client),
    "leads_quoted": ("Prospects who got a quote", lambda lead: not lead.existing_client and lead.quoted),
    "leads_accepted": ("Prospects who accepted", lambda lead: not lead.existing_client and lead.accepted),
    "leads_won": ("Prospects who became clients", lambda lead: not lead.existing_client and lead.first_clean),
    "leads_recurring": ("Prospects who became recurring", lambda lead: not lead.existing_client and lead.recurring),
    "leads_open": ("Open leads", lambda lead: not lead.existing_client and not lead.accepted and not lead.first_clean),
}


def _stage(lead):
    if lead.existing_client:
        return "Existing client"
    if lead.recurring:
        return "Recurring client"
    if lead.first_clean:
        return "First cleaning done"
    if lead.accepted:
        return "Accepted"
    return "Quoted" if lead.quoted else "Lead"


def _leads(key):
    title, keep = LEAD_STAGE_FILTERS[key]

    def handler(metrics, period, **_):
        rows = [
            {
                "date": lead.date,
                "client": lead.name,
                "source": "Pricing Calculator" if lead.source == "calculator" else "Jobber request",
                "channel": lead.channel,
                "stage": _stage(lead),
                "first_clean": lead.first_clean,
                "touches": lead.touches,
                "link": lead.link,
            }
            for lead in sorted(metrics.period_leads(period), key=lambda item: item.date, reverse=True)
            if keep(lead)
        ]
        return _result(
            title,
            [
                col("date", "Lead date", "date"),
                col("client", "Name"),
                col("source", "Came from"),
                col("channel", "Heard about us / source"),
                col("stage", "Where they are now"),
                col("first_clean", "First cleaning", "date"),
                col("touches", "Quotes / requests", "count"),
            ],
            rows,
            total=None,
        )

    return handler


def _payments(metrics, period, **_):
    qs = metrics.payments(period).select_related("client", "invoice").order_by("-entry_date", "-id")
    rows = [
        {
            "date": _local(p.entry_date),
            "client": _client_name(p.client),
            "number": p.invoice.invoice_number if p.invoice else "—",
            "type": (p.payment_type or p.adjustment_type or "").replace("_", " ").capitalize() or "—",
            "amount": p.amount,
            "link": p.invoice.jobber_web_uri if p.invoice else (p.client.jobber_web_uri if p.client else ""),
        }
        for p in qs[:LIMIT]
    ]
    total = qs.aggregate(s=Sum("amount"))["s"] or Decimal(0)
    return _result(
        "Payments received",
        [col("date", "Paid on", "date"), col("client", "Client"), col("number", "Invoice"), col("type", "Type"), col("amount", "Amount", "currency")],
        rows,
        total_rows=qs.count(),
        total=total,
    )


HANDLERS.update({key: _leads(key) for key in LEAD_STAGE_FILTERS})
HANDLERS["payments"] = _payments
