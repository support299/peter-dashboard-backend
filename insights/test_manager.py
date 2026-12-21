"""Manager Overview for Cassidy (Nov 2026) and the capacity groundwork behind it."""

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from analytics.hub_models import AdminInternalSyncRun, HubComplaint, HubEmployee, HubLeaveRequest
from analytics.sync import persist_payload
from insights import periods
from insights.attention import needs_recurring_quote, overdue_before, overdue_complaints, visits_to_rebook
from insights.capacity import capacity_days, is_capacity_task, parse_hours, task_cleaners, week_totals
from insights.manager_views import history_periods, last_completed_week
from insights.metrics import Metrics
from insights.tests import TODAY, MasterDashboardDataMixin
from insights.targets import month_forecast
from operations.models import Client, Job, JobberTask, Quote, Visit


def at(day, hour=10):
    return timezone.make_aware(datetime.combine(day, time(hour)))


class HoursTests(SimpleTestCase):
    def test_hours_written_in_instructions(self):
        cases = {
            "\U0001fae74hr job": (D(4), "ok"),
            "5h job, key under the mat": (D(5), "ok"),
            "4.5h": (D("4.5"), "ok"),
            "3.5 hours": (D("3.5"), "ok"),
            "4,5 heures": (D("4.5"), "ok"),
            "arrive at 9h30, 4 hours": (D(4), "ok"),  # a time of day isn't hours
            "8-10h job": (D(10), "range"),  # the upper number: free time is never overstated
            # Pricing Calculator jobs put the word first.
            "Estimated hours: 6.25–7.22 (2 cleaners)": (D("7.22"), "range"),
            "Estimated labor hours: 3 - 4": (D(4), "range"),
            "Labour hours: 4": (D(4), "ok"),
            "Office hours: 9-5, code 1234": (None, "missing"),  # not work hours
            "Arrival hours: 9-11": (None, "missing"),
            "Estimated hours: 3–4, or 6-8h with the basement": (None, "unclear"),  # two different ranges
            "6.5h, or 7.5h with the basement": (None, "unclear"),
            "Code 1234, dog friendly": (None, "missing"),
            "": (None, "missing"),
            # Peter, Dec 5: a line "Hours: 6" wins, and every other number is ignored.
            "Hours: 6\n\U0001fae7 6h job - **Key Required**\n\U0001fae7 7h job - Including Basement (every 2nd visit)": (D(6), "ok"),
            "**VIP CLIENT** (9am)\n\U0001fae7 5h Basic\n5.5h Detailed x1 a month\nHours: 5.5": (D("5.5"), "ok"),
            "Commercial Job\nBi-weekly 6.5h\nMonthly 7.5h\n  - hours = 7,5": (D("7.5"), "ok"),
            "\U0001fae7 Hours: 4.5\nCode 1234": (D("4.5"), "ok"),
            "hrs: 3": (D(3), "ok"),
            "Heures : 4": (D(4), "ok"),
            "Hours: 6-7\n8h with the basement": (D(7), "range"),
            "Hours: 6\nHours: 6": (D(6), "ok"),
            "Hours: 6\nHours: 7": (None, "unclear"),  # two lines that disagree: still to fix
            "Hours: 0\n4h job": (D(4), "ok"),  # a 0 isn't hours: the rest is read as before
            "Office hours: 9-5\n4h job": (D(4), "ok"),  # not at the start of the line
            "Arrive at 9. Hours: 6\n7h job": (D(7), "ok"),  # mid-line isn't the hours line: read as before
            "**Hours**: 6\n7h job": (D(6), "ok"),  # bold, as the office writes "**VIP CLIENT**"
            "1. Hours: 6\r\n7h job": (D(6), "ok"),
            "Hours: 6\n- 7h with the basement": (D(6), "ok"),  # never reads into the next line
            "Hours:\n6\n7h job": (D(7), "ok"),
            "Hours 2 cleaners\n5h job": (D(5), "ok"),  # the ":" is needed
            # A time of day isn't hours: the line is skipped.
            "Hours: 9am-5pm\n4h job": (D(4), "ok"),
            "Hours: 1-3pm\n4h job": (D(4), "ok"),
            "Hours: 9:00-17:00\n4h job": (D(4), "ok"),
            "Hours: 6h30\n7h job": (D(7), "ok"),
            "Hours: 6 hrs (7 with the basement)": (D(6), "ok"),
        }
        for text, expected in cases.items():
            self.assertEqual(parse_hours(text), expected, text)

    def test_available_cleaners_task(self):
        self.assertTrue(is_capacity_task("Available Cleaners: Vicky ATL, Leanna TL"))
        self.assertFalse(is_capacity_task("Jasmine (Absence)"))
        by_title = JobberTask(title="Available Cleaners: Vicky ATL, Leanna TL, Rose, vicky", source_payload={})
        self.assertEqual(task_cleaners(by_title), (["Vicky", "Leanna", "Rose"], "title"))
        # The office assigns the same few people to every task: the names in the title are the day's crew.
        both = JobberTask(title="Available Cleaners: Vicky, Rose, Jaya", source_payload={"assignedUsers": {"nodes": [{"id": "U2"}, {"id": "U1"}]}})
        self.assertEqual(task_cleaners(both), (["Vicky", "Rose", "Jaya"], "title"))
        labelled = JobberTask(title="Available Cleaners: Vicky ATL, Kim (Contractor), Lou (contractor), kim", source_payload={})
        self.assertEqual(task_cleaners(labelled), (["Vicky", "Kim", "Lou"], "title"))  # labels dropped, counted once
        no_names = JobberTask(title="Available Cleaners",source_payload={"assignedUsers": {"nodes": [{"id": "U2"}, {"id": "U1"}, {"id": "U2"}]}})
        self.assertEqual(task_cleaners(no_names), (["U1", "U2"], "assigned"))  # only when the title has no names


class CapacityTests(MasterDashboardDataMixin, TestCase):
    def test_booked_available_bookable_and_shortfall(self):
        monday, tuesday = date(2026, 11, 16), date(2026, 11, 17)
        for n, (day, text, division) in enumerate(
            [(monday, "4h job", "residential"), (monday, "8-10h job", "commercial"), (monday, "no hours", "residential"), (tuesday, "5h", "residential")]
        ):
            Visit.objects.create(integration=self.integration, external_id=f"cap{n}", client=self.alice, start_at=at(day), instructions=text, division=division)
        Visit.objects.create(integration=self.integration, external_id="cap-x", client=self.alice, start_at=at(monday), instructions="20h", is_cancelled=True)
        JobberTask.objects.create(integration=self.integration, external_id="t-mon", title="Available Cleaners: Vicky ATL", due_at=at(monday, 7), instructions="John on call - specialty only")
        days = capacity_days(self.integration, monday, tuesday)
        mon, tue = days
        self.assertEqual((mon["booked"], mon["available"], mon["bookable"], mon["shortfall"]), (D(14), D("6.5"), D(0), D("7.5")))
        self.assertEqual(mon["booked_by_division"], {"residential": D(4), "commercial": D(10)})
        self.assertEqual(sorted(r["status"] for r in mon["review"]), ["missing"])  # a range is counted, not listed (Peter, Nov 26)
        self.assertEqual(mon["task_notes"], "John on call - specialty only")
        self.assertEqual((tue["availability"], tue["bookable"]), ("unconfirmed", None))
        totals = week_totals(days)
        self.assertEqual((totals["booked"], totals["shortfall"], totals["unconfirmed_days"], totals["to_review"]), (D(19), D("7.5"), 1, 1))
        # With a division picked (Peter, Dec 11 2026): booked is the division's, bookable and shortfall the shared crew's.
        commercial = capacity_days(self.integration, monday, monday, division="commercial")[0]
        self.assertEqual((commercial["booked"], commercial["booked_all"], commercial["bookable"], commercial["shortfall"]), (D(10), D(14), D(0), D("7.5")))
        self.assertEqual(week_totals([commercial])["shortfall"], D("7.5"))


class LeaveAndTaskSyncTests(TestCase):
    def test_leave_role_and_affected_visits(self):
        rows = [{
            "submission_id": "sub-1", "employee_id": "e1", "employee_name": "Rose", "status": "pending", "leave_type": "Vacation",
            "start_date": "2026-11-20", "end_date": "2026-11-21", "employee_role": "employee",
            "affected_visits": [{"jobber_visit_id": "V1", "date": "2026-11-20", "client_name": "A client", "job_title": "Bi-weekly", "headcount": 2}],
        }]
        persist_payload({"meta": {}, "leave": {"all_requests": rows}}, AdminInternalSyncRun.objects.create())
        leave = HubLeaveRequest.objects.get()
        self.assertEqual((leave.submission_id, leave.employee_role, leave.affected_visits[0]["headcount"]), ("sub-1", "employee", 2))

    def test_task_sync_keeps_capacity_tasks(self):
        from integrations.sync import JobberSyncService

        sync = JobberSyncService.__new__(JobberSyncService)
        sync.counts, sync.sync_run, sync.query_fields = {}, None, set()
        stored = []
        nodes = [{"id": "1", "title": "Available Cleaners: Vicky"}, {"id": "2", "title": "Buy supplies"}, {"id": "3", "title": "Cancelled visit"}]
        sync._paginate = lambda *a, **k: iter(nodes)
        sync._upsert_task = lambda node: stored.append(node["title"]) or mock.Mock(title=node["title"])
        sync._sync_tasks(cancellation_only=True)
        self.assertEqual(stored, ["Available Cleaners: Vicky", "Cancelled visit"])


