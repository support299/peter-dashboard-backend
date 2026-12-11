"""
Cleaner-hours capacity from Jobber (Peter, Nov 2026). Groundwork: not shown to Cassidy until it has
been checked against a real week with Peter.

Booked hours  = the cleaner-hours written in each visit's Instructions: a line "Hours: 6" first (Peter, Dec 5 2026),
                otherwise "4hr job", "5h job", "3.5 hours", or "Estimated hours: 6–7" from the Pricing
                Calculator. The number is
                the whole visit's labour, however many cleaners go. Each visit counts once; cancelled
                visits don't count. A range ("8-10h job") counts the upper number, so free time is
                never overstated. Visits with no hours or several different numbers count 0 and are
                listed for the manager to fix in Jobber (Peter, Nov 26 2026: ranges no longer listed).
Available     = that day's Jobber task "Available Cleaners": each cleaner once × 6.5 h, read from the
                title ("Available Cleaners: Vicky ATL, Leanna TL, …"). The people assigned to the task
                are only used when the title has no names: on production the same 3 office people are
                assigned to every task (Nov 2026), so assignment isn't the day's crew. No task, or no
                names: "Availability unconfirmed".
Bookable      = available − booked, never below 0; anything over is a Shortfall.

Available hours are one company total (the task covers everyone). Absences come from the Hub's
leave records only, never from Jobber "(Absence)" tasks, so nothing is counted twice.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

HOURS_PER_CLEANER = Decimal("6.5")
CAPACITY_TITLE = "available cleaners"

_NUMBER = r"(\d+(?:[.,]\d+)?)"
_UNIT = r"\s*(?:h\b|hr\b|hrs\b|hour\b|hours\b|heure\b|heures\b|h(?=\s*job))"
_TO = r"\s*(?:-|–|—|to|à)\s*"
RANGE = re.compile(_NUMBER + _TO + _NUMBER + _UNIT, re.I)
SINGLE = re.compile(_NUMBER + _UNIT, re.I)
# The word first, as Pricing Calculator jobs write it: "Estimated labor hours: 6.25–7.22". Only with
# "estimated" or "labo(u)r" in front, so "Office hours: 9-5" or "Arrival hours: 9-11" are never read as work.
LABELLED = re.compile(
    r"\b(?:estimated|labou?r)\s+(?:labou?r\s+)?(?:hours?|hrs?|heures?)\s*[:=]\s*" + _NUMBER + r"(?:" + _TO + _NUMBER + r")?", re.I
)
# A line of its own starting with "Hours: 6" (Peter, Dec 5 2026: the office adds it to each job). When there is one, it
# is the job's hours and every other number in the instructions is ignored ("7h job with the basement", "Monthly 7.5h").
# Only at the start of a line (after any bullet, "1.", emoji, ** or spaces), so "Office hours: 9-5" never counts; the ":"
# is needed ("Hours 2 cleaners" isn't hours), and it never reads past the end of the line. A time of day
# ("Hours: 9am-5pm", "9:00-17:00", "6h30") isn't hours: the line is skipped and the rest is read as before.
_GAP = r"[ \t*_]*"
_LINE_TO = r"[ \t]*(?:-|–|—|to|à)[ \t]*"
_NOT_TIME = r"(?!\d|[.,]\d|[ \t]*[ap]\.?m\b|[:h]\d)"
HOURS_LINE = re.compile(
    r"^[^\w\n]*(?:\d+[.)][ \t]*)?[^\w\n]*(?:hours?|hrs?|heures?)" + _GAP + r"[:=]" + _GAP
    + _NUMBER + _NOT_TIME + r"(?:" + _LINE_TO + _NUMBER + _NOT_TIME + r")?(?!" + _LINE_TO + r"\d)",
    re.I | re.M,
)
# Only these need someone to write the hours in Jobber; a range is counted (its higher number).
NEEDS_FIX = ("missing", "unclear")
SUFFIXES = re.compile(r"\b(?:A?TL|team lead(?:er)?)\b\.?", re.I)


def is_capacity_task(title: str | None) -> bool:
    return (title or "").strip().lower().startswith(CAPACITY_TITLE)


def _num(text: str) -> Decimal:
    return Decimal(text.replace(",", "."))


def parse_hours(text: str | None) -> tuple[Decimal | None, str]:
    """(hours, status): ok, range (upper number used), missing, or unclear (several different numbers)."""
    text = text or ""
    lines = [(a, b) for a, b in HOURS_LINE.findall(text) if _num(b or a)]  # "Hours: 0" isn't hours
    if lines:
        values = {max(_num(a), _num(b or a)) for a, b in lines}
        if len(values) > 1:
            return None, "unclear"  # two "Hours:" lines that disagree
        return values.pop(), "range" if any(b for a, b in lines) else "ok"
    labelled = LABELLED.findall(text)
    ranges = RANGE.findall(text) + [(a, b) for a, b in labelled if b]
    if ranges:
        values = {max(_num(a), _num(b)) for a, b in ranges}
        return (values.pop(), "range") if len(values) == 1 else (None, "unclear")
    values = {_num(n) for n in SINGLE.findall(text)} | {_num(a) for a, b in labelled}
    values.discard(Decimal(0))
    if not values:
        return None, "missing"
    if len(values) > 1:
        return None, "unclear"
    return values.pop(), "ok"


def task_cleaners(task) -> tuple[list[str], str]:
    """(people, how): the names in the title; the users assigned to the task only when the title has none."""
    title = task.title or ""
    names = title.split(":", 1)[1] if ":" in title else ""
    people = []
    for raw in re.split(r"[,;/&\n]| and ", names):
        # "Kim (Contractor)": the bracket is a label, not part of the name; contractors count like anyone.
        name = SUFFIXES.sub("", re.sub(r"\([^)]*\)", "", raw)).strip(" .-–()")
        if name and name.lower() not in {n.lower() for n in people}:
            people.append(name)
    if people:
        return people, "title"
    payload = task.source_payload or {}
    assigned = [n.get("id") for n in ((payload.get("assignedUsers") or {}).get("nodes") or []) if n and n.get("id")]
    return (sorted(set(assigned)), "assigned") if assigned else ([], "none")


def capacity_days(integration, start: date, end: date, division: str = "") -> list[dict]:
    """One row per day: booked hours (and by division), available hours, bookable, shortfall, and what to review."""
    from django.utils import timezone

    from operations.models import JobberTask, Visit

    days = {start + timedelta(days=i): None for i in range((end - start).days + 1)}
    lo = timezone.make_aware(timezone.datetime.combine(start, timezone.datetime.min.time()))
    hi = timezone.make_aware(timezone.datetime.combine(end + timedelta(days=1), timezone.datetime.min.time()))
    booked = defaultdict(lambda: Decimal(0))  # the chosen division's (all of them when none is picked)
    booked_all = defaultdict(lambda: Decimal(0))  # every division: what the shared crew's free hours come from
    by_division = defaultdict(lambda: defaultdict(Decimal))
    review = defaultdict(list)
    visits = Visit.objects.filter(integration=integration, start_at__gte=lo, start_at__lt=hi, is_cancelled=False).exclude(
        client__is_internal=True
    )
    for visit in visits.select_related("client").only("id", "job_id", "start_at", "instructions", "title", "division", "client__name"):
        day = timezone.localtime(visit.start_at).date()
        hours, status = parse_hours(visit.instructions)
        if hours is not None:
            booked_all[day] += hours
        if division and visit.division != division:
            continue
        if hours is not None:
            booked[day] += hours
            by_division[day][visit.division or "unassigned"] += hours
        if status in NEEDS_FIX:
            review[day].append(
                {"visit_id": visit.id, "job_id": visit.job_id, "client": visit.client.name if visit.client else "", "title": visit.title, "status": status, "hours": hours}
            )

    tasks = {}
    for task in JobberTask.objects.filter(integration=integration, due_at__gte=lo, due_at__lt=hi).order_by("due_at"):
        if is_capacity_task(task.title):
            tasks.setdefault(timezone.localtime(task.due_at).date(), task)

    out = []
    for day in days:
        task = tasks.get(day)
        people, how = task_cleaners(task) if task else ([], "none")
        available = HOURS_PER_CLEANER * len(people) if people else None
        row = {
            "date": day,
            "booked": booked[day],
            "booked_all": booked_all[day],
            "booked_by_division": dict(by_division[day]),
            "cleaners": people,
            "cleaners_from": how,
            "available": available,
            "availability": "confirmed" if available is not None else "unconfirmed",
            # The crew is shared by every division (Peter, Dec 11 2026), so bookable and shortfall are always the
            # whole company's, also with a division picked; only "booked" (and what to review) is the division's.
            "bookable": max(available - booked_all[day], Decimal(0)) if available is not None else None,
            "shortfall": max(booked_all[day] - available, Decimal(0)) if available is not None else None,
            "task_notes": (task.instructions or "").strip() if task else "",
            "review": review[day],
        }
        out.append(row)
    return out


def week_totals(days: list[dict]) -> dict:
    """Bookable and shortfall add up separately: Tuesday's openings don't cover Wednesday's shortage."""
    confirmed = [d for d in days if d["available"] is not None]
    open_days = [d for d in confirmed if d["bookable"] is not None]
    return {
        "booked": sum((d["booked"] for d in days), Decimal(0)),
        "booked_all": sum((d["booked_all"] for d in days), Decimal(0)),
        "available": sum((d["available"] for d in confirmed), Decimal(0)) if confirmed else None,
        "bookable": sum((d["bookable"] for d in open_days), Decimal(0)) if open_days else None,
        "shortfall": sum((d["shortfall"] for d in open_days), Decimal(0)) if open_days else None,
        "unconfirmed_days": len(days) - len(confirmed),
        "to_review": sum(len(d["review"]) for d in days),
    }


