from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower, Trim
from django.core.validators import MinValueValidator
from django.utils.translation import gettext_lazy as _
from apps.customers.models import Customer


class BillingPlan(models.Model):
    """
    Billing plans for PPPoE and Hotspot services
    """
    SERVICE_TYPE_CHOICES = [
        ('pppoe', 'PPPoE'),
        ('hotspot', 'Hotspot'),
        ('static', 'Static IP'),
    ]
    
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    service_type = models.CharField(max_length=10, choices=SERVICE_TYPE_CHOICES)
    
    # Speed Configuration (in Mbps)
    download_speed = models.IntegerField(help_text="Download speed in Mbps")
    upload_speed = models.IntegerField(help_text="Upload speed in Mbps")
    
    # Pricing
    price = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='KES')
    
    # Duration
    # Duration
    duration_value = models.IntegerField(default=30, help_text="Duration value (e.g., 30 for 30 days)")
    DURATION_UNIT_CHOICES = [
        ('minutes', 'Minutes'),
        ('hours', 'Hours'),
        ('days', 'Days'),
        ('months', 'Months'),
    ]
    duration_unit = models.CharField(
        max_length=10, 
        choices=DURATION_UNIT_CHOICES, 
        default='days',
        help_text="Unit of time for the duration"
    )
    
    # Legacy field - keeping for backward compatibility in codebase until fully migrated
    duration_days = models.IntegerField(default=30, help_text="Legacy: Subscription duration in days")
    
    # Data Limits (Optional)
    data_limit_gb = models.DecimalField(
        max_digits=10,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text="Data limit in GB (null for unlimited)",
    )

    # After this usage threshold, apply the optional reduced speeds.
    fup_limit_gb = models.PositiveIntegerField(null=True, blank=True)
    fup_download_speed = models.PositiveIntegerField(null=True, blank=True, help_text="FUP download speed in Mbps")
    fup_upload_speed = models.PositiveIntegerField(null=True, blank=True, help_text="FUP upload speed in Mbps")

    # Daily FUP (PPPoE plans): once a subscriber moves this much data in one
    # calendar day (Africa/Nairobi), they drop to the daily speeds until
    # midnight, then go back to full speed. Independent of the plan-period
    # FUP above; when both are in force the plan-period one wins (it is the
    # longer-lived restriction). All three set, or all three blank.
    daily_fup_limit_gb = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
        help_text="Daily usage (GB) after which the daily FUP speeds apply until midnight",
    )
    daily_fup_download_speed = models.PositiveIntegerField(null=True, blank=True, help_text="Daily FUP download speed in Mbps")
    daily_fup_upload_speed = models.PositiveIntegerField(null=True, blank=True, help_text="Daily FUP upload speed in Mbps")
    
    # MikroTik Profile Names
    mikrotik_profile = models.CharField(
        max_length=100,
        help_text="MikroTik profile name for this plan"
    )
    
    # Associated Routers
    routers = models.ManyToManyField(
        'network.Router', 
        blank=True,
        related_name='billing_plans',
        help_text="Routers where this plan should be provisioned"
    )
    
    # Status
    is_active = models.BooleanField(default=True)
    # Promo plans are only sold via vouchers; each MAC may redeem one per week.
    is_promo = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'billing_plans'
        ordering = ['price']
        verbose_name = _('Billing Plan')
        verbose_name_plural = _('Billing Plans')
        constraints = [
            models.UniqueConstraint(
                Lower(Trim('name')),
                name='billing_plan_name_ci_unique',
            ),
            models.CheckConstraint(
                check=(
                    Q(fup_limit_gb__isnull=True, fup_download_speed__isnull=True, fup_upload_speed__isnull=True)
                    | (
                        Q(fup_limit_gb__gt=0, fup_download_speed__gt=0, fup_upload_speed__gt=0)
                        & Q(fup_download_speed__lte=F('download_speed'))
                        & Q(fup_upload_speed__lte=F('upload_speed'))
                        & (Q(data_limit_gb__isnull=True) | Q(fup_limit_gb__lt=F('data_limit_gb')))
                    )
                ),
                name='billing_plan_fup_valid',
            ),
        ]
    
    def __str__(self):
        return f"{self.name} - {self.download_speed}/{self.upload_speed} Mbps - KES {self.price}"

    def get_fup_mikrotik_profile(self):
        return f"{self.mikrotik_profile}-fup"

    @property
    def has_daily_fup(self):
        return bool(self.service_type == 'pppoe' and self.daily_fup_limit_gb
                    and self.daily_fup_download_speed and self.daily_fup_upload_speed)

    def get_daily_fup_mikrotik_profile(self):
        return f"{self.mikrotik_profile}-dfup"

    def get_duration_timedelta(self):
        """
        The plan's real duration, from duration_value/duration_unit --
        NOT duration_days, which is a legacy field that's never kept in
        sync (e.g. a 15-minute plan can have duration_days=30, its
        unrelated default value). Every place that computes a subscription
        expiry must go through this, not duplicate the unit-conversion
        logic -- that duplication is exactly how a "15 minutes" hotspot
        voucher once ended up with a 1-month expiry: one call site used
        duration_value/duration_unit correctly, another used the stale
        legacy duration_days.
        """
        from datetime import timedelta
        if self.duration_unit == 'minutes':
            return timedelta(minutes=self.duration_value)
        elif self.duration_unit == 'hours':
            return timedelta(hours=self.duration_value)
        elif self.duration_unit == 'months':
            return timedelta(days=self.duration_value * 30)  # Approx
        elif self.duration_unit == 'days':
            return timedelta(days=self.duration_value)
        return timedelta(days=self.duration_days)  # Fallback for bad/missing duration_unit

    def expiry_from(self, start):
        """
        When a period of this plan starting at `start` ends. Every new,
        renewed or switched subscription's expiry must come from here.

        PPPoE periods end at midnight (23:59:59 Nairobi time) of the day the
        duration runs out, not at the time of day they were paid: a 30-day
        plan paid at 10:00 on 13 Dec runs to the end of 12 Jan. Every PPPoE
        customer is then suspended in the same overnight expiry run instead
        of in the middle of their working day, and since renewals extend
        from the old expiry they stay on midnight from then on. Paying after
        expiry starts a new period straight away (apply_subscription), so
        reconnection is immediate. Hotspot plans (minutes/hours) keep exact
        times.
        """
        end = start + self.get_duration_timedelta()
        if self.service_type == 'pppoe':
            end = end_of_local_day(end)
        return end