class ManagerPageTests(MasterDashboardDataMixin, TestCase):
    def setUp(self):
        for target in ("django.utils.timezone.localdate", "insights.periods.today"):
            patcher = mock.patch(target, return_value=TODAY)  # Tuesday Oct 13, 2026
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client.force_login(get_user_model().objects.create_user("cassidy", "c@x.ca", "pw"))

    def test_periods(self):
        self.assertEqual(last_completed_week(TODAY), date(2026, 10, 4))  # Sun Oct 4 – Sat Oct 10
        months = history_periods("month", TODAY)
        self.assertEqual((months[0].start, months[-1].start, months[-1].partial), (date(2025, 10, 1), date(2026, 9, 1), False))
        weeks = history_periods("week", TODAY)
        self.assertEqual((len(weeks), weeks[-1].start, weeks[0].start), (12, date(2026, 10, 4), date(2026, 7, 19)))

    def test_planned_visits_and_open_leads(self):
        metrics = Metrics(self.integration)
        october = periods.build("month", TODAY)
        before = metrics.value("visits_planned", october)
        self.assertTrue(october.partial)  # month to date: Oct 1–13
        self.assertGreaterEqual(before, metrics.value("visits_completed", october))
        # A visit booked later this month is planned, even though the month-to-date view stops today.
        Visit.objects.create(integration=self.integration, external_id="planned-later", client=self.alice, start_at=at(TODAY + timedelta(days=10)))
        self.assertEqual(Metrics(self.integration).value("visits_planned", october), before + 1)

    def test_page_and_history(self):
        HubEmployee.objects.create(external_id="e1", name="Rose", role="employee", status="active")
        HubEmployee.objects.create(external_id="c1", name="Lesly", role="contractor", status="active")
        HubEmployee.objects.create(external_id="c2", name="Gone", role="contractor", status="inactive")
        HubLeaveRequest.objects.create(external_id="sub-1", submission_id="sub-1", employee_name="Rose", employee_role="employee", status="pending", start_date=TODAY + timedelta(days=5), end_date=TODAY + timedelta(days=6))
        HubLeaveRequest.objects.create(external_id="sub-2", employee_name="Lesly", employee_role="contractor", status="approved", start_date=TODAY + timedelta(days=3), end_date=TODAY + timedelta(days=3))
        HubLeaveRequest.objects.create(external_id="sub-3", employee_name="Old", employee_role="employee", status="approved", start_date=TODAY - timedelta(days=20), end_date=TODAY - timedelta(days=19))
        page = self.client.get("/api/insights/manager/").json()
        self.assertEqual([c["key"] for c in page["headline"]][:5], ["leads", "bookings_won", "new_recurring_clients", "lost_recurring_clients", "mrr_new_minus_lost"])
        self.assertEqual([c["key"] for c in page["headline"]][-2:], ["new_one_off_jobs", "new_one_off_revenue"])
        self.assertEqual([c["key"] for c in page["sales"]], ["avg_booking_price", "open_leads"])
        self.assertEqual(set(page["attention"]), {"first_visits_to_confirm", "visits_to_rebook", "visits_to_rebook_older", "rebook_days", "overdue_complaints", "needs_recurring_quote"})
        self.assertIn("still_to_book", page["target"])
        staff = page["staffing"]
        self.assertEqual((staff["employees"], staff["contractors"]), (1, 1))
        self.assertEqual([r["employee"] for r in staff["pending_time_off"]], ["Rose"])
        self.assertEqual(staff["pending_time_off"][0]["review_url"], "https://hub.cleanonthego.com/admin/calendar?request=sub-1")
        self.assertEqual([r["employee"] for r in staff["contractor_unavailable"]], ["Lesly"])
        self.assertEqual(staff["approved_time_off"], [])  # old leave and contractors aren't listed here
        self.assertEqual(page["last_completed_week"], "2026-10-04")
        for grain in ("month", "week"):
            history = self.client.get(f"/api/insights/manager/history/?grain={grain}").json()
            self.assertEqual((len(history["labels"]), len(history["titles"])), (12, 12))
            self.assertEqual("mrr" in [s["key"] for s in history["series"]], grain == "month")
            keys = [s["key"] for s in history["series"]]
            self.assertIn("absence_days", keys)  # schedule reliability: absences + late arrivals
            self.assertNotIn("cancelled_visits", keys)
        self.assertEqual(self.client.get("/api/insights/manager/capacity-check/").status_code, 403)  # staff only for now


