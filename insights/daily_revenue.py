"""
Revenue by day on the Manager Overview (Peter, Dec 2 2026): a weekly view of revenue per weekday, next to
capacity, so the manager sees which days need more jobs booked.

Revenue of a day  = its visits' value before tax: the price per visit from Jobber's line items, or, for accounts
                    priced from their invoices, the visit's share of the monthly price (as in the revenue target).
Days already over = completed visits only (Peter). What was scheduled but never marked completed is shown apart.
Today and later   = every visit not cancelled: what's expected.
Minimums          = per weekday, set by the owner/admins (staff only): a revenue minimum and a visit minimum, for
                    all divisions and for each division (Peter, Dec 21 2026: e.g. 12 visits a day for Residential).
                    Each can be left blank (off). All divisions starts at $2,500 (the first limit, Dec 2). A weekday
                    under either minimum is red: book more jobs. Weekends are never red (Peter: skip them) but still
                    count in the week's total.
Weeks             = Sunday–Saturday like the rest of the dashboard: this week, past days included, and the next 3
                    (the same weeks as the capacity forecast).
Division          = with a division picked the amounts and visits are that division's, checked against that
                    division's minimums (nothing is red if it has none).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from insights.capacity import FORECAST_WEEKS
from insights.periods import aware

LIMIT_KEY = "daily_revenue_limit"  # the first, company-wide revenue limit (Dec 2): still read as All divisions
MINIMUMS_KEY = "daily_minimums"  # {scope: {"revenue": "2500.00" | None, "visits": 12 | None}}
SCOPE_ALL = "all"
DEFAULT_LIMIT = Decimal("2500")
MAX_LIMIT = Decimal("1000000")
MAX_VISITS = 1000
CENT = Decimal("0.01")


def scopes() -> list[dict]:
    from operations.models import DIVISION_CHOICES

    return [{"key": SCOPE_ALL, "label": "All divisions"}] + [{"key": key, "label": label} for key, label in DIVISION_CHOICES]


def scope_of(division: str | None) -> str:
    return division or SCOPE_ALL


def _decimal(stored):
    try:
        return Decimal(str(stored)).quantize(CENT) if stored not in (None, "") else None
    except (InvalidOperation, ValueError):
        return None


def _visits(stored):
    try:
        return int(stored) if stored not in (None, "") else None
    except (TypeError, ValueError):
        return None


def all_minimums() -> dict:
    """Every scope's minimums: {"all": {"revenue": Decimal | None, "visits": int | None}, "residential": {...}, ...}."""
    from insights.models import InsightsSetting

    stored = InsightsSetting.get(MINIMUMS_KEY, {}) or {}
    result = {}
    for scope in scopes():
        key = scope["key"]
        row = stored.get(key)
        if row is None:  # never set: All divisions keeps the first limit ($2,500), a division has none
            revenue = None
            if key == SCOPE_ALL:
                first = (InsightsSetting.get(LIMIT_KEY, {}) or {}).get("amount")
                revenue = _decimal(first)
                if revenue is None:  # never changed, or unreadable: the default, as before
                    revenue = DEFAULT_LIMIT
            result[key] = {"revenue": revenue, "visits": None}
        else:
            result[key] = {"revenue": _decimal(row.get("revenue")), "visits": _visits(row.get("visits"))}
    return result


def minimums(scope: str = SCOPE_ALL) -> dict:
    return all_minimums().get(scope) or {"revenue": None, "visits": None}


def revenue_limit() -> Decimal | None:
    """All divisions' revenue minimum (None when turned off)."""
    return minimums(SCOPE_ALL)["revenue"]


def _parse_revenue(value, required=False):
    text = "" if value is None else str(value).replace(",", "").replace("$", "").strip()
    if not text:
        if required:
            raise ValueError("Enter an amount, like 2500.")
        return None
    try:
        amount = Decimal(text).quantize(CENT)
    except (InvalidOperation, ValueError):
        raise ValueError("Enter an amount, like 2500, or leave it blank for no minimum.") from None
    if not amount.is_finite() or amount < 0 or amount > MAX_LIMIT:
        raise ValueError("Enter an amount between $0 and $1,000,000.")
    return amount


def _parse_visits(value):
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    try:
        number = int(text)
    except ValueError:
        raise ValueError("Enter a whole number of visits, like 12, or leave it blank for no minimum.") from None
    if number < 0 or number > MAX_VISITS:
        raise ValueError(f"Enter a number of visits between 0 and {MAX_VISITS}.")
    return number