def end_of_local_day(moment):
    """23:59:59 (Nairobi time) on the day of `moment`, as an aware datetime."""
    from django.utils import timezone
    local = timezone.localtime(moment)
    return local.replace(hour=23, minute=59, second=59, microsecond=0)


class Subscription(models.Model):
    """
    Customer subscriptions to billing plans
    """
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('expired', 'Expired'),
        ('suspended', 'Suspended'),
        ('cancelled', 'Cancelled'),
    ]
    
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='subscriptions'
    )
    plan = models.ForeignKey(
        BillingPlan,
        on_delete=models.PROTECT,
        related_name='subscriptions'
    )
    
    # Subscription Period
    start_date = models.DateTimeField(auto_now_add=True)
    expiry_date = models.DateTimeField()
    
    # Status
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='active')
    fup_applied = models.BooleanField(default=False)
    # Local date the daily FUP was applied; cleared when it's lifted after
    # midnight. Non-null and == today means "throttled for the rest of today".
    daily_fup_date = models.DateField(null=True, blank=True)
    # Percentages of the plan's data cap already announced to the customer
    # (e.g. [50, 75]), so each usage alert goes out once per subscription.
    usage_alerts_sent = models.JSONField(default=list, blank=True)
    # A hotspot free trial (FreeTrialSettings): free, so it is never
    # credited back on a plan switch and never auto-renewed from balance.
    is_trial = models.BooleanField(default=False)
    # Start of the usage count that FUP, data caps and usage alerts check.
    # Set on every renewal or plan switch (apply_subscription), which keeps
    # the same row but must start a fresh count: before this an early
    # renewal kept adding the old month's data to the new one, so a
    # customer already over the FUP stayed throttled through the month they
    # had just paid for. Null = since the subscription began. Read it
    # through UsageRecord.objects...current_period(), never by hand.
    usage_since = models.DateTimeField(null=True, blank=True)
    
    # Auto-renewal
    auto_renew = models.BooleanField(default=False)
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    notes = models.TextField(blank=True)
    
    class Meta:
        db_table = 'subscriptions'
        ordering = ['-created_at']
        verbose_name = _('Subscription')
        verbose_name_plural = _('Subscriptions')
    
    def __str__(self):
        return f"{self.customer.username} - {self.plan.name} - {self.status}"
    
    @property
    def is_expired(self):
        from django.utils import timezone
        return timezone.now() > self.expiry_date

    def usage_period_start(self):
        return self.usage_since or self.start_date

    def usage_period_end(self):
        """When the current usage count (FUP) starts over: the end of this
        FUP period for PPPoE/static (see roll_fup_periods), else expiry."""
        from datetime import timedelta
        from django.conf import settings
        if self.plan.service_type in ('pppoe', 'static'):
            return min(self.usage_period_start() + timedelta(days=settings.FUP_PERIOD_DAYS), self.expiry_date)
        return self.expiry_date
    
    @property
    def days_remaining(self):
        from django.utils import timezone
        delta = self.expiry_date - timezone.now()
        return max(0, delta.days)