class PeterAnswersTests(MasterDashboardDataMixin, TestCase):
    """Peter's definitions of Nov 10, 2026."""

    def setUp(self):
        for target in ("django.utils.timezone.localdate", "insights.periods.today"):
            patcher = mock.patch(target, return_value=TODAY)  # Tuesday Oct 13, 2026
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_overdue_after_one_business_day(self):
        self.assertEqual(overdue_before(date(2026, 10, 13)), date(2026, 10, 12))  # Tue: Monday's are not overdue yet
        self.assertEqual(overdue_before(date(2026, 10, 12)), date(2026, 10, 9))  # Mon: Friday's wait until Tuesday
        rows = [("old", date(2026, 10, 9), "open"), ("fresh", date(2026, 10, 12), "open"), ("busy", date(2026, 10, 1), "in_progress"), ("done", date(2026, 10, 1), "resolved"), ("done2", date(2026, 10, 1), "Resolved")]
        for ext, day, status in rows:
            HubComplaint.objects.create(external_id=ext, submitted_date=day, event_date=day, status=status)
        overdue = overdue_complaints(Metrics(self.integration))
        self.assertEqual(sorted(overdue.values_list("external_id", flat=True)), ["busy", "old"])
        from insights.drill import drill

        rows = drill(Metrics(self.integration), "complaints_overdue", periods.build("month", TODAY))["rows"]
        self.assertEqual({row["open"] for row in rows}, {"https://hub.cleanonthego.com/admin/submissions/old", "https://hub.cleanonthego.com/admin/submissions/busy"})

    def test_visits_to_rebook(self):
        make = lambda ext, day, **kw: Visit.objects.create(integration=self.integration, external_id=ext, client=self.alice, start_at=at(day), **kw)  # noqa: E731
        make("sick", TODAY - timedelta(days=1))
        make("cancelled", TODAY - timedelta(days=2), is_cancelled=True)
        make("done", TODAY - timedelta(days=2), is_complete=True)
        make("today", TODAY)
        make("ancient", TODAY - timedelta(days=60))
        listed, older = visits_to_rebook(Metrics(self.integration))
        self.assertEqual((list(listed.values_list("external_id", flat=True)), older), (["sick"], 1))
        # Each row opens the visit's job in Jobber, or the client when there's no job.
        from insights.drill import drill

        Visit.objects.filter(external_id="sick").update(job=self.alice_job)
        Job.objects.filter(pk=self.alice_job.pk).update(jobber_web_uri="https://secure.getjobber.com/work_orders/1")
        rows = drill(Metrics(self.integration), "visits_to_rebook", periods.build("month", TODAY))["rows"]
        self.assertEqual(rows[0]["open"], "https://secure.getjobber.com/work_orders/1")
        # Job without a link: the client's page. A non-https link is never used.
        Job.objects.filter(pk=self.alice_job.pk).update(jobber_web_uri="")
        Client.objects.filter(pk=self.alice.pk).update(jobber_web_uri="javascript:alert(1)")
        rows = drill(Metrics(self.integration), "visits_to_rebook", periods.build("month", TODAY))["rows"]
        self.assertEqual(rows[0]["open"], "")
        Client.objects.filter(pk=self.alice.pk).update(jobber_web_uri="https://secure.getjobber.com/clients/9")
        rows = drill(Metrics(self.integration), "visits_to_rebook", periods.build("month", TODAY))["rows"]
        self.assertEqual(rows[0]["open"], "https://secure.getjobber.com/clients/9")
        # Peter, Dec 10: unscheduled visits (no date in Jobber) are listed too, whatever their age.
        for ext, kw in (("unscheduled", {}), ("unscheduled-done", {"is_complete": True}), ("unscheduled-cancelled", {"is_cancelled": True})):
            Visit.objects.create(integration=self.integration, external_id=ext, client=self.alice, start_at=None, source_created_at=at(TODAY - timedelta(days=400)), **kw)
        listed, older = visits_to_rebook(Metrics(self.integration))
        self.assertEqual((sorted(listed.values_list("external_id", flat=True)), older), (["sick", "unscheduled"], 1))
        rows = drill(Metrics(self.integration), "visits_to_rebook", periods.build("month", TODAY))["rows"]
        self.assertEqual([(r["ignore_key"], r["state"], r["date"]) for r in rows], [("unscheduled", "Unscheduled", None), ("sick", "Not completed", TODAY - timedelta(days=1))])

    def test_needs_recurring_quote(self):
        """Peter, Nov 26: first clean done 24h+ ago, last 30 days, no recurring quote sent since it was booked."""
        now = at(TODAY, 12)
        ago = lambda days: now - timedelta(days=days)  # noqa: E731

        def first_clean(client, ext, days, booked=10, title="First Cleaning - Detailed", **kw):
            fields = dict(is_first_clean=True, is_complete=True, start_at=ago(days), end_at=ago(days) + timedelta(hours=3), division="residential")
            fields.update(kw)
            Visit.objects.create(integration=self.integration, external_id=ext, client=client, title=f"{client.name} - {title}", source_created_at=ago(booked), **fields)

        def quote(client, title, status="awaiting_response", sent=None, **kw):
            Quote.objects.create(integration=self.integration, external_id=f"q-{client.external_id}-{Quote.objects.count()}", client=client, title=title, quote_status=status, sent_at=sent, **kw)

        people = {name: Client.objects.create(integration=self.integration, external_id=f"rq-{name}", name=name.title(), jobber_web_uri=f"https://secure.getjobber.com/clients/{name}") for name in
                  ("carl", "dana", "erin", "fay", "gus", "hal", "ivy", "staff", "kim", "lou", "max", "ned", "oli")}
        Client.objects.filter(pk=people["staff"].pk).update(is_internal=True)
        first_clean(self.bob, "bob-1", 6)  # Bob's recurring job is archived: he needs one again
        first_clean(self.bob, "bob-2", 3)  # two first cleans: one row, the latest
        first_clean(people["carl"], "carl", 5)
        quote(people["carl"], "Recurring Service", sent=ago(2))  # sent late: off the list
        first_clean(people["dana"], "dana", 4)
        quote(people["dana"], "Service Régulier", status="draft")  # a draft isn't sent
        first_clean(people["erin"], "erin", 3)
        quote(people["erin"], "Recurring service", status="archived", transitioned_at=ago(1))  # declined counts as sent
        first_clean(people["fay"], "fay", 3.3)
        quote(people["fay"], "Recurring Service", sent=ago(60))  # from before this booking
        first_clean(people["gus"], "gus", 40)  # older than 30 days
        first_clean(people["hal"], "hal", 3, is_recurring=True)  # already on a recurring job
        first_clean(people["ivy"], "ivy", 3.6)
        quote(people["ivy"], "Deep clean", sent=ago(1))  # not a recurring quote
        first_clean(people["staff"], "staff", 3)  # internal
        first_clean(self.alice, "alice", 3)  # has an active recurring job
        # Peter, Nov 27: only first and deep cleans, by the visit's title or its job's.
        first_clean(people["kim"], "kim", 2.2, title="Deep Cleaning")
        first_clean(people["lou"], "lou", 2.4, title="Move In/Out Cleaning - Detailed")  # counted as a first clean elsewhere, not here
        job = Job.objects.create(integration=self.integration, external_id="j-max", client=people["max"], title="Max - First Clean + Deep Clean", is_one_off=True)
        first_clean(people["max"], "max", 2.6, title="Occasional Custom Cleaning", job=job, is_first_clean=False)
        first_clean(people["ned"], "ned", 2.8, title="Beaconsfield - Premier Ménage")  # Peter, Dec 9: "Premier" counts
        first_clean(people["oli"], "oli", 2.9, title="Move In/Out Cleaning — Premium")  # "Premium" is a package, not "Premier"
        first_clean(people["max"], "max-touch", 1.5, title="Touch-Up", job=job, is_first_clean=False, is_touch_up=True)  # doesn't restart the 24h
        first_clean(self.dental, "dental", 0, start_at=now - timedelta(hours=4), end_at=now - timedelta(hours=2))  # not 24h yet
        first_clean(people["carl"], "carl-open", 2, is_complete=False)  # not done
        first_clean(people["gus"], "gus-1", 5)  # a first clean over two visits: wait 24h after the last one
        first_clean(people["gus"], "gus-2", 0, start_at=now - timedelta(hours=5), end_at=now - timedelta(hours=2))
        metrics = Metrics(self.integration)
        listed = needs_recurring_quote(metrics, now)
        self.assertEqual([v.external_id for v in listed], ["kim", "max", "ned", "bob-2", "fay", "ivy", "dana"])
        self.assertEqual(len(needs_recurring_quote(Metrics(self.integration, division="commercial"), now)), 0)
        # 24h counts from when the visit was completed.
        Visit.objects.filter(external_id="dental").update(completed_at=now - timedelta(hours=25))
        self.assertIn("dental", [v.external_id for v in needs_recurring_quote(metrics, now)])
        Visit.objects.filter(external_id="dental").update(completed_at=now - timedelta(hours=23), start_at=ago(2), end_at=ago(2))
        self.assertNotIn("dental", [v.external_id for v in needs_recurring_quote(metrics, now)])

        from insights.drill import drill

        with mock.patch("django.utils.timezone.now", return_value=now):
            result = drill(metrics, "needs_recurring_quote", periods.build("month", TODAY))
        rows = {r["client"]: r for r in result["rows"]}
        self.assertEqual(list(rows), ["Kim", "Max", "Ned", "Bob", "Fay", "Ivy", "Dana"])
        self.assertEqual(rows["Fay"]["open"], "https://secure.getjobber.com/clients/fay")
        self.assertEqual((rows["Bob"]["waiting"], rows["Dana"]["waiting"]), ("2 days", "3 days"))  # from the end of the visit
        self.assertEqual(rows["Bob"]["date"], ago(3).date())

    def test_bookings_won_are_accepted_quotes_not_recurring(self):
        from insights.models import InsightsSetting

        InsightsSetting.put("jobber_sales_sync", {"quotes": {"ok": True}})
        accepted = at(date(2026, 10, 5))
        for n, (job_recurring, status, amount) in enumerate([(True, "converted", "900"), (False, "converted", "400"), (None, "approved", "200"), (None, "awaiting_response", "999"), (None, "approved", "0")]):
            client = Client.objects.create(integration=self.integration, external_id=f"q-c{n}", name=f"Client {n}")
            Quote.objects.create(
                integration=self.integration, external_id=f"q{n}", client=client, quote_status=status, subtotal=D(amount),
                source_created_at=accepted - timedelta(days=3), transitioned_at=accepted,
            )
            if job_recurring is not None:
                Job.objects.create(integration=self.integration, external_id=f"q-j{n}", client=client, is_recurring=job_recurring, source_created_at=accepted + timedelta(days=2))
        october = periods.build("month", TODAY)
        metrics = Metrics(self.integration)
        self.assertEqual((metrics.value("bookings_won", october), metrics.value("avg_booking_price", october)), (3, D("300.00")))  # the $0 one counts, but not in the average
        # By division (Peter, Dec 11 2026): the client's division in Jobber; none set and no title match: residential.
        Client.objects.filter(external_id="q-c1").update(division="commercial")
        commercial, residential = Metrics(self.integration, division="commercial"), Metrics(self.integration, division="residential")
        self.assertEqual((commercial.value("bookings_won", october), commercial.value("avg_booking_price", october)), (1, D("400.00")))
        self.assertEqual((residential.value("bookings_won", october), residential.value("avg_booking_price", october)), (2, D("200.00")))
        # None in a division: an average of nothing says so, not "Data starts on…".
        rentals = Metrics(self.integration, division="rentals")
        self.assertEqual(rentals.value("bookings_won", october), 0)
        self.assertEqual(rentals.card("avg_booking_price", october, {})["note"], "No bookings in this period.")

    def test_target_forecast_and_still_to_book(self):
        self._invoice("ly", self.bob, None, date(2025, 10, 20), [("Cleaning", "1000")])
        oct_visits = Visit.objects.filter(client=self.alice, start_at__gte=at(date(2026, 10, 1)), start_at__lt=at(date(2026, 11, 1)))
        expected = 150 * oct_visits.count()
        # Not expected to be invoiced: never completed (to rebook), cancelled, already on an invoice.
        Visit.objects.create(integration=self.integration, external_id="missed", client=self.alice, start_at=at(TODAY - timedelta(days=1)), price_per_visit=D(500))
        Visit.objects.create(integration=self.integration, external_id="cxl", client=self.alice, start_at=at(TODAY + timedelta(days=3)), price_per_visit=D(500), is_cancelled=True)
        invoice = self._invoice("oct-x", self.alice, None, date(2026, 10, 2), [("Cleaning", "60")])
        Visit.objects.create(integration=self.integration, external_id="billed", client=self.alice, start_at=at(date(2026, 10, 2)), price_per_visit=D(60), is_complete=True, invoice=invoice)
        Visit.objects.create(integration=self.integration, external_id="no-job", client=self.bob, start_at=at(TODAY + timedelta(days=5)), price_per_visit=D(80))
        forecast = month_forecast(Metrics(self.integration))
        invoiced = D(300 + 149 + 60)  # Oct invoices so far
        self.assertEqual((forecast["target"], forecast["invoiced"]), (D("1200.00"), invoiced))
        self.assertEqual(forecast["expected"], D(expected + 80))
        self.assertEqual(forecast["forecast"], invoiced + expected + 80)
        self.assertEqual((forecast["still_to_book"], forecast["on_track"]), (max(D(1200) - forecast["forecast"], D(0)), forecast["forecast"] >= 1200))
        self.assertIsNone(Metrics(self.integration).value("revenue_target", periods.build("week", TODAY)))  # monthly only


