"""
Revenue by day on the Manager Overview (Peter, Dec 2 2026): a weekly view of revenue per weekday, next to
capacity, so the manager sees which days need more jobs booked.

Revenue of a day  = its visits' value before tax: the price per visit from Jobber's line items, or, for accounts
                    priced from their invoices, the visit's share of the monthly price (as in the revenue target).
Days already over = completed visits only (Peter). What was scheduled but never marked completed is shown apart.
Today and later   = every visit not cancelled: what's expected.
Limit             = $2,500 per weekday unless the owner/admins change it (staff only). A weekday under it is red:
                    book more jobs. Weekends are never red (Peter: skip them) but still count in the week's total.
Weeks             = Sunday–Saturday like the rest of the dashboard: this week, past days included, and the next 3
                    (the same weeks as the capacity forecast).
Division          = with a division picked the amounts are that division's, and nothing is red: the limit is for
                    the whole company.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from insights.capacity import FORECAST_WEEKS
from insights.periods import aware

LIMIT_KEY = "daily_revenue_limit"
DEFAULT_LIMIT = Decimal("2500")
MAX_LIMIT = Decimal("1000000")
CENT = Decimal("0.01")


def revenue_limit() -> Decimal:
    from insights.models import InsightsSetting

    stored = (InsightsSetting.get(LIMIT_KEY, {}) or {}).get("amount")
    try:
        return Decimal(str(stored)).quantize(CENT) if stored is not None else DEFAULT_LIMIT
    except (InvalidOperation, ValueError):
        return DEFAULT_LIMIT


def set_revenue_limit(value, user=None) -> Decimal:
    """Raises ValueError with a message for the person editing it."""
    from insights.models import InsightsSetting

    try:
        amount = Decimal(str(value).replace(",", "").replace("$", "").strip()).quantize(CENT)
    except (InvalidOperation, ValueError):
        raise ValueError("Enter an amount, like 2500.") from None
    if not amount.is_finite() or amount < 0 or amount > MAX_LIMIT:
        raise ValueError("Enter an amount between $0 and $1,000,000.")
    InsightsSetting.put(LIMIT_KEY, {"amount": str(amount), "by": getattr(user, "email", "") or "", "at": timezone.now().isoformat()})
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

    limit = revenue_limit()
    days = []
    for i in range((end - first).days + 1):
        day = first + timedelta(days=i)
        past = day < today
        amount = done[day] if past else scheduled[day]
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
                "under_limit": not metrics.division and not is_weekend(day) and amount < limit,
                "short_by": (limit - amount).quantize(CENT) if not metrics.division and not is_weekend(day) and amount < limit else None,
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
                "goal": None if metrics.division else limit * len(weekdays),
                "days_under": sum(1 for d in weekdays if d["under_limit"]),
                "unpriced": sum(d["unpriced"] for d in week_days),
            }
        )
    return {
        "today": today,
        "limit": limit,
        "division_view": bool(metrics.division),
        "weeks": weeks,
        "days_under": sum(1 for d in days if d["under_limit"] and d["date"] >= today),
    }
