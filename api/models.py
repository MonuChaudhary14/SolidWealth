import re

from django.db import models


class NavEntry(models.Model):
    company_name = models.CharField(max_length=255, blank=True, db_index=True)
    scheme_code = models.CharField(max_length=64, db_index=True)
    isin = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    isin_div_payout_growth = models.CharField(
        max_length=64, blank=True, null=True, db_index=True
    )
    isin_div_reinvestment = models.CharField(
        max_length=64, blank=True, null=True, db_index=True
    )
    scheme_name = models.CharField(max_length=512, db_index=True)
    nav = models.DecimalField(max_digits=20, decimal_places=6, null=True)
    repurchase_price = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    sale_price = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    nav_date = models.DateField(db_index=True)
    raw_line = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["scheme_code", "nav_date"]),
            models.Index(fields=["company_name", "nav_date"]),
        ]

    def __str__(self):
        return f"{self.scheme_code} | {self.scheme_name} | {self.nav_date}"


class EmailSubscriber(models.Model):
    name = models.CharField(max_length=255)
    email = models.EmailField(unique=True, db_index=True)
    mobile_number = models.CharField(max_length=20, blank=True, null=True)
    source = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    interests = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    receive_daily = models.BooleanField(default=True)
    receive_weekly = models.BooleanField(default=True)
    receive_monthly = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        self.email = (self.email or "").strip().lower()
        m = self.mobile_number or ""
        m = re.sub(r"\s+", " ", m).strip()
        self.mobile_number = m or None
        if self.source:
            self.source = self.source.strip() or None
        if not isinstance(self.interests, list):
            self.interests = []
        if self.receive_daily:
            self.receive_weekly = True
            self.receive_monthly = True
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} <{self.email}>"


class BlogPost(models.Model):
    heading = models.CharField(max_length=255, db_index=True)
    small_content = models.CharField(max_length=500)
    full_content = models.TextField()
    blog_type = models.CharField(max_length=120, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.heading} ({self.blog_type})"


class BlogRotationState(models.Model):
    singleton_key = models.CharField(max_length=32, unique=True, default="featured")
    ordered_blog_ids = models.JSONField(default=list, blank=True)
    cursor = models.PositiveIntegerField(default=0)
    cycle_started_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Blog rotation state: {self.singleton_key}"


class MarketSnapshot(models.Model):
    snapshot_date = models.DateField(unique=True, db_index=True)
    gold_price = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    silver_price = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    crude_oil_price = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    bitcoin_price = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    nifty_50_value = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    sensex_value = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    usd_inr_rate = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    # Prior trading day's close for each value field above, as decimal strings,
    # e.g. {"nifty_50_value": "25810.850000"}. Used for day-change percentages.
    previous_close = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-snapshot_date", "-created_at"]

    def __str__(self):
        return f"Market snapshot for {self.snapshot_date}"


class MutualFundDataUpload(models.Model):
    category = models.CharField(
        max_length=255,
        blank=True,
        help_text="e.g. Equity: ELSS (leave blank to auto-detect from Excel)",
    )
    file = models.FileField(upload_to="uploads/mutual_funds/")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        cat = self.category or "Auto-detected"
        return f"{cat} (Uploaded: {self.uploaded_at.date()})"


class MutualFundPerformance(models.Model):
    category = models.CharField(max_length=255, db_index=True)
    scheme_name = models.CharField(max_length=512)
    nav = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    launch_date = models.DateField(null=True, blank=True)
    aum_crore = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )
    ber_percent = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    ter_percent = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    rating = models.CharField(max_length=100, null=True, blank=True)
    ytd_return = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    return_1w = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    return_1m = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    return_3m = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    return_6m = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    return_1yr = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    rank_1yr = models.CharField(max_length=50, null=True, blank=True)
    return_2yr = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    rank_2yr = models.CharField(max_length=50, null=True, blank=True)
    return_3yr = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    rank_3yr = models.CharField(max_length=50, null=True, blank=True)
    return_5yr = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    rank_5yr = models.CharField(max_length=50, null=True, blank=True)
    return_10yr = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    rank_10yr = models.CharField(max_length=50, null=True, blank=True)
    mean = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    sharpe_ratio = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    alpha = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    beta = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    std_deviation = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    fund_manager = models.CharField(max_length=512, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["category"]),
        ]

    def __str__(self):
        return f"{self.scheme_name} ({self.category})"