class BookingsTests(MasterDashboardDataMixin, TestCase):
    """Peter, Nov 11 2026: calculator bookings count too; first visits to confirm."""

    def setUp(self):
        for target in ("django.utils.timezone.localdate", "insights.periods.today"):
            patcher = mock.patch(target, return_value=TODAY)
            patcher.start()
            self.addCleanup(patcher.stop)
        from insights.models import InsightsSetting

        InsightsSetting.put("jobber_sales_sync", {"quotes": {"ok": True}})

    def _calc(self, ext, email, day, total="300", status="approved"):
        from analytics.pricing_models import PricingSubmission

        return PricingSubmission.objects.create(
            external_id=ext, status=status, customer_email=email, customer_first_name="Cal", final_total=D(total),
            service_names=["Residential: First Cleaning"], source_created_at=at(day - timedelta(days=1)), source_updated_at=at(day),
        )

    def test_calculator_bookings_count_once_with_their_quote(self):
        from insights.bookings import approved_bookings

        day = date(2026, 10, 5)
        self._calc("calc-new", "new@client.ca", day, "250")  # booked themselves, no Jobber client yet
        self._calc("calc-pending", "maybe@client.ca", day, status="submitted")  # not approved
        both = Client.objects.create(integration=self.integration, external_id="both", name="Both", email="both@client.ca")
        self._calc("calc-both", "both@client.ca", day, "999")
        Quote.objects.create(integration=self.integration, external_id="q-both", client=both, quote_status="converted", subtotal=D(350),
                             source_created_at=at(day - timedelta(days=2)), transitioned_at=at(day + timedelta(days=1)))
        october = periods.build("month", TODAY)
        rows = approved_bookings(self.integration, october.start_dt, october.whole().end_dt)
        self.assertEqual(sorted((b.source, str(b.amount)) for b in rows), [("calculator", "250.00"), ("quote", "350.00")])
        metrics = Metrics(self.integration)
        self.assertEqual((metrics.value("bookings_won", october), metrics.value("avg_booking_price", october)), (2, D("300.00")))

    def test_first_visits_to_confirm(self):
        from insights.bookings import to_confirm

        now = at(TODAY)
        self._calc("calc-waiting", "wait@client.ca", TODAY - timedelta(days=3))  # nothing in Jobber yet
        done = Client.objects.create(integration=self.integration, external_id="done", name="Done", email="done@client.ca")
        self._calc("calc-done", "done@client.ca", TODAY - timedelta(days=3))
        job = Job.objects.create(integration=self.integration, external_id="j-done", client=done, source_created_at=at(TODAY - timedelta(days=2)))
        Visit.objects.create(integration=self.integration, external_id="v-done", client=done, job=job, start_at=at(TODAY + timedelta(days=4)), source_created_at=at(TODAY - timedelta(days=2)))
        quoted = Client.objects.create(integration=self.integration, external_id="quoted", name="Quoted")
        Quote.objects.create(integration=self.integration, external_id="q-wait", client=quoted, quote_status="approved", subtotal=D(500),
                             source_created_at=at(TODAY - timedelta(days=6)), transitioned_at=at(TODAY - timedelta(days=5)))
        self._calc("calc-old", "old@client.ca", TODAY - timedelta(days=90))  # older than 60 days: not listed
        # A visit added to a job the client already had counts as scheduled too.
        regular = Client.objects.create(integration=self.integration, external_id="regular", name="Regular", email="regular@client.ca")
        old_job = Job.objects.create(integration=self.integration, external_id="j-old", client=regular, source_created_at=at(TODAY - timedelta(days=300)))
        self._calc("calc-regular", "regular@client.ca", TODAY - timedelta(days=4))
        Visit.objects.create(integration=self.integration, external_id="v-added", client=regular, job=old_job, start_at=at(TODAY + timedelta(days=2)), source_created_at=at(TODAY - timedelta(days=2)))
        waiting = to_confirm(self.integration, now=now)
        self.assertEqual(sorted(b.source for b in waiting), ["calculator", "quote"])
        self.assertEqual({b.kind for b in waiting}, {"One-off"})
        # By division (Peter, Dec 11 2026): the quote's client is commercial; the calculator booking has no services: residential.
        quoted.division = "commercial"
        quoted.save(update_fields=["division"])
        self.assertEqual([b.source for b in to_confirm(self.integration, now=now, division="commercial")], ["quote"])
        self.assertEqual([b.source for b in to_confirm(self.integration, now=now, division="residential")], ["calculator"])