# ——— Four-week forecast for the Manager overview (Peter, Nov 2026) ———
FORECAST_WEEKS = 4
REVIEW_STAFFING_WEEKS = 3  # confirmed shortages this many weeks in a row: "Review staffing"


def _first(name: str) -> str:
    return (name or "").strip().split(" ")[0].lower()


def _on_leave(people: list[str], requests: list) -> list[str]:
    """
    Names on the day's task that match someone on leave: the full name, or the first name when either
    side only has a first name ("Rose" on the task, "Rose Fong" in the Hub, or the other way round).
    """
    out = []
    for person in people:
        low = " ".join(person.strip().lower().split())
        for request in requests:
            full = " ".join((request.employee_name or "").strip().lower().split())
            if not full:
                continue
            if low == full or ((" " not in low or " " not in full) and _first(low) == _first(full)):
                out.append(person)
                break
    return out


def _adjust_for_leave(row: dict, approved: list, pending: list) -> dict:
    """
    Approved time off takes the person off that day's available hours; pending requests show as a
    separate "if approved" figure. Only people actually named on the day's task are taken off, so
    someone the office already left off the task isn't subtracted twice.
    """
    row["on_leave"], row["pending_leave"] = [], []
    row["if_approved"] = None
    if row["available"] is None:
        return row
    off = _on_leave(row["cleaners"], approved)
    if off:
        row["on_leave"] = off
        row["cleaners"] = [p for p in row["cleaners"] if p not in off]
        row["available"] = HOURS_PER_CLEANER * len(row["cleaners"])
    maybe = _on_leave(row["cleaners"], pending)
    row["pending_leave"] = maybe
    booked = row["booked_all"]
    row["bookable"] = max(row["available"] - booked, Decimal(0))
    row["shortfall"] = max(booked - row["available"], Decimal(0))
    if maybe:
        available = row["available"] - HOURS_PER_CLEANER * len(maybe)
        row["if_approved"] = {
            "available": available,
            "bookable": max(available - booked, Decimal(0)),
            "shortfall": max(booked - available, Decimal(0)),
        }
    return row