class PageVisitLog(models.Model):
    path = models.CharField(max_length=512, db_index=True)
    method = models.CharField(max_length=10, default="GET")
    ip_address = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    user = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="page_visits",
    )
    user_agent = models.TextField(blank=True, default="")
    referer = models.TextField(blank=True, default="")
    status_code = models.PositiveIntegerField(default=200, db_index=True)
    response_time_ms = models.FloatField(default=0.0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["path", "created_at"]),
            models.Index(fields=["status_code", "created_at"]),
        ]

    def __str__(self):
        return f"{self.method} {self.path} - {self.status_code} ({self.created_at.strftime('%Y-%m-%d %H:%M:%S')})"


class NewsArticle(models.Model):
    """An original news brief written by the LLM from an RSS headline."""

    CATEGORY_CHOICES = [
        ("markets", "Markets"),
        ("mutual_funds", "Mutual Funds"),
        ("economy", "Economy"),
        ("personal_finance", "Personal Finance"),
        ("commodities", "Commodities"),
    ]
    STATUS_PUBLISHED = "published"
    STATUS_HIDDEN = "hidden"
    STATUS_CHOICES = [(STATUS_PUBLISHED, "Published"), (STATUS_HIDDEN, "Hidden")]

    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=120, unique=True)
    summary = models.TextField()
    # The full article: 2-4 paragraphs (what happened, background, why it matters).
    body = models.JSONField(default=list, blank=True)
    key_points = models.JSONField(default=list, blank=True)
    investor_impact = models.TextField(blank=True, default="")
    category = models.CharField(max_length=32, choices=CATEGORY_CHOICES, db_index=True)
    # 1-10 from the LLM; used with source_count to rank stories for emails.
    importance = models.PositiveSmallIntegerField(default=5)
    # How many feeds carried the story; bigger news appears on more sites.
    source_count = models.PositiveSmallIntegerField(default=1)
    source_name = models.CharField(max_length=120)
    # Kept for the admin only; the API never exposes it (no links out).
    source_url = models.URLField(max_length=1000, blank=True, default="")
    source_published_at = models.DateTimeField(db_index=True)
    image_url = models.URLField(max_length=1000, blank=True, default="")
    image_credit = models.CharField(max_length=255, blank=True, default="")
    image_credit_url = models.URLField(max_length=1000, blank=True, default="")
    image_source = models.CharField(max_length=20, blank=True, default="")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PUBLISHED, db_index=True
    )
    # Pinned articles always make the email picks for their day.
    pinned = models.BooleanField(default=False)
    email_pick_date = models.DateField(null=True, blank=True, db_index=True)
    # When the story was sent to the app as a push notification, if ever.
    pushed_at = models.DateTimeField(null=True, blank=True)
    llm_provider = models.CharField(max_length=40, blank=True, default="")
    published_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-published_at", "-id"]

    def __str__(self):
        return self.title


class NewsSourceItem(models.Model):
    """Every RSS item seen: the dedupe record and the queue of stories to write."""

    STATUS_PENDING = "pending"
    STATUS_WRITTEN = "written"
    STATUS_DUPLICATE = "duplicate"
    STATUS_SKIPPED = "skipped"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_WRITTEN, "Written"),
        (STATUS_DUPLICATE, "Duplicate"),
        (STATUS_SKIPPED, "Skipped (not finance)"),
        (STATUS_FAILED, "Failed"),
    ]

    guid = models.CharField(max_length=64, unique=True)
    source_name = models.CharField(max_length=120, db_index=True)
    title = models.CharField(max_length=500)
    snippet = models.TextField(blank=True, default="")
    link = models.URLField(max_length=1000, blank=True, default="")
    published_at = models.DateTimeField(db_index=True)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    # Why the last attempt to write this story was rejected, for the admin.
    last_error = models.CharField(max_length=255, blank=True, default="")
    # For duplicates: the item for the same story that gets written.
    duplicate_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="duplicates",
    )
    article = models.ForeignKey(
        NewsArticle, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-published_at"]

    def __str__(self):
        return f"[{self.source_name}] {self.title}"


class LLMProviderUsage(models.Model):
    """Per-provider daily call count and cooldown, so free quotas are respected."""

    provider = models.CharField(max_length=30)
    date = models.DateField()
    calls = models.PositiveIntegerField(default=0)
    failures = models.PositiveIntegerField(default=0)
    disabled_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "provider"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "date"], name="unique_llm_usage_per_day"
            )
        ]

    def __str__(self):
        return f"{self.provider} {self.date}: {self.calls} calls"