class ManagerOnlyAccessTests(MasterDashboardDataMixin, TestCase):
    """Peter, Nov 11 2026: Cassidy sees the Manager overview only."""

    def setUp(self):
        from accounts.models import UserAccess

        for target in ("django.utils.timezone.localdate", "insights.periods.today"):
            patcher = mock.patch(target, return_value=TODAY)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cassidy = get_user_model().objects.create_user("cassidy", "c@x.ca", "pw")
        UserAccess.objects.create(user=self.cassidy, pages=["master:manager"])
        self.client.force_login(self.cassidy)

    def test_only_the_manager_page_and_its_lists(self):
        me = self.client.get("/api/accounts/me/").json()["user"]
        self.assertEqual(me["pages"], ["master:manager"])
        self.assertEqual(self.client.get("/api/insights/manager/").status_code, 200)
        self.assertEqual(self.client.get("/api/insights/manager/history/").status_code, 200)
        self.assertEqual(self.client.get("/api/insights/drill/?metric=visits_to_rebook").status_code, 200)
        self.assertEqual(self.client.get("/api/insights/drill/?metric=needs_recurring_quote").status_code, 200)
        self.assertEqual(self.client.get("/api/insights/drill/?metric=leads").status_code, 200)  # New leads card
        self.assertEqual(self.client.get("/api/insights/drill/?metric=expenses_cogs").status_code, 403)  # not on her page
        for path in ("/api/insights/overview/", "/api/insights/revenue/", "/api/operations/dashboard/", "/api/admin-internal/status/", "/api/pricing-calculator/status/", "/api/financials/expenses/"):
            self.assertEqual(self.client.get(path).status_code, 403, path)
        self.assertEqual(self.client.post("/api/jobber/sync/").status_code, 403)
        self.assertEqual(self.client.get("/api/jobber/status/").status_code, 200)

    def test_ignore_a_client_needing_a_recurring_quote(self):
        """Peter, Dec 9: Ignore takes a client off "Needs recurring quote", logged, with Undo."""
        from accounts.models import UserAccess
        from insights.models import RecurringQuoteIgnore

        now = at(TODAY, 12)
        base = "/api/insights/manager/recurring-quote/ignore/"

        def clean(client, ext, days, job, title="First Cleaning"):
            return Visit.objects.create(
                integration=self.integration, external_id=ext, client=client, job=job, title=f"{client.name} - {title}", is_complete=True,
                start_at=now - timedelta(days=days), end_at=now - timedelta(days=days) + timedelta(hours=3), source_created_at=now - timedelta(days=10),
            )

        zoe, yan = (Client.objects.create(integration=self.integration, external_id=f"ig-{n}", name=n.title()) for n in ("zoe", "yan"))
        zoe_job = Job.objects.create(integration=self.integration, external_id="j-zoe", client=zoe, is_one_off=True)
        zoe_first = clean(zoe, "zoe-1", 4, zoe_job)
        yan_first = clean(yan, "yan-1", 3, Job.objects.create(integration=self.integration, external_id="j-yan", client=yan, is_one_off=True))

        def listed():
            return [r["client"] for r in self.client.get("/api/insights/drill/?metric=needs_recurring_quote").json()["rows"]]

        def post(path, body=None):
            return self.client.post(base + path, data=json.dumps(body or {}), content_type="application/json")

        with mock.patch("django.utils.timezone.now", return_value=now):
            result = self.client.get("/api/insights/drill/?metric=needs_recurring_quote").json()
            self.assertEqual((result["editable"], result["related"]["metric"]), ("recurring_quote", "recurring_quote_log"))
            self.assertEqual(listed(), ["Yan", "Zoe"])
            self.assertEqual(post("", {"visit_id": zoe_first.id, "reason": "  Said no on the phone  "}).status_code, 200)
            self.assertEqual(listed(), ["Yan"])
            self.assertEqual(self.client.get("/api/insights/manager/").json()["attention"]["needs_recurring_quote"], 1)
            self.assertEqual(post("", {"visit_id": zoe_first.id, "reason": "Again"}).status_code, 400)  # no longer on the list
            self.assertEqual(post("", {"visit_id": "x", "reason": "x"}).status_code, 400)
            self.assertEqual(self.client.post(base, data="[1]", content_type="application/json").status_code, 400)  # not a server error
            # The same first clean over a second visit (same job) stays ignored; a new first or deep clean brings her back.
            clean(zoe, "zoe-2", 2, zoe_job)
            self.assertEqual(listed(), ["Yan"])
            clean(zoe, "zoe-deep", 1.5, Job.objects.create(integration=self.integration, external_id="j-zoe-2", client=zoe, is_one_off=True), title="Deep Cleaning")
            self.assertEqual(listed(), ["Zoe", "Yan"])
            # Undo puts the client back at once; the log keeps who did what.
            self.assertEqual(post("", {"visit_id": yan_first.id, "reason": "   "}).status_code, 400)  # a reason is required
            self.assertEqual(post("", {"visit_id": yan_first.id}).status_code, 400)
            self.assertEqual(post("", {"visit_id": yan_first.id, "reason": "Not interested"}).status_code, 200)
            self.assertEqual(listed(), ["Zoe"])
            yan_ignore = RecurringQuoteIgnore.objects.get(client=yan)
            self.assertEqual(post(f"{yan_ignore.id}/undo/").status_code, 200)
            self.assertEqual(listed(), ["Zoe", "Yan"])
            self.assertEqual(post(f"{yan_ignore.id}/undo/").status_code, 400)  # already undone
            log = self.client.get("/api/insights/drill/?metric=recurring_quote_log").json()
        self.assertEqual(log["related"]["metric"], "needs_recurring_quote")
        rows = {r["client"]: r for r in log["rows"]}
        self.assertEqual((rows["Zoe"]["reason"], rows["Zoe"]["by"], rows["Zoe"]["status"], rows["Zoe"]["can_undo"]), ("Said no on the phone", "c@x.ca", "Ignored", True))
        self.assertEqual((rows["Zoe"]["title"], rows["Zoe"]["date"]), ("Zoe - First Cleaning", (now - timedelta(days=4)).date().isoformat()))
        self.assertTrue(rows["Yan"]["status"].startswith("Undone by c@x.ca"))
        self.assertFalse(rows["Yan"]["can_undo"])
        # Only people who can open the list can ignore or undo.
        other = get_user_model().objects.create_user("finance", "f@x.ca", "pw")
        UserAccess.objects.create(user=other, pages=["master:revenue"])
        self.client.force_login(other)
        self.assertEqual(post("", {"visit_id": yan_first.id}).status_code, 403)
        self.assertEqual(post(f"{yan_ignore.id}/undo/").status_code, 403)
        self.assertEqual(self.client.get("/api/insights/drill/?metric=recurring_quote_log").status_code, 403)
        self.client.logout()
        self.assertEqual(post("", {"visit_id": yan_first.id}).status_code, 401)

    def test_ignore_on_rebook_confirm_and_complaints(self):
        """Peter, Dec 10: the same Ignore (logged, with Undo) on visits to rebook, first visits to confirm, overdue complaints."""
        from accounts.models import UserAccess
        from insights.models import AttentionIgnore

        now = at(TODAY, 12)
        base = "/api/insights/manager/attention/ignore/"
        Visit.objects.create(integration=self.integration, external_id="v-sick", client=self.alice, title="Alice - Weekly", start_at=at(TODAY - timedelta(days=2)))
        Visit.objects.create(integration=self.integration, external_id="v-nodate", client=self.alice, title="Alice - Window cleaning", start_at=None)
        quoted = Client.objects.create(integration=self.integration, external_id="ig-quoted", name="Quoted")
        quote = Quote.objects.create(integration=self.integration, external_id="q-ig", client=quoted, quote_status="approved", subtotal=D(500),
                                     source_created_at=now - timedelta(days=6), transitioned_at=now - timedelta(days=5))
        HubComplaint.objects.create(external_id="c-late", client_name="Late Client", complaint_type="Missed spot", submitted_date=TODAY - timedelta(days=7),
                                    event_date=TODAY - timedelta(days=8), status="open")

        def keys(metric):
            return [r["ignore_key"] for r in self.client.get(f"/api/insights/drill/?metric={metric}").json()["rows"]]

        def post(path, body=None):
            return self.client.post(base + path, data=json.dumps(body or {}), content_type="application/json")

        with mock.patch("django.utils.timezone.now", return_value=now):
            for metric in ("visits_to_rebook", "first_visits_to_confirm", "complaints_overdue"):
                result = self.client.get(f"/api/insights/drill/?metric={metric}").json()
                self.assertEqual((result["editable"], result["ignore_list"], result["related"]), ("attention", metric, result["related"]))
                self.assertEqual((result["related"]["metric"], result["related"]["category"]), ("attention_ignore_log", metric))
            self.assertEqual(sorted(keys("visits_to_rebook")), ["v-nodate", "v-sick"])
            self.assertEqual(keys("first_visits_to_confirm"), [f"quote-{quote.id}"])
            self.assertEqual(keys("complaints_overdue"), ["c-late"])
            before = self.client.get("/api/insights/manager/").json()["attention"]
            self.assertEqual((before["visits_to_rebook"], before["first_visits_to_confirm"], before["overdue_complaints"]), (2, 1, 1))

            self.assertEqual(post("", {"list": "visits_to_rebook", "key": "v-nodate", "reason": "Client moved"}).status_code, 200)
            self.assertEqual(post("", {"list": "first_visits_to_confirm", "key": f"quote-{quote.id}"}).status_code, 400)  # a reason is required
            self.assertEqual(post("", {"list": "first_visits_to_confirm", "key": f"quote-{quote.id}", "reason": " "}).status_code, 400)
            self.assertEqual(post("", {"list": "first_visits_to_confirm", "key": f"quote-{quote.id}", "reason": "Confirmed by text"}).status_code, 200)
            self.assertEqual(post("", {"list": "complaints_overdue", "key": "c-late", "reason": "Handled by phone"}).status_code, 200)
            self.assertEqual((keys("visits_to_rebook"), keys("first_visits_to_confirm"), keys("complaints_overdue")), (["v-sick"], [], []))
            after = self.client.get("/api/insights/manager/").json()["attention"]
            self.assertEqual((after["visits_to_rebook"], after["first_visits_to_confirm"], after["overdue_complaints"]), (1, 0, 0))
            # Not on the list (any more), or not a list: a message, never a server error.
            self.assertEqual(post("", {"list": "complaints_overdue", "key": "c-late", "reason": "Again"}).status_code, 400)
            self.assertEqual(post("", {"list": "visits_to_rebook", "key": "nope", "reason": "x"}).status_code, 400)
            self.assertEqual(post("", {"list": "visits_to_rebook", "reason": "x"}).status_code, 400)
            self.assertEqual(post("", {"list": "expenses_cogs", "key": "x"}).status_code, 403)  # not her list
            self.assertEqual(self.client.post(base, data="[1]", content_type="application/json").status_code, 403)
            # One log per list; Undo puts the item back.
            log = self.client.get("/api/insights/drill/?metric=attention_ignore_log&category=complaints_overdue").json()
            self.assertEqual([(r["client"], r["title"], r["reason"], r["by"], r["status"]) for r in log["rows"]], [("Late Client", "Missed spot", "Handled by phone", "c@x.ca", "Ignored")])
            self.assertEqual(log["related"], {"metric": "complaints_overdue", "title": "Overdue complaints", "label": "← Back to the list"})
            rebook_log = self.client.get("/api/insights/drill/?metric=attention_ignore_log&category=visits_to_rebook").json()["rows"]
            self.assertEqual([(r["client"], r["title"], r["date"]) for r in rebook_log], [("Alice", "Alice - Window cleaning", None)])
            self.assertEqual(self.client.get("/api/insights/drill/?metric=attention_ignore_log&category=nope").json()["rows"], [])
            row = AttentionIgnore.objects.get(list="complaints_overdue")
            self.assertEqual(post(f"{row.id}/undo/").status_code, 200)
            self.assertEqual(keys("complaints_overdue"), ["c-late"])
            self.assertEqual(post(f"{row.id}/undo/").status_code, 400)  # already undone
            log = self.client.get("/api/insights/drill/?metric=attention_ignore_log&category=complaints_overdue").json()["rows"]
            self.assertTrue(log[0]["status"].startswith("Undone by c@x.ca"))
            self.assertFalse(log[0]["can_undo"])
        # Only people who can open these lists can ignore or undo.
        other = get_user_model().objects.create_user("finance", "f@x.ca", "pw")
        UserAccess.objects.create(user=other, pages=["master:revenue"])
        self.client.force_login(other)
        self.assertEqual(post("", {"list": "visits_to_rebook", "key": "v-sick"}).status_code, 403)
        rebook = AttentionIgnore.objects.get(list="visits_to_rebook")
        self.assertEqual(post(f"{rebook.id}/undo/").status_code, 403)
        self.assertEqual(self.client.get("/api/insights/drill/?metric=attention_ignore_log&category=visits_to_rebook").status_code, 403)
        self.client.logout()
        self.assertEqual(post("", {"list": "visits_to_rebook", "key": "v-sick"}).status_code, 401)

    def test_everyone_else_keeps_full_access(self):
        other = get_user_model().objects.create_user("peter", "p@x.ca", "pw")
        self.client.force_login(other)
        self.assertIsNone(self.client.get("/api/accounts/me/").json()["user"]["pages"])
        self.assertEqual(self.client.get("/api/insights/overview/").status_code, 200)


