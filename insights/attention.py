"""
Needs Attention on the Manager Overview (Peter, Nov 10 2026). Always "as of today", whatever period is picked.

Visits to rebook     = past visits (before today) that were never completed and aren't cancelled, e.g. a cleaner
                       called in sick. A visit leaves the list once it's completed, moved to a new date or
                       deleted in Jobber. Only the last REBOOK_DAYS days are listed, so years-old leftovers
                       don't bury yesterday's; older ones are counted separately.
                       Peter, Dec 10 2026: unscheduled visits (no date in Jobber, not completed) are listed
                       too, whatever their age, until they get a date or are completed or deleted.
Overdue complaints   = complaints open for more than 1 business day (Mon–Fri). They stay until marked resolved
                       in the Hub.
Ignore (Peter, Dec 10 2026) = visits to rebook, first visits to confirm and overdue complaints can be taken off
                       their list by hand (AttentionIgnore: who, when, why), until someone undoes it.
Needs recurring quote (Peter, Nov 26 2026) = a one-off first or deep clean (Peter, Nov 27: only visits whose
                       title, or their job's, says "first clean" or "deep clean"; move-in/out cleans don't
                       count) completed more than 24 hours ago, in the
                       last RECURRING_QUOTE_DAYS days, whose client got no "Recurring Service" / "Service
                       Régulier" quote sent since the visit was booked, and has no recurring job (not archived).
                       It leaves the list once the quote is sent, even late; a declined (archived) quote counts as
                       sent. One row per client (their latest such clean, 24 hours after it).
                       Peter, Dec 9 2026: "Premier" (French: "Premier ménage") counts as a first clean, and a
                       client can be ignored (RecurringQuoteIgnore, logged with who, when and why). An ignore
                       covers that clean's job and anything before it: a later first/deep clean brings the
                       client back. Undo puts them back at once.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from django.utils import timezone

from analytics.hub_models import HubComplaint
from insights.periods import aware

REBOOK_DAYS = 30
OVERDUE_BUSINESS_DAYS = 1
RECURRING_QUOTE_DAYS = 30
RECURRING_QUOTE_WAIT = timedelta(hours=24)
RECURRING_QUOTE_TITLE = re.compile(r"recurr|r[ée]guli[eè]r|regular", re.I)
# "First Cleaning", "Deep-clean", and French "Premier ménage" / "Première nettoyage" (Peter, Dec 9: any "Premier").
# "premi[eè]r" never matches "Premium", the package level ("First Cleaning — Premium", "Move In/Out Cleaning — Premium").
QUOTE_AFTER_TITLE = r"first[ -]?clean|deep[ -]?clean|premi[eè]r"


def previous_business_day(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def overdue_before(today: date) -> date:
    """Complaints submitted before this day have been open more than 1 business day."""
    day = today
    for _ in range(OVERDUE_BUSINESS_DAYS):
        day = previous_business_day(day)
    return day


def ignored_keys(metrics, which: str) -> set:
    """Items taken off a Needs-attention list by hand and not undone."""
    from insights.models import AttentionIgnore

    return set(AttentionIgnore.objects.filter(integration=metrics.integration, list=which, undone_at__isnull=True).values_list("item_key", flat=True))


def visits_to_rebook(metrics, today: date | None = None):
    """(listed visits, older count). Listed: past visits of the last REBOOK_DAYS days and unscheduled ones."""
    from django.db.models import Q

    from insights.models import AttentionIgnore
    from operations.models import Visit

    today = today or timezone.localdate()
    qs = (
        Visit.objects.filter(integration=metrics.integration, is_complete=False, is_cancelled=False)
        .filter(Q(start_at__lt=aware(today)) | Q(start_at__isnull=True))
        .exclude(client__is_internal=True)
        .exclude(external_id__in=ignored_keys(metrics, AttentionIgnore.LIST_REBOOK))
    )
    if metrics.division:
        qs = qs.filter(division=metrics.division)
    since = aware(today - timedelta(days=REBOOK_DAYS))
    return qs.filter(Q(start_at__gte=since) | Q(start_at__isnull=True)), qs.filter(start_at__lt=since).count()


def first_visits_to_confirm(metrics) -> list:
    from insights.bookings import to_confirm
    from insights.models import AttentionIgnore

    ignored = ignored_keys(metrics, AttentionIgnore.LIST_CONFIRM)
    return [b for b in to_confirm(metrics.integration, division=metrics.division) if booking_key(b) not in ignored]


def booking_key(booking) -> str:
    return f"{booking.source}-{booking.id}"


def overdue_complaints(metrics, today: date | None = None):
    from insights.models import AttentionIgnore

    today = today or timezone.localdate()
    qs = HubComplaint.objects.exclude(status__iexact=HubComplaint.STATUS_RESOLVED).filter(submitted_date__lt=overdue_before(today))
    return metrics._hub_clients(qs).exclude(external_id__in=ignored_keys(metrics, AttentionIgnore.LIST_COMPLAINTS))


def _done_at(visit):
    return visit.completed_at or visit.end_at or visit.start_at


def needs_recurring_quote(metrics, now: datetime | None = None) -> list:
    """Completed one-off first/deep cleans still waiting for a recurring quote, latest first (one per client)."""
    from django.db.models import Q

    from insights.models import RecurringQuoteIgnore
    from operations.models import Job, Quote, Visit

    now = now or timezone.now()
    since = aware(timezone.localdate(now) - timedelta(days=RECURRING_QUOTE_DAYS))
    qs = (
        Visit.objects.filter(
            integration=metrics.integration, is_complete=True, is_cancelled=False, is_recurring=False,
            client__isnull=False, start_at__gte=since, start_at__lt=now,
        )
        .filter(Q(title__iregex=QUOTE_AFTER_TITLE) | Q(job__title__iregex=QUOTE_AFTER_TITLE))
        .exclude(client__is_internal=True)
        .exclude(is_touch_up=True)  # a redo added to a first-clean job isn't a clean of its own
        .select_related("client", "team_leader", "job")
        .order_by("-start_at")
    )
    if metrics.division:
        qs = qs.filter(division=metrics.division)
    latest, seen = {}, set()
    for visit in qs:
        if visit.client_id in seen:
            continue
        seen.add(visit.client_id)
        # The 24 hours count from the client's last first/deep clean (some take several visits).
        if now - _done_at(visit) > RECURRING_QUOTE_WAIT:
            latest[visit.client_id] = visit
    if not latest:
        return []
    recurring = set(
        Job.objects.filter(integration=metrics.integration, client_id__in=latest, is_recurring=True)
        .exclude(job_status="archived")
        .values_list("client_id", flat=True)
    )
    sent = {}  # client -> when each recurring quote went out
    for client_id, title, status, sent_at, changed, created in Quote.objects.filter(integration=metrics.integration, client_id__in=latest).values_list(
        "client_id", "title", "quote_status", "sent_at", "transitioned_at", "source_created_at"
    ):
        # A draft hasn't gone to the client yet; any other status means it was sent (or declined/archived).
        when = sent_at or (None if status in ("", "draft") else changed or created)
        if when and RECURRING_QUOTE_TITLE.search(title or ""):
            sent.setdefault(client_id, []).append(when)
    ignored = {}  # client -> [(job, covers until)] from ignores not undone
    for client_id, job_id, until in RecurringQuoteIgnore.objects.filter(
        integration=metrics.integration, client_id__in=latest, undone_at__isnull=True
    ).values_list("client_id", "job_id", "covers_until"):
        ignored.setdefault(client_id, []).append((job_id, until))
    rows = []
    for client_id, visit in latest.items():
        if client_id in recurring:
            continue
        if any((job_id and job_id == visit.job_id) or visit.start_at <= until for job_id, until in ignored.get(client_id, [])):
            continue
        booked = visit.source_created_at or _done_at(visit) - timedelta(days=RECURRING_QUOTE_DAYS)
        if any(when >= booked for when in sent.get(client_id, [])):
            continue
        rows.append(visit)
    return rows


IGNORE_REASON_MAX = 500


def _who(user) -> str:
    return ((user.get_full_name() or user.email or user.username) if user else "")[:255]


def _required_reason(reason) -> str:
    """Peter's rule: every Ignore needs a reason, so the log always says why."""
    text = str(reason or "").strip()[:IGNORE_REASON_MAX]
    if not text:
        raise ValueError("Please write a reason before ignoring.")
    return text


