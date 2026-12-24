import json
from datetime import date, datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.models import UserAccess
from taskboard import services
from taskboard.models import BoardSettings, Department, Task, TaskEvent, TaskRole, TaskSeries

User = get_user_model()


def at(day, hour=12, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


class Base(TestCase):
    def setUp(self):
        self.peter = User.objects.create_user("peter", "peter@x.ca", "pw", is_superuser=True, is_staff=True, first_name="Peter")
        self.cassidy = User.objects.create_user("cassidy", "cassidy@x.ca", "pw", first_name="Cassidy")
        UserAccess.objects.create(user=self.cassidy, pages=["master:manager"])
        self.rep = User.objects.create_user("rep", "rep@x.ca", "pw", first_name="Sam")
        self.office = Department.objects.get(name="Office")
        self.sales = Department.objects.get(name="Sales")
        self.today = timezone.localdate()

    def task(self, title, **kw):
        kw.setdefault("department", self.office)
        kw.setdefault("assignee", self.rep)
        return Task.objects.create(title=title, **kw)

    def form(self, **kw):
        data = {"title": "Call client", "department": self.office.pk, "assignee": self.rep.pk, "priority": "normal"}
        data.update(kw)
        return data


class DepartmentsTest(Base):
    def test_peters_departments_are_there(self):
        self.assertEqual(
            list(Department.objects.values_list("name", flat=True)),
            ["Office", "Sales", "Operations", "Admin", "Quality Control", "Inventory", "Marketing", "Accounting", "Advertising", "Automations", "Misc Tasks"],
        )


class OrderTest(Base):
    def test_order_follows_the_design(self):
        now = at(self.today, 10, 0)
        soon = 120
        tomorrow = self.today + timedelta(days=1)
        rows = {
            "done": self.task("done", status="completed", completed_at=at(self.today, 9)),
            "low": self.task("low", priority="low", due_date=tomorrow),
            "normal_undated": self.task("normal undated"),
            "normal": self.task("normal", due_date=tomorrow, due_time=time(9)),
            "today": self.task("today", due_date=self.today, due_time=time(16)),
            "high": self.task("high", priority="high", due_date=tomorrow),
            "soon": self.task("soon", due_date=self.today, due_time=time(11, 30)),
            "overdue": self.task("overdue", due_date=self.today, due_time=time(9)),
            "overdue_older": self.task("overdue older", due_date=self.today - timedelta(days=2)),
            "urgent": self.task("urgent", priority="urgent", due_date=tomorrow),
        }
        ordered = [t.title for t in sorted(rows.values(), key=lambda t: services.sort_key(t, now, soon))]
        self.assertEqual(ordered, ["urgent", "overdue older", "overdue", "soon", "high", "today", "normal", "normal undated", "low", "done"])
        self.assertEqual(services.FLAGS[services.rank(rows["soon"], now, soon)], "due_soon")
        BoardSettings.objects.update_or_create(pk=1, defaults={"due_soon_minutes": 60})  # configurable
        self.assertEqual(services.rank(rows["soon"], now, 60), services.RANK_TODAY)


class CountersTest(Base):
    def test_counts_targets_and_no_double_credit(self):
        now = timezone.now()
        Department.objects.filter(pk=self.office.pk).update(daily_target=5, weekly_target=20)
        Department.objects.filter(pk=self.sales.pk).update(daily_target=3)
        self.task("done today", status="completed", completed_at=now)
        self.task("done yesterday", status="completed", completed_at=now - timedelta(days=1))
        self.task("pending", status="pending_approval", due_date=self.today)
        self.task("cancelled", status="cancelled", due_date=self.today)
        self.task("urgent", priority="urgent", due_date=self.today - timedelta(days=1))
        self.task("later", due_date=self.today + timedelta(days=30))
        self.task("undated")

        result = services.board(self.peter, now=now)
        c = result["counters"]
        self.assertEqual((c["completed"], c["target"], c["percent"], c["remaining"]), (1, 8, 12, 7))
        self.assertEqual((c["outstanding"], c["urgent"], c["overdue"]), (3, 1, 1))  # pending, urgent, undated
        titles = [t["title"] for t in result["tasks"]]
        self.assertEqual(titles[0], "urgent")
        self.assertEqual(titles[-1], "done today")
        self.assertNotIn("later", titles)
        self.assertNotIn("cancelled", titles)
        # Per department.
        office = services.board(self.peter, department=self.office.pk, now=now)["counters"]
        self.assertEqual((office["target"], office["completed"]), (5, 1))
        # Filtering by a person: targets are per department, so none.
        self.assertIsNone(services.board(self.peter, assignee=self.rep.pk, now=now)["counters"]["target"])
        # No target anywhere: N/A.
        Department.objects.update(daily_target=None)
        self.assertEqual(services.board(self.peter, now=now)["counters"]["percent"], None)

        # Reopening and completing again counts once.
        task = self.task("again")
        services.act(self.rep, task.pk, "complete")
        services.act(self.rep, task.pk, "reopen")
        services.act(self.rep, task.pk, "complete")
        self.assertEqual(services.board(self.peter)["counters"]["completed"], 2)


class FiltersTest(Base):
    def test_status_and_week_filters(self):
        now = timezone.now()
        first, last = services.bounds("week", self.today)
        Department.objects.filter(pk=self.office.pk).update(weekly_target=10)
        self.task("blocked", status="blocked", due_date=self.today)
        self.task("this week", due_date=last)
        self.task("cancelled", status="cancelled")
        self.task("done", status="completed", completed_at=now)
        self.task("sales one", department=self.sales, due_date=self.today)

        def titles(**kw):
            return sorted(t["title"] for t in services.board(self.peter, now=now, **kw)["tasks"])

        self.assertEqual(titles(status="blocked"), ["blocked"])
        self.assertEqual(titles(status="completed"), ["done"])
        self.assertEqual(titles(status="cancelled"), ["cancelled"])
        self.assertIn("cancelled", titles(status="all"))
        self.assertEqual(titles(department=self.sales.pk), ["sales one"])
        week = services.board(self.peter, scope="week", now=now)
        self.assertIn("this week", [t["title"] for t in week["tasks"]])
        self.assertEqual((week["counters"]["period"], week["counters"]["target"], week["counters"]["completed"]), ("week", 10, 1))
        if last != self.today:  # later this week: not on today's list
            self.assertNotIn("this week", titles())
        self.assertEqual(services.board(self.peter, scope="nonsense", now=now)["scope"], "today")


class RecurringTest(Base):
    def setUp(self):
        super().setUp()
        # Daily = Monday to Friday, so the tests start on a Monday (today or the next one), whatever day they run.
        self.monday = self.today + timedelta(days=(7 - self.today.weekday()) % 7)

    def test_one_task_per_day_never_twice(self):
        made = services.create_task(self.peter, self.form(repeat="daily", due_date=str(self.monday), due_time="09:00"))
        self.assertEqual(made["task"].due_date, self.monday)
        self.assertEqual(services.ensure_recurring(self.monday), 0)  # Monday's already made
        self.assertEqual(services.ensure_recurring(self.monday + timedelta(days=1)), 1)
        self.assertEqual(services.ensure_recurring(self.monday + timedelta(days=1)), 0)
        ids = list(Task.objects.filter(series=made["series"]).values_list("pk", flat=True))
        self.assertEqual(len(set(ids)), 2)

    def test_weekly_and_monthly_days(self):
        start = date(2026, 1, 31)  # a Saturday, the 31st
        weekly = TaskSeries(frequency="weekly", start_date=start)
        monthly = TaskSeries(frequency="monthly", start_date=start)
        self.assertTrue(services.falls_on(weekly, date(2026, 2, 7)))
        self.assertFalse(services.falls_on(weekly, date(2026, 2, 8)))
        self.assertFalse(services.falls_on(weekly, date(2026, 1, 24)))  # before the start
        self.assertTrue(services.falls_on(monthly, date(2026, 2, 28)))  # last day of a short month
        self.assertTrue(services.falls_on(monthly, date(2026, 3, 31)))
        self.assertFalse(services.falls_on(monthly, date(2026, 3, 28)))

    def test_future_start_and_stop(self):
        start = self.today + timedelta(days=3)
        made = services.create_task(self.peter, self.form(repeat="weekly", due_date=str(start)))
        self.assertEqual(made["task"].due_date, start)  # first one is on the list already
        services.act(self.peter, made["task"].pk, "stop_repeating")
        self.assertFalse(TaskSeries.objects.get(pk=made["series"].pk).is_active)
        self.assertEqual(services.ensure_recurring(start + timedelta(days=7)), 0)

    def test_days_nobody_opened_are_made_later(self):
        made = services.create_task(self.peter, self.form(repeat="daily", due_date=str(self.monday)))
        later = self.monday + timedelta(days=3)
        self.assertEqual(services.ensure_recurring(later), 3)  # the 3 days in between, not only `later`
        days = sorted(Task.objects.filter(series=made["series"]).values_list("due_date", flat=True))
        self.assertEqual(days, [self.monday + timedelta(days=i) for i in range(4)])
        self.assertEqual(services.ensure_recurring(later), 0)

    def test_daily_is_weekdays_only(self):
        daily = TaskSeries(frequency="daily", start_date=date(2026, 12, 21))  # a Monday
        self.assertEqual([services.falls_on(daily, date(2026, 12, 21) + timedelta(days=i)) for i in range(7)], [True] * 5 + [False] * 2)
        made = services.create_task(self.peter, self.form(repeat="daily", due_date=str(self.monday + timedelta(days=5))))  # a Saturday
        self.assertEqual(made["task"].due_date, self.monday + timedelta(days=7))  # starts on the Monday after
        self.assertEqual(services.ensure_recurring(self.monday + timedelta(days=13)), 4)  # Tue-Fri, no weekend copies
        self.assertTrue(all(d.weekday() < 5 for d in Task.objects.filter(series=made["series"]).values_list("due_date", flat=True)))

    def test_moving_a_copy_to_another_day(self):
        made = services.create_task(self.peter, self.form(repeat="daily", due_date=str(self.monday)))
        tomorrow = self.monday + timedelta(days=1)
        services.ensure_recurring(tomorrow)  # Tuesday's copy exists
        services.update_task(self.peter, made["task"].pk, {"due_date": str(tomorrow)})  # postpone Monday's: no clash
        self.assertEqual(services.ensure_recurring(self.monday), 0)  # Monday's isn't made again
        self.assertEqual(Task.objects.filter(series=made["series"], due_date=tomorrow).count(), 2)
        services.update_task(self.peter, made["task"].pk, {"due_date": str(self.monday + timedelta(days=5))})
        self.assertEqual(services.ensure_recurring(self.monday + timedelta(days=3)), 2)  # days in between still made

    def test_catch_up_never_before_creation(self):
        made = services.create_task(self.peter, self.form(repeat="daily", due_date=str(self.today - timedelta(days=10))))
        first_weekday = self.today if self.today.weekday() < 5 else self.monday
        self.assertEqual(made["task"].due_date, first_weekday)  # a past start date doesn't make 10 overdue copies
        self.assertEqual(services.ensure_recurring(self.today), 0)
        old = TaskSeries.objects.create(title="Old", department=self.office, frequency="weekly", start_date=self.today - timedelta(days=200))
        TaskSeries.objects.filter(pk=old.pk).update(created_at=at(self.today - timedelta(days=200)))
        services.ensure_recurring(self.today)
        self.assertLessEqual(Task.objects.filter(series=old).count(), 5)  # a month back at most

    def test_board_permission_queries_dont_grow_with_tasks(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def queries():
            with CaptureQueriesContext(connection) as ctx:
                services.board(self.rep)
            return len(ctx.captured_queries)

        self.task("t0", due_date=self.today)
        queries()  # the first call also makes the settings row
        one = queries()
        for i in range(1, 30):
            self.task(f"t{i}", due_date=self.today)
        self.assertEqual(queries(), one)

    def test_unfinished_carry_forward(self):
        old = self.task("yesterday's", due_date=self.today - timedelta(days=1))
        titles = [t["title"] for t in services.board(self.peter)["tasks"]]
        self.assertIn(old.title, titles)


class StatusTest(Base):
    def test_approval_flow(self):
        TaskRole.objects.create(user=self.cassidy, can_approve=True)
        task = self.task("needs ok", needs_approval=True)
        services.act(self.rep, task.pk, "complete")
        task.refresh_from_db()
        self.assertEqual((task.status, task.completed_at), ("pending_approval", None))
        self.assertEqual(services.board(self.peter)["counters"]["completed"], 0)  # pending doesn't count
        with self.assertRaises(PermissionError):
            services.act(self.rep, task.pk, "approve")
        with self.assertRaises(PermissionError):
            services.act(self.peter, task.pk, "approve")  # an approver was chosen, and it's not Peter
        services.act(self.cassidy, task.pk, "reject", {"note": "missing info"})
        task.refresh_from_db()
        self.assertEqual(task.status, "in_progress")
        services.act(self.rep, task.pk, "complete")
        services.act(self.cassidy, task.pk, "approve")
        task.refresh_from_db()
        self.assertEqual((task.status, task.approved_by, task.completed_by), ("completed", self.cassidy, self.rep))
        self.assertEqual(services.board(self.peter)["counters"]["completed"], 1)

    def test_admins_approve_until_someone_is_chosen(self):
        task = self.task("needs ok", needs_approval=True)
        self.assertTrue(services.can_approve(self.peter))
        services.act(self.peter, task.pk, "complete")  # an approver completing it: done right away
        task.refresh_from_db()
        self.assertEqual(task.status, "completed")

    def test_block_needs_reason_and_follow_up(self):
        task = self.task("stuck")
        for data in ({}, {"reason": "waiting on client"}, {"follow_up_date": str(self.today)}):
            with self.assertRaises(ValueError):
                services.act(self.rep, task.pk, "block", data)
        services.act(self.rep, task.pk, "block", {"reason": "waiting on client", "follow_up_date": str(self.today)})
        task.refresh_from_db()
        self.assertEqual((task.status, task.blocked_reason), ("blocked", "waiting on client"))
        services.act(self.rep, task.pk, "start")
        task.refresh_from_db()
        self.assertEqual((task.status, task.blocked_reason), ("in_progress", ""))

    def test_who_can_do_what(self):
        task = self.task("rep's task")
        with self.assertRaises(PermissionError):
            services.create_task(self.rep, self.form())
        with self.assertRaises(PermissionError):
            services.create_task(self.cassidy, self.form())
        TaskRole.objects.create(user=self.cassidy, can_manage=True)
        self.assertTrue(services.create_task(self.cassidy, self.form())["task"])
        with self.assertRaises(PermissionError):
            services.act(self.peter.__class__.objects.create_user("other", "o@x.ca", "pw"), task.pk, "complete")
        with self.assertRaises(PermissionError):
            services.act(self.rep, task.pk, "cancel")
        with self.assertRaises(PermissionError):
            services.update_task(self.rep, task.pk, {"title": "x"})
        services.act(self.cassidy, task.pk, "cancel")
        task.refresh_from_db()
        self.assertEqual(task.status, "cancelled")
        with self.assertRaises(PermissionError):
            services.act(self.rep, task.pk, "reopen")  # a cancelled task: managers only

    def test_history_is_logged(self):
        made = services.create_task(self.peter, self.form(due_date=str(self.today)))["task"]
        services.update_task(self.peter, made.pk, {"due_time": "15:00", "assignee": self.cassidy.pk, "title": "Call back"})
        services.act(self.cassidy, made.pk, "complete")
        kinds = list(TaskEvent.objects.filter(task=made).order_by("id").values_list("kind", flat=True))
        self.assertEqual(kinds, ["created", "deadline", "assigned", "edited", "status"])

    def test_form_checks(self):
        for bad in ({"title": ""}, {"department": 9999}, {"assignee": ""}, {"priority": "huge"}, {"due_date": "soon"}, {"due_time": "25:99", "due_date": "2026-12-23"}, {"due_time": "14:00", "due_date": ""}, {"repeat": "hourly"}, {"title": "x" * 201}):
            with self.assertRaises(ValueError, msg=bad):
                services.create_task(self.peter, self.form(**bad))


class OfficeTvLoginTest(Base):
    def test_tv_login(self):
        tv = User.objects.create_user("tv", "tv@x.ca", "pw", first_name="Office", last_name="TV")
        UserAccess.objects.create(user=tv, pages=["tasks:tv"])
        self.assertNotIn(tv.pk, [p["id"] for p in services.board(self.peter)["options"]["people"]])  # can't be given tasks
        self.assertNotIn(tv.pk, [p["id"] for p in services.settings_payload()["people"]])
        everyone = [p["id"] for p in services.board(self.peter)["options"]["people"]]
        self.assertTrue({self.peter.pk, self.cassidy.pk, self.rep.pk} <= set(everyone))  # with or without page limits
        with self.assertRaises(ValueError):
            services.create_task(self.peter, self.form(assignee=tv.pk))  # not even by sending it directly
        self.client.force_login(tv)
        self.assertEqual(self.client.get("/api/tasks/tv/").status_code, 200)
        self.assertEqual(self.client.get("/api/insights/manager/").status_code, 403)  # nothing else
        self.assertEqual(self.client.get("/api/jobber/status/").status_code, 200)
        self.assertEqual(self.client.post("/api/tasks/tasks/", self.form(), content_type="application/json").status_code, 403)
        task = self.task("Call client", instructions="code 1234")
        for path in ("/api/tasks/board/", f"/api/tasks/tasks/{task.pk}/", "/api/tasks/settings/"):
            self.assertEqual(self.client.get(path).status_code, 403, path)  # only the TV feed, no instructions or history
        self.assertEqual(self.client.post(f"/api/tasks/tasks/{task.pk}/action/", {"action": "complete"}, content_type="application/json").status_code, 403)
        self.assertNotIn("instructions", self.client.get("/api/tasks/tv/").json()["tasks"][0])


class VisibilityTest(Base):
    def test_confidential_and_tv(self):
        self.task("secret", confidential=True, assignee=self.cassidy)
        self.task("off tv", show_on_tv=False)
        self.task("public")
        rep = [t["title"] for t in services.board(self.rep)["tasks"]]
        self.assertEqual(sorted(rep), ["off tv", "public"])  # not the confidential one
        self.assertIn("secret", [t["title"] for t in services.board(self.cassidy)["tasks"]])  # hers
        self.assertIn("secret", [t["title"] for t in services.board(self.peter)["tasks"]])
        tv = services.board(self.peter, tv=True)
        self.assertEqual([t["title"] for t in tv["tasks"]], ["public"])
        self.assertEqual(tv["counters"]["outstanding"], 1)  # counters match what's shown
        self.assertNotIn("instructions", tv["tasks"][0])
        self.assertEqual(tv["options"]["people"], [])


class ApiTest(Base):
    def test_endpoints(self):
        self.client.force_login(self.cassidy)  # limited to the Manager overview: tasks still open
        self.assertEqual(self.client.get("/api/tasks/board/").status_code, 200)
        self.assertEqual(self.client.get("/api/tasks/tv/").status_code, 200)
        self.assertEqual(self.client.post("/api/tasks/tasks/", self.form(), content_type="application/json").status_code, 403)
        self.assertEqual(self.client.get("/api/tasks/settings/").status_code, 403)

        self.client.force_login(self.peter)
        self.assertEqual(self.client.post("/api/tasks/tasks/", "title=x", content_type="application/x-www-form-urlencoded").status_code, 415)
        response = self.client.post("/api/tasks/tasks/", self.form(due_date=str(self.today), due_time="14:00"), content_type="application/json")
        self.assertEqual(response.status_code, 201)
        pk = response.json()["task"]["id"]
        self.assertEqual(self.client.post("/api/tasks/tasks/", self.form(title=""), content_type="application/json").status_code, 400)
        self.assertEqual(self.client.patch(f"/api/tasks/tasks/{pk}/", {"priority": "urgent"}, content_type="application/json").json()["task"]["priority"], "urgent")
        self.assertEqual(self.client.get("/api/tasks/tasks/99999/").status_code, 404)
        detail = self.client.get(f"/api/tasks/tasks/{pk}/").json()["task"]
        self.assertTrue(detail["history"])

        settings = self.client.put(
            "/api/tasks/settings/",
            {"departments": [{"id": self.office.pk, "daily_target": "6", "weekly_target": ""}], "people": [{"id": self.cassidy.pk, "can_manage": True, "can_approve": True}], "due_soon_minutes": 90},
            content_type="application/json",
        ).json()
        office = next(d for d in settings["departments"] if d["id"] == self.office.pk)
        self.assertEqual((office["daily_target"], office["weekly_target"], settings["due_soon_minutes"]), (6, None, 90))
        self.assertTrue(next(p for p in settings["people"] if p["id"] == self.cassidy.pk)["can_approve"])
        self.client.put("/api/tasks/settings/", {"people": [{"id": self.peter.pk, "can_manage": True, "can_approve": False}]}, content_type="application/json")
        self.assertFalse(TaskRole.objects.get(user=self.peter).can_manage)  # an admin's forced tick isn't stored
        for odd in ({"departments": {"a": 1}}, {"people": ["x"]}):
            self.assertEqual(self.client.put("/api/tasks/settings/", odd, content_type="application/json").status_code, 400)
        self.assertEqual(self.client.put("/api/tasks/settings/", {"departments": [{"id": self.office.pk, "daily_target": "-1"}]}, content_type="application/json").status_code, 400)

        self.client.force_login(self.rep)
        self.assertEqual(self.client.post(f"/api/tasks/tasks/{pk}/action/", {"action": "complete"}, content_type="application/json").json()["task"]["status"], "completed")
        self.assertEqual(self.client.post(f"/api/tasks/tasks/{pk}/action/", {"action": "fly"}, content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post(f"/api/tasks/tasks/{pk}/action/", json.dumps([1]), content_type="application/json").status_code, 400)
        self.client.logout()
        self.assertEqual(self.client.get("/api/tasks/board/").status_code, 401)