class ForecastTests(MasterDashboardDataMixin, TestCase):
    """The 4-week capacity view (Peter, Nov 2026)."""

    def task(self, day, names, ext=None):
        JobberTask.objects.create(integration=self.integration, external_id=ext or f"t-{day}", title=f"Available Cleaners: {names}", due_at=at(day, 7))

    def visit(self, day, text, ext):
        Visit.objects.create(integration=self.integration, external_id=ext, client=self.alice, start_at=at(day, 9), instructions=text)

    def test_leave_weeks_gap_and_review_staffing(self):
        from insights.capacity import forecast

        monday, tuesday = date(2026, 11, 16), date(2026, 11, 17)
        self.task(monday, "Vicky ATL, Rose, Jaya")  # 3 × 6.5 = 19.5 h
        self.task(tuesday, "Vicky ATL, Rose, Jaya")
        self.visit(monday, "10h job", "m1")
        self.visit(tuesday, "15h job", "t1")
        HubLeaveRequest.objects.create(external_id="l1", employee_name="Rose Fong", status="approved", start_date=monday, end_date=monday)
        HubLeaveRequest.objects.create(external_id="l2", employee_name="Jaya", status="pending", start_date=tuesday, end_date=tuesday)
        HubLeaveRequest.objects.create(external_id="l3", employee_name="Someone Else", status="approved", start_date=monday, end_date=tuesday)  # not on the task
        result = forecast(self.integration, monday)
        self.assertEqual((len(result["weeks"]), result["weeks"][0]["start"], result["from"]), (4, date(2026, 11, 15), monday))
        days = {d["date"]: d for d in result["weeks"][0]["days"]}
        mon, tue = days[monday], days[tuesday]
        # Approved leave: Rose is off Monday's task -> 2 cleaners = 13 h, 10 booked -> 3 bookable
        self.assertEqual((mon["on_leave"], mon["available"], mon["bookable"], mon["shortfall"], mon["per_cleaner"]), (["Rose"], D(13), D(3), D(0), D("5.0")))
        # Pending leave: shown separately, the forecast itself keeps Jaya
        self.assertEqual((tue["available"], tue["shortfall"], tue["pending_leave"]), (D("19.5"), D(0), ["Jaya"]))
        self.assertEqual(tue["if_approved"], {"available": D(13), "bookable": D(0), "shortfall": D(2)})
        totals = result["weeks"][0]["totals"]
        self.assertEqual((totals["bookable"], totals["shortfall"], totals["if_approved"]), (D("7.5"), D(0), {"bookable": D(3), "shortfall": D(2)}))
        self.assertIsNone(result["next_gap"])  # only a gap if approved
        self.assertFalse(result["review_staffing"])

    def test_review_staffing_after_three_short_weeks(self):
        from insights.capacity import forecast

        for week in range(3):
            day = date(2026, 11, 16) + timedelta(days=7 * week)
            self.task(day, "Vicky")
            self.visit(day, "9h job", f"s{week}")
        result = forecast(self.integration, date(2026, 11, 16))
        self.assertTrue(result["review_staffing"])
        self.assertEqual((result["next_gap"], result["gap_days"]), ({"date": date(2026, 11, 16), "hours": D("2.5")}, 3))

    def test_day_and_review_lists(self):
        from insights.drill import drill

        monday = date(2026, 11, 16)
        self.task(monday, "Vicky, Rose")
        self.visit(monday, "4h job", "d1")
        self.visit(monday, "no hours here", "d2")
        metrics = Metrics(self.integration)
        day = drill(metrics, "capacity_day", periods.build("month", monday), category="2026-11-16")
        self.assertIn("Vicky, Rose", day["note"])
        HubLeaveRequest.objects.create(external_id="dl1", employee_name="Rose", status="approved", start_date=monday, end_date=monday)
        day = drill(metrics, "capacity_day", periods.build("month", monday), category="2026-11-16")
        self.assertIn("Available cleaners: Vicky.", day["note"])
        self.assertIn("Off (approved time off): Rose.", day["note"])
        self.assertEqual(sorted(r["hours"] for r in day["rows"]), ["4 h", "—"])
        self.assertTrue(all(r["time"].endswith(("AM", "PM")) for r in day["rows"]))
        # Hours to fix: one row per job, however many of its visits are affected; clear hours and ranges aren't listed.
        job = Job.objects.create(integration=self.integration, external_id="j-fix", client=self.alice, title="Weekly clean", jobber_web_uri="https://secure.getjobber.com/work_orders/1")
        for n, (day, text) in enumerate([(monday, "bring vacuum"), (monday + timedelta(days=7), "3h kitchen, 2h bathroom")]):
            Visit.objects.create(integration=self.integration, external_id=f"jf{n}", client=self.alice, job=job, start_at=at(day, 13), instructions=text)
        Visit.objects.create(integration=self.integration, external_id="d3", client=self.alice, title="Range visit", start_at=at(monday, 15), instructions="8-10h job")
        fixed = Job.objects.create(integration=self.integration, external_id="j-hours", client=self.alice, title="Fixed with Hours line")
        Visit.objects.create(integration=self.integration, external_id="d4", client=self.alice, job=fixed, start_at=at(monday, 16), instructions="Hours: 5\n3h kitchen, 2h bathroom")
        with mock.patch("django.utils.timezone.localdate", return_value=monday):
            review = drill(metrics, "capacity_review", periods.build("month", monday))
            from insights.capacity import forecast
            jobs_to_fix = forecast(self.integration, monday)["jobs_to_fix"]
        self.assertEqual(review["title"], "Hours to fix in Jobber")
        by_job = {r["job"]: r for r in review["rows"]}
        self.assertIn("", by_job)  # the visit with no job (and no title): "no hours here"
        self.assertNotIn("Range visit", by_job)  # a range is counted, not listed
        self.assertNotIn("Fixed with Hours line", by_job)  # "Hours: 5" wins over the other numbers
        weekly = by_job["Weekly clean"]
        self.assertEqual((weekly["visits"], weekly["check"], weekly["next"]), (2, "Several different numbers", monday))
        self.assertEqual(weekly["open"], "https://secure.getjobber.com/work_orders/1")
        self.assertEqual(jobs_to_fix, len(review["rows"]))  # the attention strip counts the same jobs
        self.assertEqual(drill(metrics, "capacity_day", periods.build("month", monday), category="nope")["rows"], [])