def ignore_recurring_quote(metrics, visit_id, reason, user):
    """Take a client off "Needs recurring quote" (logged). Raises ValueError with a message for the person."""
    from insights.models import RecurringQuoteIgnore

    reason = _required_reason(reason)
    try:
        visit_id = int(visit_id)
    except (TypeError, ValueError):
        raise ValueError("Pick a client from the list.") from None
    visit = next((v for v in needs_recurring_quote(metrics) if v.id == visit_id), None)
    if visit is None:
        raise ValueError("This client is no longer on the list. Close it and open it again to see the latest.")
    from insights.drill import _client_name  # the name exactly as the list shows it

    return RecurringQuoteIgnore.objects.create(
        integration=metrics.integration,
        client=visit.client,
        job_id=visit.job_id,
        visit_external_id=visit.external_id or "",
        covers_until=visit.start_at,
        client_name=_client_name(visit.client)[:255],
        visit_title=(visit.title or (visit.job.title if visit.job_id else "") or "")[:500],
        reason=reason,
        ignored_by=user,
        ignored_by_name=_who(user),
    )


def undo_recurring_quote_ignore(metrics, pk, user):
    """Put an ignored client back on the list (the log keeps who undid it). Raises ValueError."""
    from insights.models import RecurringQuoteIgnore

    row = RecurringQuoteIgnore.objects.filter(integration=metrics.integration, pk=pk).first()
    if row is None:
        raise ValueError("That entry no longer exists.")
    if row.undone_at:
        raise ValueError("Already undone.")
    row.undone_at, row.undone_by, row.undone_by_name = timezone.now(), user, _who(user)
    row.save(update_fields=["undone_at", "undone_by", "undone_by_name"])
    return row