class Transaction(models.Model):
    """
    Payment transactions
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]
    
    PAYMENT_METHOD_CHOICES = [
        ('mpesa', 'M-Pesa'),
        ('cash', 'Cash'),
        ('bank', 'Bank Transfer'),
        ('balance', 'Account Balance'),
        ('other', 'Other'),
    ]
    
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='transactions'
    )
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='transactions'
    )
    
    # Transaction Details
    transaction_id = models.CharField(max_length=100, unique=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='KES')
    
    # Payment Method
    payment_method = models.CharField(
        max_length=10,
        choices=PAYMENT_METHOD_CHOICES,
        default='mpesa'
    )
    
    # M-Pesa Specific Fields
    mpesa_receipt_number = models.CharField(max_length=100, blank=True, null=True)
    # 100 chars because a C2B payment's mpesa_phone_number may be the raw
    # SHA-256 hash Safaricom sends instead of a real MSISDN (see
    # apps.payments.services.phone_hash), not just a phone number.
    mpesa_phone_number = models.CharField(max_length=100, blank=True, null=True)
    mpesa_transaction_date = models.DateTimeField(blank=True, null=True)
    
    # Status
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    notes = models.TextField(blank=True)
    
    class Meta:
        db_table = 'transactions'
        ordering = ['-created_at']
        verbose_name = _('Transaction')
        verbose_name_plural = _('Transactions')
    
    def __str__(self):
        return f"{self.transaction_id} - {self.customer.username} - KES {self.amount}"


class UsageRecordQuerySet(models.QuerySet):
    def current_period(self):
        """Only the records that count towards their subscription's current
        usage period (see Subscription.usage_since). Works across many
        subscriptions in one query."""
        return self.filter(Q(subscription__usage_since__isnull=True)
                           | Q(created_at__gte=F('subscription__usage_since')))


class UsageRecord(models.Model):
    """
    Track customer data and time usage
    """
    objects = UsageRecordQuerySet.as_manager()

    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='usage_records'
    )
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.CASCADE,
        related_name='usage_records'
    )
    
    # Usage Data
    upload_bytes = models.BigIntegerField(default=0)
    download_bytes = models.BigIntegerField(default=0)
    session_time_seconds = models.IntegerField(default=0)
    
    # Session Information
    session_id = models.CharField(max_length=100, blank=True)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField(null=True, blank=True)
    
    # Network Information
    nas_ip_address = models.GenericIPAddressField(blank=True, null=True)
    framed_ip_address = models.GenericIPAddressField(blank=True, null=True)
    # Hotspot usage: the router's hotspot server it came through (with
    # nas_ip_address, which hotspot spot -- see network.HotspotLocation).
    # Blank for PPPoE/static, and for hotspot usage recorded before this.
    hotspot_server = models.CharField(max_length=64, blank=True, default='')
    # The access point the device was connected to (see
    # network.AccessPoint), when the spot's access points are polled.
    access_point = models.ForeignKey('network.AccessPoint', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='+')
    
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'usage_records'
        ordering = ['-start_time']
        verbose_name = _('Usage Record')
        verbose_name_plural = _('Usage Records')
    
    def __str__(self):
        return f"{self.customer.username} - {self.start_time}"
    
    @property
    def total_bytes(self):
        return self.upload_bytes + self.download_bytes
    
    @property
    def total_gb(self):
        return round(self.total_bytes / (1024 ** 3), 2)


class VoucherBatch(models.Model):
    """
    Groups of generated vouchers
    """
    created_at = models.DateTimeField(auto_now_add=True)
    quantity = models.IntegerField()
    value = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    plan = models.ForeignKey(
        'billing.BillingPlan',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='voucher_batches'
    )
    generated_by = models.ForeignKey(
        Customer,
        on_delete=models.SET_NULL,
        null=True,
        related_name='generated_batches'
    )
    note = models.CharField(max_length=255, blank=True)
    # Who the batch's codes were last handed to (sales people), and when --
    # shown on the Vouchers page so it's clear which batch is with whom.
    sent_to = models.CharField(max_length=500, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'voucher_batches'
        ordering = ['-created_at']
        verbose_name = _('Voucher Batch')
        verbose_name_plural = _('Voucher Batches')
    
    def __str__(self):
        return f"Batch #{self.id} - {self.quantity} x {self.value}"


class Voucher(models.Model):
    """
    Prepaid vouchers for account top-up
    """
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('used', 'Used'),
        ('expired', 'Expired'),
    ]
    
    batch = models.ForeignKey(
        VoucherBatch,
        on_delete=models.CASCADE,
        related_name='vouchers'
    )
    plan = models.ForeignKey(
        'billing.BillingPlan',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vouchers'
    )
    code = models.CharField(max_length=20, unique=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    
    status = models.CharField(
        max_length=10, 
        choices=STATUS_CHOICES, 
        default='active'
    )
    
    # Redemption Details
    used_by = models.ForeignKey(
        Customer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='used_vouchers'
    )
    used_at = models.DateTimeField(null=True, blank=True)
    used_mac = models.CharField(max_length=17, blank=True, db_index=True)
    
    expiry_date = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'vouchers'
        ordering = ['-created_at']
        verbose_name = _('Voucher')
        verbose_name_plural = _('Vouchers')
        indexes = [
            models.Index(fields=['code']),
            models.Index(fields=['status']),
        ]
    
    def __str__(self):
        return f"{self.code} - {self.amount}"


class FreeTrialSettings(models.Model):
    """
    Hotspot free trial, configured by an admin (Plans page): a guest on the
    captive portal taps "Try free" and gets `minutes` of internet on
    `plan`'s speed. Each device (MAC) and phone number may take one trial
    every `every_days` days; 0 means only once, ever. Single row (load()).
    """
    enabled = models.BooleanField(default=False)
    minutes = models.PositiveIntegerField(default=30)
    every_days = models.PositiveIntegerField(default=1)
    plan = models.ForeignKey(
        BillingPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        limit_choices_to={'service_type': 'hotspot'},
        help_text='Hotspot plan whose speed (MikroTik profile) and routers the trial uses. Its price is ignored.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'free_trial_settings'

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class FreeTrialUse(models.Model):
    """One free trial taken: by device and phone, for the "how often" check and the report."""
    mac_address = models.CharField(max_length=17, db_index=True)
    phone_number = models.CharField(max_length=15, db_index=True)
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, related_name='free_trials')
    subscription = models.ForeignKey('Subscription', on_delete=models.SET_NULL, null=True, related_name='+')
    minutes = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'free_trial_uses'
        ordering = ['-created_at']