class CapacityTaskRefreshTests(MasterDashboardDataMixin, TestCase):
    """The nightly refresh keeps the coming weeks' Available Cleaners tasks current."""

    def test_edited_deleted_and_failed(self):
        from integrations.client import JobberAPIError
        from integrations.sync import JobberSyncService

        soon = timezone.now() + timedelta(days=3)
        edited = JobberTask.objects.create(integration=self.integration, external_id="t-edit", title="Available Cleaners: Vicky", due_at=soon)
        gone = JobberTask.objects.create(integration=self.integration, external_id="t-gone", title="Available Cleaners: Rose", due_at=soon)
        broken = JobberTask.objects.create(integration=self.integration, external_id="t-err", title="Available Cleaners: Jaya", due_at=soon)
        other = JobberTask.objects.create(integration=self.integration, external_id="t-other", title="Buy supplies", due_at=soon)
        later = JobberTask.objects.create(integration=self.integration, external_id="t-later", title="Available Cleaners: Lou", due_at=soon + timedelta(days=60))

        def execute(query, variables):
            task_id = variables["id"]
            if task_id == "t-edit":
                return {"task": {"id": "t-edit", "title": "Available Cleaners: Vicky, Mia", "startAt": soon.isoformat()}}
            if task_id == "t-gone":
                return {"task": None}
            raise JobberAPIError("temporary")

        sync = JobberSyncService.__new__(JobberSyncService)
        sync.integration, sync.counts, sync.sync_run, sync.query_fields = self.integration, {}, None, set()
        sync._employee_cache, sync._client_cache, sync._job_cache = {}, {}, {}
        sync.client = mock.Mock(execute=mock.Mock(side_effect=execute))
        sync._record = lambda name, count: sync.counts.__setitem__(name, count)
        sync._refresh_capacity_tasks()
        self.assertEqual(JobberTask.objects.get(pk=edited.pk).title, "Available Cleaners: Vicky, Mia")
        self.assertFalse(JobberTask.objects.filter(pk=gone.pk).exists())
        self.assertTrue(JobberTask.objects.filter(pk=broken.pk).exists())  # a Jobber error never deletes
        asked = {call.args[1]["id"] for call in sync.client.execute.call_args_list}
        self.assertEqual(asked, {"t-edit", "t-gone", "t-err"})  # not other tasks, not beyond 5 weeks
        self.assertEqual((sync.counts["capacity_tasks_refreshed"], sync.counts["capacity_tasks_removed"]), (1, 1))
        self.assertTrue(JobberTask.objects.filter(pk__in=[other.pk, later.pk]).count() == 2)


class LeaveMatchingTests(SimpleTestCase):
    def test_names_match_both_ways(self):
        from types import SimpleNamespace

        from insights.capacity import _on_leave

        hub = lambda name: SimpleNamespace(employee_name=name)  # noqa: E731
        self.assertEqual(_on_leave(["Rose", "Jaime Montoya", "Kim"], [hub("Rose Fong")]), ["Rose"])
        self.assertEqual(_on_leave(["Rose", "Jaime Montoya", "Kim"], [hub("Jaime")]), ["Jaime Montoya"])
        self.assertEqual(_on_leave(["Jaime Montoya"], [hub("jaime  montoya")]), ["Jaime Montoya"])
        self.assertEqual(_on_leave(["Jaime Montoya"], [hub("Jaime Lopez")]), [])  # two different full names
        self.assertEqual(_on_leave(["Rose"], [hub("")]), [])


class AbsenceTests(MasterDashboardDataMixin, TestCase):
    """Absences (Peter, Nov 16 2026): the Hub's New Absence form (sick/absent) plus Absent time-off requests."""

    def test_sync_and_counting(self):
        from analytics.hub_models import HubAbsence
        from insights.drill import drill

        rows = [
            {"id": "a1", "date": "2026-10-05", "employee_id": "e1", "employee_name": "Rose Fong", "type": "sick", "type_label": "Sick"},
            {"id": "a2", "date": "2026-10-06", "employee_id": "e1", "employee_name": "Rose Fong", "type": "late", "type_label": "Late"},
            {"id": "a3", "date": "2026-10-07", "employee_id": "e2", "employee_name": "Jaya", "type": "No show", "type_label": "No show"},
            {"id": "a4", "date": "", "employee_id": "e3", "employee_name": "No date"},  # skipped
        ]
        persist_payload({"meta": {}, "absence_log": {"available": True, "records": rows}}, AdminInternalSyncRun.objects.create())
        self.assertEqual(dict(HubAbsence.objects.values_list("external_id", "type")), {"a1": "sick", "a2": "late", "a3": "absent"})
        # Rose also filed an Absent time-off request Mon Oct 5 - Tue Oct 6: Oct 5 is the same person-day as her sick entry.
        HubLeaveRequest.objects.create(external_id="l1", employee_external_id="e1", employee_name="Rose Fong", leave_type="Absent", status="approved", start_date=date(2026, 10, 5), end_date=date(2026, 10, 6))
        HubLeaveRequest.objects.create(external_id="l2", employee_external_id="e9", employee_name="Off", leave_type="Absent", status="rejected", start_date=date(2026, 10, 8), end_date=date(2026, 10, 8))
        # Spanning the month end: Fri Oct 30 - Tue Nov 3 = 2 weekdays in October, 2 in November.
        HubLeaveRequest.objects.create(external_id="l3", employee_external_id="e4", employee_name="Lou", leave_type="Absent", status="approved", start_date=date(2026, 10, 30), end_date=date(2026, 11, 3))
        metrics = Metrics(self.integration)
        october = periods.build("month", date(2026, 10, 1)).whole()
        # Rose: Oct 5 (sick + request, once), Oct 6 (request; her late entry doesn't count); Jaya Oct 7; Lou Oct 30
        self.assertEqual(metrics.value("absence_days", october), 4)
        november = periods.build("month", date(2026, 11, 1)).whole()
        self.assertEqual(Metrics(self.integration).value("absence_days", november), 2)  # Lou: Nov 2, Nov 3
        rows = drill(metrics, "absences", october)["rows"]
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["how"] for r in rows}, {"New Absence form", "Time-off request"})
        self.assertEqual(metrics.data_starts()["absences"], date(2026, 10, 5))


