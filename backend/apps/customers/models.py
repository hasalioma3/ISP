from decimal import Decimal

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.payments.services.phone_hash import fix_bare_phone, hash_phone


class Customer(AbstractUser):
    """
    Custom User model for ISP customers
    """
    SERVICE_TYPE_CHOICES = [
        ('pppoe', 'PPPoE'),
        ('hotspot', 'Hotspot'),
        ('both', 'Both'),
        ('static', 'Static IP'),
    ]
    
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('suspended', 'Suspended'),
        ('expired', 'Expired'),
        ('pending', 'Pending'),
    ]

    ROLE_CHOICES = [
        ('admin', 'Admin'),
        ('technician', 'Technician'),
        ('sales', 'Sales Person'),
    ]

    # Staff role -- only meaningful when is_staff=True. Controls which
    # admin sections a staff account can see/use (see apps.customers.permissions).
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='admin')

    # Personal Information
    phone_number = models.CharField(max_length=15, unique=False, db_index=True, blank=True, default='')
    # SHA-256 of phone_number in 254XXXXXXXXX form -- Safaricom's C2B
    # confirmations send the paying MSISDN hashed the same way (data
    # minimization rollout, complete since 2026-03-24), so this is how C2B
    # payments get matched back to a customer. Kept in sync in save().
    phone_hash = models.CharField(max_length=64, blank=True, db_index=True)
    # A second number the customer pays from (a spouse's or work phone):
    # C2B payments from either number match this customer. Messages still go
    # to the primary phone_number only. Its hash is kept in sync in save().
    secondary_phone_number = models.CharField(max_length=15, blank=True, default='')
    secondary_phone_hash = models.CharField(max_length=64, blank=True, db_index=True)
    id_number = models.CharField(max_length=20, blank=True, null=True)
    address = models.TextField(blank=True)
    # Set via the Telegram bot webhook when the customer sends /start
    # <username> -- Telegram doesn't let a bot message a user first, so
    # automated Telegram notifications only reach customers who've linked
    # their chat this way.
    telegram_chat_id = models.CharField(max_length=32, blank=True, null=True, db_index=True)
    
    # Service Information
    service_type = models.CharField(
        max_length=10,
        choices=SERVICE_TYPE_CHOICES,
        default='pppoe'
    )
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default='pending'
    )
    
    # PPPoE Credentials
    pppoe_username = models.CharField(max_length=100, unique=True, blank=True, null=True)
    pppoe_password = models.CharField(max_length=100, blank=True, null=True)
    
    # Hotspot Credentials
    hotspot_username = models.CharField(max_length=100, unique=True, blank=True, null=True)
    hotspot_password = models.CharField(max_length=100, blank=True, null=True)
    hotspot_mac_address = models.CharField(max_length=17, blank=True, null=True)

    # Static IP customers (no PPPoE/Hotspot auth -- billed and rate-limited
    # purely off this fixed address via a router-side Simple Queue)
    static_ip_address = models.GenericIPAddressField(blank=True, null=True)


    # Account Information
    # Decimal default, not float -- a float default stays a raw Python
    # float in memory (not converted to Decimal) until the row is reloaded
    # from the DB, which breaks Decimal arithmetic (e.g. balance credits)
    # against a customer created earlier in the same request/process.
    account_balance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    # Metadata
    notes = models.TextField(blank=True)
    is_verified = models.BooleanField(default=False)
    
    class Meta:
        db_table = 'customers'
        ordering = ['-created_at']
        verbose_name = _('Customer')
        verbose_name_plural = _('Customers')
    
    def __str__(self):
        return f"{self.username} - {self.phone_number}"

    def save(self, *args, **kwargs):
        # A bare "725316559" (leading 0 / 254 forgotten) is stored as
        # "254725316559" so SMS, STK and C2B hash matching all work; numbers
        # already in 07... or 254... form are kept exactly as entered.
        if self.phone_number:
            self.phone_number = fix_bare_phone(self.phone_number)
        self.phone_hash = hash_phone(self.phone_number) if self.phone_number else ''
        if self.secondary_phone_number:
            self.secondary_phone_number = fix_bare_phone(self.secondary_phone_number)
        self.secondary_phone_hash = hash_phone(self.secondary_phone_number) if self.secondary_phone_number else ''
        super().save(*args, **kwargs)
        self._detach_mac_from_stale_customers()

    def _detach_mac_from_stale_customers(self):
        """A MAC logs in as one customer; drop it from old accounts with no live subscription."""
        if not self.hotspot_mac_address:
            return
        from django.utils import timezone
        live = Customer.objects.filter(
            subscriptions__status='active', subscriptions__expiry_date__gt=timezone.now()
        ).values('pk')
        Customer.objects.filter(hotspot_mac_address__iexact=self.hotspot_mac_address).exclude(
            pk=self.pk
        ).exclude(pk__in=live).update(hotspot_mac_address=None)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip() or self.username


class LoginActivity(models.Model):
    """
    Successful login events, for the admin dashboard's Recent Activity feed.
    """
    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name='login_activities'
    )
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'login_activities'
        ordering = ['-created_at']
        verbose_name = _('Login Activity')
        verbose_name_plural = _('Login Activities')

    def __str__(self):
        return f"{self.customer.username} logged in at {self.created_at}"