def _listed_item(metrics, which: str, key: str):
    """(client, title, date) of an item on the list right now, or None."""
    from insights.drill import _client_name
    from insights.models import AttentionIgnore

    if which == AttentionIgnore.LIST_REBOOK:
        visit = visits_to_rebook(metrics)[0].filter(external_id=key).select_related("client", "job").first()
        if visit:
            return _client_name(visit.client), visit.title or (visit.job.title if visit.job_id else ""), timezone.localtime(visit.start_at).date() if visit.start_at else None
    elif which == AttentionIgnore.LIST_CONFIRM:
        booking = next((b for b in first_visits_to_confirm(metrics) if booking_key(b) == key), None)
        if booking:
            return booking.name, booking.title, timezone.localtime(booking.approved).date() if booking.approved else None
    elif which == AttentionIgnore.LIST_COMPLAINTS:
        complaint = overdue_complaints(metrics).filter(external_id=key).first()
        if complaint:
            return complaint.client_name, complaint.complaint_type, complaint.event_date or complaint.submitted_date
    return None


def ignore_item(metrics, which, key, reason, user):
    """Take an item off its Needs-attention list (logged). Raises ValueError with a message for the person."""
    from insights.models import AttentionIgnore

    if which not in dict(AttentionIgnore.LIST_CHOICES):
        raise ValueError("Unknown list.")
    reason = _required_reason(reason)
    key = str(key or "").strip()
    found = _listed_item(metrics, which, key) if key else None
    if found is None:
        raise ValueError("This is no longer on the list. Close it and open it again to see the latest.")
    client, title, day = found
    return AttentionIgnore.objects.create(
        integration=metrics.integration,
        list=which,
        item_key=key[:200],
        client_name=(client or "")[:255],
        title=(title or "")[:500],
        item_date=day,
        reason=reason,
        ignored_by=user,
        ignored_by_name=_who(user),
    )


def undo_item(metrics, pk, user, allowed_lists):
    """Put an ignored item back on its list (the log keeps who undid it). Raises ValueError / PermissionError."""
    from insights.models import AttentionIgnore

    row = AttentionIgnore.objects.filter(integration=metrics.integration, pk=pk).first()
    if row is None:
        raise ValueError("That entry no longer exists.")
    if row.list not in allowed_lists:
        raise PermissionError
    if row.undone_at:
        raise ValueError("Already undone.")
    row.undone_at, row.undone_by, row.undone_by_name = timezone.now(), user, _who(user)
    row.save(update_fields=["undone_at", "undone_by", "undone_by_name"])
    return row