class RevenueByDayTests(TestCase):
    """Peter, Dec 2 2026: revenue per weekday this week and the next 3, red under the limit ($2,500)."""

    def setUp(self):
        from integrations.models import Integration

        for target in ("django.utils.timezone.localdate", "insights.periods.today"):
            patcher = mock.patch(target, return_value=TODAY)  # Tuesday Oct 13, 2026: this week is Sun Oct 11 – Sat Oct 17
            patcher.start()
            self.addCleanup(patcher.stop)
        self.integration = Integration.objects.create(status=Integration.STATUS_ACTIVE, account_name="Rev")
        self.client_a = Client.objects.create(integration=self.integration, external_id="ra", name="Ann")
        self.n = 0

    def visit(self, day, price, **kw):
        self.n += 1
        kw.setdefault("client", self.client_a)
        return Visit.objects.create(integration=self.integration, external_id=f"rv{self.n}", start_at=at(day), price_per_visit=price, division=kw.pop("division", "residential"), **kw)

    def test_days_weeks_and_limit(self):
        from insights.daily_revenue import DEFAULT_LIMIT, daily_revenue
        from insights.models import PRICING_INVOICE, RecurringPlan

        mon, tue, wed, thu = date(2026, 10, 12), TODAY, date(2026, 10, 14), date(2026, 10, 15)
        self.visit(mon, D(2000), is_complete=True)
        self.visit(mon, D(900))  # past and never marked completed: shown apart, not counted
        self.visit(mon, None)  # never completed and no price: doesn't count, so no "no price" warning either
        self.visit(tue, D(1000), is_complete=True)
        self.visit(tue, D(1600))  # today: everything scheduled counts
        self.visit(wed, D(3000))
        self.visit(wed, D(500), is_cancelled=True)
        self.visit(wed, None)  # no price in Jobber
        staff = Client.objects.create(integration=self.integration, external_id="rs", name="Office", is_internal=True)
        self.visit(wed, D(9000), client=staff)
        job = Job.objects.create(integration=self.integration, external_id="rj", client=self.client_a, title="Globe", is_recurring=True)
        RecurringPlan.objects.create(integration=self.integration, job=job, client=self.client_a, name="Globe", pricing_source=PRICING_INVOICE, monthly_value=D(4000), visits_per_month=D(4))
        self.visit(thu, D(4880), job=job)  # priced from invoices: its share of the month, $1,000
        self.visit(date(2026, 10, 11), D(300), is_complete=True)  # Sunday: counted in the week, never red
        self.visit(date(2026, 11, 2), D(2600))  # 4th week's Monday
        self.visit(date(2026, 11, 9), D(5000))  # past the 4 weeks

        result = daily_revenue(Metrics(self.integration))
        self.assertEqual((result["limit"], DEFAULT_LIMIT), (D(2500), D(2500)))
        self.assertEqual([w["start"] for w in result["weeks"]], [date(2026, 10, 11), date(2026, 10, 18), date(2026, 10, 25), date(2026, 11, 1)])
        days = {d["date"]: d for w in result["weeks"] for d in w["days"]}
        self.assertEqual(len(days), 28)
        self.assertEqual((days[mon]["state"], days[mon]["amount"], days[mon]["not_completed"], days[mon]["under_limit"]), ("done", D(2000), D(900), True))
        self.assertEqual(days[mon]["unpriced"], 0)
        self.assertEqual((days[tue]["state"], days[tue]["amount"], days[tue]["completed"], days[tue]["under_limit"]), ("today", D(2600), D(1000), False))
        self.assertEqual((days[wed]["state"], days[wed]["amount"], days[wed]["unpriced"], days[wed]["visits"]), ("expected", D(3000), 1, 2))
        self.assertEqual((days[thu]["amount"], days[thu]["short_by"]), (D(1000), D(1500)))
        sunday = days[date(2026, 10, 11)]
        self.assertEqual((sunday["weekend"], sunday["amount"], sunday["under_limit"]), (True, D(300), False))
        self.assertTrue(days[date(2026, 10, 16)]["under_limit"])  # a weekday with nothing booked
        self.assertFalse(days[date(2026, 10, 17)]["under_limit"])  # Saturday
        week = result["weeks"][0]
        self.assertEqual((week["total"], week["weekend"], week["goal"], week["days_under"], week["unpriced"]), (D(8900), D(300), D(12500), 3, 1))
        self.assertEqual(result["weeks"][3]["total"], D(2600))
        self.assertEqual(result["days_under"], 2 + 5 + 5 + 4)  # from today on: Thu, Fri, then every weekday but Nov 2

        # With a division picked: that division's amounts, nothing red while it has no minimums of its own.
        self.visit(wed, D(700), division="commercial")
        commercial = daily_revenue(Metrics(self.integration, division="commercial"))
        cdays = {d["date"]: d for w in commercial["weeks"] for d in w["days"]}
        self.assertEqual((cdays[wed]["amount"], commercial["days_under"], commercial["weeks"][0]["goal"]), (D(700), 0, None))
        self.assertTrue(commercial["division_view"])

        # The day's list: every visit not cancelled, with its value and status.
        from insights.drill import drill

        rows = drill(Metrics(self.integration), "revenue_day", periods.build("month", TODAY), category=str(mon))["rows"]
        self.assertEqual(sorted(((r["status"], r["amount"]) for r in rows), key=lambda r: (r[0], r[1] or 0)), [("Completed", D(2000)), ("Not completed", None), ("Not completed", D(900))])
        rows = drill(Metrics(self.integration), "revenue_day", periods.build("month", TODAY), category=str(thu))["rows"]
        self.assertEqual([(r["status"], r["amount"]) for r in rows], [("Scheduled", D("1000.00"))])
        self.assertEqual(drill(Metrics(self.integration), "revenue_day", periods.build("month", TODAY), category="nope")["title"], "Day not found")

    def test_owner_and_admins_change_the_limit(self):
        from accounts.models import UserAccess
        from insights.daily_revenue import revenue_limit

        cassidy = get_user_model().objects.create_user("cassidy", "c@x.ca", "pw")
        UserAccess.objects.create(user=cassidy, pages=["master:manager"])
        self.client.force_login(cassidy)
        url = "/api/insights/manager/revenue-limit/"
        self.assertEqual(self.client.put(url, '{"amount": 1}', content_type="application/json").status_code, 403)
        page = self.client.get("/api/insights/manager/").json()
        self.assertFalse(page["can_edit_revenue_limit"])
        self.assertEqual(page["revenue_days"]["limit"], 2500)
        self.assertEqual(self.client.get("/api/insights/drill/?metric=revenue_day&category=2026-10-13").status_code, 200)

        peter = get_user_model().objects.create_user("peter", "p@x.ca", "pw", is_staff=True)
        self.client.force_login(peter)
        self.assertTrue(self.client.get("/api/insights/manager/").json()["can_edit_revenue_limit"])
        for bad in ("abc", "-5", "", None, "99999999"):
            response = self.client.put(url, {"amount": bad}, content_type="application/json")
            self.assertEqual(response.status_code, 400, bad)
        self.assertEqual(revenue_limit(), D(2500))
        response = self.client.put(url, {"amount": "$3,000"}, content_type="application/json")
        self.assertEqual(response.json()["limit"], 3000)
        self.assertEqual(revenue_limit(), D(3000))
        self.assertEqual(self.client.get(url).json()["limit"], 3000)

    def test_minimums_per_division_and_visits(self):
        """Peter, Dec 21 2026: a revenue and a visit minimum for each division, blank = off."""
        from insights.daily_revenue import daily_revenue, minimums, set_minimums

        mon, wed = date(2026, 10, 12), date(2026, 10, 14)
        for _ in range(3):
            self.visit(wed, D(400))  # residential: 3 visits, $1,200
        self.visit(wed, D(2000), division="commercial")
        self.visit(mon, D(500), is_complete=True)
        self.visit(mon, D(500))  # past, not completed: still one of the day's visits

        # Nothing set for a division: never red there.
        res = daily_revenue(Metrics(self.integration, division="residential"))
        self.assertEqual((res["limit"], res["visit_min"], res["scope"], res["days_under"]), (None, None, "residential", 0))

        set_minimums("residential", "", "4")  # visits only
        res = daily_revenue(Metrics(self.integration, division="residential"))
        days = {d["date"]: d for w in res["weeks"] for d in w["days"]}
        self.assertEqual((days[wed]["under_visits"], days[wed]["under_revenue"], days[wed]["visits_short_by"], days[wed]["short_by"]), (True, False, 1, None))
        self.assertEqual((days[mon]["visits"], days[mon]["under_visits"]), (2, True))
        self.assertFalse(days[date(2026, 10, 17)]["under_limit"])  # Saturday: never checked
        self.assertIsNone(res["weeks"][0]["goal"])  # no revenue minimum, no weekly goal

        set_minimums("residential", "1000", "3")
        days = {d["date"]: d for w in daily_revenue(Metrics(self.integration, division="residential"))["weeks"] for d in w["days"]}
        self.assertFalse(days[wed]["under_limit"])  # 3 visits and $1,200: meets both
        set_minimums("residential", "1500", "3")
        days = {d["date"]: d for w in daily_revenue(Metrics(self.integration, division="residential"))["weeks"] for d in w["days"]}
        self.assertEqual((days[wed]["under_limit"], days[wed]["short_by"], days[wed]["visits_short_by"]), (True, D(300), None))

        # Commercial is separate; All divisions keeps $2,500 and can get a visit minimum too.
        set_minimums("commercial", "2500", "")
        com = {d["date"]: d for w in daily_revenue(Metrics(self.integration, division="commercial"))["weeks"] for d in w["days"]}
        self.assertEqual((com[wed]["amount"], com[wed]["short_by"]), (D(2000), D(500)))
        self.assertEqual(minimums("all"), {"revenue": D(2500), "visits": None})
        set_minimums("all", "", "")  # both off: nothing red with All divisions
        everything = daily_revenue(Metrics(self.integration))
        self.assertEqual((everything["limit"], everything["days_under"], everything["weeks"][0]["goal"]), (None, 0, None))
        self.assertEqual(minimums("residential"), {"revenue": D(1500), "visits": 3})

        for scope, revenue, visits in (("nope", "1", ""), ("residential", "abc", ""), ("residential", "", "1.5"), ("residential", "", "-1"), ("residential", "-5", "")):
            with self.assertRaises(ValueError):
                set_minimums(scope, revenue, visits)

    def test_minimums_endpoint(self):
        from insights.daily_revenue import minimums

        url = "/api/insights/manager/revenue-limit/"
        body = {"scope": "residential", "revenue": "", "visits": "12"}
        cassidy = get_user_model().objects.create_user("cassidy2", "c2@x.ca", "pw")
        self.client.force_login(cassidy)
        self.assertEqual(self.client.put(url, body, content_type="application/json").status_code, 403)
        peter = get_user_model().objects.create_user("peter2", "p2@x.ca", "pw", is_staff=True)
        self.client.force_login(peter)
        response = self.client.put(url, body, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["minimums"]["residential"], {"revenue": None, "visits": 12})
        self.assertEqual(response.json()["limit"], 2500)
        self.assertEqual(self.client.put(url, {"scope": "residential", "visits": "lots"}, content_type="application/json").status_code, 400)
        for odd in ("5", "[1]", "not json"):  # never a server error
            self.assertEqual(self.client.put(url, odd, content_type="application/json").status_code, 400, odd)
        self.assertEqual(minimums("residential")["visits"], 12)
        page = self.client.get("/api/insights/manager/?division=residential").json()["revenue_days"]
        self.assertEqual((page["scope"], page["visit_min"], page["limit"]), ("residential", 12, None))