def forecast(integration, today: date, division: str = "") -> dict:
    """
    Today to the end of the 4th week (weeks Sunday–Saturday, like the rest of the dashboard).
    Always looks ahead from today, whatever period the page above is showing.
    """
    from analytics.hub_models import HubLeaveRequest

    first_week = today - timedelta(days=(today.weekday() + 1) % 7)
    end = first_week + timedelta(days=7 * FORECAST_WEEKS - 1)
    days = capacity_days(integration, today, end, division)

    leave = list(HubLeaveRequest.objects.filter(status__in=["approved", "pending"], start_date__lte=end, end_date__gte=today))
    for row in days:
        on_day = [r for r in leave if r.start_date and r.end_date and r.start_date <= row["date"] <= r.end_date]
        _adjust_for_leave(row, [r for r in on_day if r.status == "approved"], [r for r in on_day if r.status == "pending"])
        # Not with a division picked: one division's hours over the whole company's cleaners would mislead.
        row["per_cleaner"] = (row["booked"] / len(row["cleaners"])).quantize(Decimal("0.1")) if row["cleaners"] and not division else None

    weeks = []
    for i in range(FORECAST_WEEKS):
        start = first_week + timedelta(days=7 * i)
        week_days = [d for d in days if start <= d["date"] <= start + timedelta(days=6)]
        totals = week_totals(week_days)
        scenario = [d["if_approved"] or d for d in week_days if d["bookable"] is not None]
        totals["if_approved"] = (
            {
                "bookable": sum((d["bookable"] for d in scenario), Decimal(0)),
                "shortfall": sum((d["shortfall"] for d in scenario), Decimal(0)),
            }
            if any(d["if_approved"] for d in week_days)
            else None
        )
        weeks.append({"start": start, "end": start + timedelta(days=6), "days": week_days, "totals": totals})

    gap = next((d for d in days if d["shortfall"]), None)
    run = best = 0
    for week in weeks:
        run = run + 1 if week["totals"]["shortfall"] else 0
        best = max(best, run)
    return {
        "from": today,
        "to": end,
        "hours_per_cleaner": HOURS_PER_CLEANER,
        "division_view": bool(division),
        "weeks": weeks,
        "next_gap": {"date": gap["date"], "hours": gap["shortfall"]} if gap else None,
        "gap_days": sum(1 for d in days if d["shortfall"]),
        "review_staffing": best >= REVIEW_STAFFING_WEEKS,
        "to_review": sum(len(d["review"]) for d in days),
        # What the manager fixes in Jobber: a job's instructions cover its visits, so jobs, not visits.
        "jobs_to_fix": len({r["job_id"] or f"visit-{r['visit_id']}" for d in days for r in d["review"]}),
        "unconfirmed_days": sum(1 for d in days if d["available"] is None and d["date"].weekday() < 5),
    }
