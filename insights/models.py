from decimal import Decimal

from django.conf import settings
from django.db import models

from integrations.models import Integration
from operations.models import Client, Job

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_SCHEDULED_RESUME = "scheduled_resume"
STATUS_CANCELLED = "cancelled"
PLAN_STATUS_CHOICES = [
    (STATUS_ACTIVE, "Active"),
    (STATUS_PAUSED, "Paused"),
    (STATUS_SCHEDULED_RESUME, "Scheduled to resume"),
    (STATUS_CANCELLED, "Cancelled"),
]
PRICING_VISIT = "visit"
PRICING_INVOICE = "invoice"
PRICING_NONE = "none"
PRICING_CHOICES = [
    (PRICING_VISIT, "Visit price"),
    (PRICING_INVOICE, "From invoices"),
    (PRICING_NONE, "No price in Jobber"),
]

# Paused and scheduled-to-resume plans still count as recurring clients, but not in Active MRR.
PAUSED_STATUSES = {STATUS_PAUSED, STATUS_SCHEDULED_RESUME}


class InsightsSetting(models.Model):
    """Small key/value store (MRR tracking start date, future alert thresholds)."""

    key = models.CharField(max_length=80, unique=True)
    value = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.key

    @classmethod
    def get(cls, key, default=None):
        row = cls.objects.filter(key=key).first()
        return row.value if row else default

    @classmethod
    def put(cls, key, value):
        cls.objects.update_or_create(key=key, defaults={"value": value})


class RecurringPlan(models.Model):
    """One Jobber recurring job, with its detected price/frequency and manual overrides."""

    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="recurring_plans")
    job = models.OneToOneField(Job, on_delete=models.CASCADE, related_name="recurring_plan")
    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_plans")
    name = models.CharField(max_length=255, blank=True, default="")
    division = models.CharField(max_length=64, blank=True, default="", db_index=True)
    service = models.CharField(max_length=255, blank=True, default="")

    # Detected from Jobber every night.
    frequency = models.CharField(max_length=64, blank=True, default="")
    visits_per_month = models.DecimalField(max_digits=8, decimal_places=4, default=0)
    visit_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    monthly_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # Where the price came from: visit line items, or invoices when visits carry a fixed monthly
    # price (or no price) — see insights.mrr.price_plan.
    pricing_source = models.CharField(max_length=16, choices=PRICING_CHOICES, default=PRICING_VISIT, db_index=True)
    start_date = models.DateField(null=True, blank=True, db_index=True)
    end_date = models.DateField(null=True, blank=True, db_index=True)
    detected_status = models.CharField(max_length=32, choices=PLAN_STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    last_detected_at = models.DateTimeField(null=True, blank=True)

    # Set in Insights by authorized users. Override wins over detection.
    status_override = models.CharField(max_length=32, choices=PLAN_STATUS_CHOICES, blank=True, default="")
    pause_reason = models.CharField(max_length=255, blank=True, default="")
    pause_start = models.DateField(null=True, blank=True)
    expected_return = models.DateField(null=True, blank=True)
    manual_monthly_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    manual_note = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "id"]
        indexes = [models.Index(fields=["integration", "detected_status"])]

    def __str__(self):
        return self.name or f"Plan {self.pk}"

    @property
    def status(self) -> str:
        return self.status_override or self.detected_status

    @property
    def effective_monthly_value(self) -> Decimal:
        if self.manual_monthly_value is not None:
            return self.manual_monthly_value
        return self.monthly_value or Decimal("0")


class MrrSnapshot(models.Model):
    """End-of-month MRR of a plan. Months before tracking started are rebuilt from visit history."""

    SOURCE_HISTORY = "history"
    SOURCE_TRACKED = "tracked"
    SOURCE_CHOICES = [(SOURCE_HISTORY, "Rebuilt from visit history"), (SOURCE_TRACKED, "Tracked nightly")]

    plan = models.ForeignKey(RecurringPlan, on_delete=models.CASCADE, related_name="snapshots")
    month = models.DateField(db_index=True)  # first day of month
    monthly_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    status = models.CharField(max_length=32, choices=PLAN_STATUS_CHOICES, default=STATUS_ACTIVE)
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES, default=SOURCE_HISTORY)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["plan", "month"], name="uniq_mrr_snapshot_plan_month")]
        indexes = [models.Index(fields=["month", "status"])]