def set_minimums(scope, revenue, visits, user=None) -> dict:
    """Saves one scope's minimums; blank turns one off. Raises ValueError with a message for the person editing it."""
    from insights.models import InsightsSetting

    if scope not in {s["key"] for s in scopes()}:
        raise ValueError("Pick All divisions or a division.")
    amount, number = _parse_revenue(revenue), _parse_visits(visits)
    stored = dict(InsightsSetting.get(MINIMUMS_KEY, {}) or {})
    stored[scope] = {
        "revenue": None if amount is None else str(amount),
        "visits": number,
        "by": getattr(user, "email", "") or "",
        "at": timezone.now().isoformat(),
    }
    InsightsSetting.put(MINIMUMS_KEY, stored)
    return minimums(scope)


def set_revenue_limit(value, user=None) -> Decimal:
    """The first form (Dec 2): All divisions' revenue minimum only, keeping its visit minimum."""
    amount = _parse_revenue(value, required=True)
    set_minimums(SCOPE_ALL, amount, minimums(SCOPE_ALL)["visits"], user)
    return amount


def is_weekend(day: date) -> bool:
    return day.weekday() >= 5


def daily_revenue(metrics, today: date | None = None) -> dict:
    from insights.drill import _visit_value
    from insights.targets import PRICING_INVOICE
    from operations.models import Visit

    today = today or timezone.localdate()
    first = today - timedelta(days=(today.weekday() + 1) % 7)  # this week's Sunday
    end = first + timedelta(days=7 * FORECAST_WEEKS - 1)
    visits = (
        Visit.objects.filter(integration=metrics.integration, is_cancelled=False, start_at__gte=aware(first), start_at__lt=aware(end + timedelta(days=1)))
        .exclude(client__is_internal=True)
        .select_related("job__recurring_plan")
        .only("start_at", "is_complete", "price_per_visit", "job", "job__recurring_plan__pricing_source",
              "job__recurring_plan__monthly_value", "job__recurring_plan__manual_monthly_value", "job__recurring_plan__visits_per_month")
    )
    if metrics.division:
        visits = visits.filter(division=metrics.division)

    done, scheduled, open_ = defaultdict(Decimal), defaultdict(Decimal), defaultdict(Decimal)  # open_: past, never marked completed
    count, unpriced = defaultdict(int), defaultdict(int)
    for visit in visits:
        day = timezone.localtime(visit.start_at).date()
        plan = getattr(visit.job, "recurring_plan", None) if visit.job_id else None
        value = _visit_value(visit) or Decimal(0)
        counts = visit.is_complete or day >= today  # days already over count completed visits only
        if counts and visit.price_per_visit is None and not (plan and plan.pricing_source == PRICING_INVOICE):
            unpriced[day] += 1
        count[day] += 1
        scheduled[day] += value
        if visit.is_complete:
            done[day] += value
        elif day < today:
            open_[day] += value

    scope = scope_of(metrics.division)
    mins = minimums(scope)
    limit, visit_min = mins["revenue"], mins["visits"]
    days = []
    for i in range((end - first).days + 1):
        day = first + timedelta(days=i)
        past = day < today
        amount = done[day] if past else scheduled[day]
        checked = not is_weekend(day)
        under_revenue = checked and limit is not None and amount < limit
        under_visits = checked and visit_min is not None and count[day] < visit_min
        days.append(
            {
                "date": day,
                "state": "done" if past else "today" if day == today else "expected",
                "weekend": is_weekend(day),
                "amount": amount.quantize(CENT),
                "completed": done[day].quantize(CENT),  # today: done so far
                "not_completed": open_[day].quantize(CENT) if past else None,
                "visits": count[day],
                "unpriced": unpriced[day],
                "under_revenue": under_revenue,
                "under_visits": under_visits,
                "under_limit": under_revenue or under_visits,  # red
                "short_by": (limit - amount).quantize(CENT) if under_revenue else None,
                "visits_short_by": visit_min - count[day] if under_visits else None,
            }
        )
    weeks = []
    for w in range(FORECAST_WEEKS):
        week_days = days[7 * w : 7 * w + 7]
        weekdays = [d for d in week_days if not d["weekend"]]
        weeks.append(
            {
                "start": week_days[0]["date"],
                "end": week_days[-1]["date"],
                "days": week_days,
                "total": sum((d["amount"] for d in week_days), Decimal(0)),
                "weekend": sum((d["amount"] for d in week_days if d["weekend"]), Decimal(0)),
                "goal": None if limit is None else limit * len(weekdays),
                "days_under": sum(1 for d in weekdays if d["under_limit"]),
                "unpriced": sum(d["unpriced"] for d in week_days),
            }
        )
    return {
        "today": today,
        "limit": limit,
        "visit_min": visit_min,
        "scope": scope,
        "scope_label": next(x["label"] for x in scopes() if x["key"] == scope) if scope in {x["key"] for x in scopes()} else scope,
        "scopes": scopes(),
        "minimums": all_minimums(),
        "division_view": bool(metrics.division),
        "weeks": weeks,
        "days_under": sum(1 for d in days if d["under_limit"] and d["date"] >= today),
    }