class MrrChange(models.Model):
    """A detected or manual change to a plan (price, frequency, status)."""

    TYPE_NEW = "new"
    TYPE_PRICE = "price"
    TYPE_FREQUENCY = "frequency"
    TYPE_STATUS = "status"
    TYPE_CORRECTION = "correction"
    TYPE_CHOICES = [
        (TYPE_NEW, "New plan"),
        (TYPE_PRICE, "Price change"),
        (TYPE_FREQUENCY, "Frequency change"),
        (TYPE_STATUS, "Status change"),
        (TYPE_CORRECTION, "Manual correction"),
    ]

    plan = models.ForeignKey(RecurringPlan, on_delete=models.CASCADE, related_name="changes")
    changed_on = models.DateField(db_index=True)
    change_type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    old_value = models.CharField(max_length=120, blank=True, default="")
    new_value = models.CharField(max_length=120, blank=True, default="")
    monthly_delta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    note = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-changed_on", "-id"]


class AlertRule(models.Model):
    """A limit on a Master Dashboard number: flag it when it crosses the limit."""

    ABOVE = "above"
    BELOW = "below"
    UP_PCT = "up_pct"
    DOWN_PCT = "down_pct"
    ABOVE_METRIC = "above_metric"
    BELOW_METRIC = "below_metric"
    VS_METRIC = (ABOVE_METRIC, BELOW_METRIC)
    CONDITION_CHOICES = [
        (ABOVE, "Goes above"),
        (BELOW, "Goes below"),
        (UP_PCT, "Rises by more than (%)"),
        (DOWN_PCT, "Falls by more than (%)"),
        (ABOVE_METRIC, "Is higher than another number"),
        (BELOW_METRIC, "Is lower than another number"),
    ]
    COMPARE_CHOICES = [("previous", "Previous period"), ("last_year", "Same period last year")]

    metric = models.CharField(max_length=64)
    condition = models.CharField(max_length=16, choices=CONDITION_CHOICES)
    threshold = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # The other number, for "is higher / lower than another number" (e.g. Churned MRR vs New MRR).
    compare_metric = models.CharField(max_length=64, blank=True, default="")
    compare_to = models.CharField(max_length=16, choices=COMPARE_CHOICES, default="previous")
    note = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["metric", "id"]

    def __str__(self):
        return f"{self.metric} {self.condition} {self.threshold}"


class RecurringQuoteIgnore(models.Model):
    """
    A client taken off "Needs recurring quote" by hand (Peter, Dec 9 2026), and the log of it: who, when, why,
    and who undid it. It covers the clean it was made on (its job, and anything up to its date): a later
    first/deep clean puts the client back on the list. The names and the clean are kept as they were, so
    the log still reads right if the visit is later deleted in Jobber.
    """

    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="+")
    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")  # the log outlives it
    job = models.ForeignKey(Job, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    visit_external_id = models.CharField(max_length=160, blank=True, default="")
    covers_until = models.DateTimeField()  # the ignored clean's start: anything up to it stays hidden
    client_name = models.CharField(max_length=255, blank=True, default="")
    visit_title = models.CharField(max_length=500, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    ignored_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    ignored_by_name = models.CharField(max_length=255, blank=True, default="")
    ignored_at = models.DateTimeField(auto_now_add=True)
    undone_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    undone_by_name = models.CharField(max_length=255, blank=True, default="")
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-ignored_at", "-id"]
        indexes = [models.Index(fields=["integration", "client", "undone_at"])]

    def __str__(self):
        return f"{self.client_name} ignored {self.ignored_at:%Y-%m-%d}"


class AttentionIgnore(models.Model):
    """
    An item taken off a Needs-attention list by hand (Peter, Dec 10 2026), and the log of it: visits to rebook,
    first visits to confirm, overdue complaints. The item stays off its list until someone undoes it; it leaves
    the list anyway once it's done in Jobber or the Hub. What it was is kept as it was, for the log.
    """

    LIST_REBOOK = "visits_to_rebook"
    LIST_CONFIRM = "first_visits_to_confirm"
    LIST_COMPLAINTS = "complaints_overdue"
    LIST_CHOICES = [
        (LIST_REBOOK, "Visits to rebook"),
        (LIST_CONFIRM, "First visits to confirm"),
        (LIST_COMPLAINTS, "Overdue complaints"),
    ]

    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="+")
    list = models.CharField(max_length=40, choices=LIST_CHOICES)
    item_key = models.CharField(max_length=200)  # the visit's Jobber id, "quote-12" / "calculator-7", the complaint's Hub id
    client_name = models.CharField(max_length=255, blank=True, default="")
    title = models.CharField(max_length=500, blank=True, default="")
    item_date = models.DateField(null=True, blank=True)
    reason = models.TextField(blank=True, default="")
    ignored_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    ignored_by_name = models.CharField(max_length=255, blank=True, default="")
    ignored_at = models.DateTimeField(auto_now_add=True)
    undone_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    undone_by_name = models.CharField(max_length=255, blank=True, default="")
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-ignored_at", "-id"]
        indexes = [models.Index(fields=["integration", "list", "undone_at"])]

    def __str__(self):
        return f"{self.list} {self.item_key} ignored {self.ignored_at:%Y-%m-%d}"
