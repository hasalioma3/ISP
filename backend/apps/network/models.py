from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from apps.customers.models import Customer
from apps.notifications.fields import EncryptedCharField


def default_portal_url():
    """Deferred (not baked into a migration) so CAPTIVE_PORTAL_URL can be
    changed per environment without needing a new migration."""
    return settings.CAPTIVE_PORTAL_URL


class Router(models.Model):
    """
    MikroTik Router inventory
    """
    name = models.CharField(max_length=100)
    ip_address = models.GenericIPAddressField(unique=True)
    username = models.CharField(max_length=100)
    password = models.CharField(max_length=100)
    port = models.IntegerField(default=8728)
    use_ssl = models.BooleanField(default=False)

    # Provisioning: subnets used to auto-configure this router's Hotspot/PPPoE
    # server, IP pools, DHCP and NAT. Gateway is the first usable address in
    # each subnet (e.g. "10.5.50.0/24" -> gateway 10.5.50.1, pool .2-.254).
    hotspot_subnet = models.CharField(
        max_length=20, default='10.5.50.0/24',
        help_text="CIDR subnet for Hotspot clients, e.g. 10.5.50.0/24"
    )
    pppoe_subnet = models.CharField(
        max_length=20, default='10.5.60.0/24',
        help_text="CIDR subnet for PPPoE clients, e.g. 10.5.60.0/24"
    )
    dns_servers = models.CharField(max_length=100, default='8.8.8.8,8.8.4.4')

    # Optional -- lets the Router Bandwidth Trend report (apps.analytics)
    # show headroom % against actual usage. Left blank, the report still
    # shows raw usage trend, just without a capacity comparison.
    uplink_mbps = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Optional: this router's uplink capacity in Mbps, for headroom % in the Router Bandwidth Trend report."
    )

    # External captive portal (the React app's /portal page) that this
    # router's Hotspot login.html redirects unauthenticated clients to,
    # passing along MAC/login-link so the portal can log them back in.
    portal_url = models.CharField(
        max_length=200, blank=True, default=default_portal_url,
        help_text="External captive portal URL, e.g. https://yourdomain.com/portal"
    )

    # Expired PPPoE customers are kept connected on a walled-off profile
    # that only reaches the renewal portal, instead of being disabled (see
    # MIKROTIK_EXPIRED_SUBNET in settings). Set by "Enable renewal portal",
    # which also puts the router-side rules in place; off = the old
    # behaviour (secret disabled on expiry).
    expired_portal_enabled = models.BooleanField(default=False)

    # Status
    is_active = models.BooleanField(default=True)
    last_sync = models.DateTimeField(blank=True, null=True)
    provisioned = models.BooleanField(default=False)
    provisioned_at = models.DateTimeField(blank=True, null=True)

    # Snapshot of the router's resources taken immediately before the last
    # provisioning run, so config that existed prior to our writes can be
    # inspected/restored manually if something needs rolling back.
    pre_provision_snapshot = models.JSONField(blank=True, null=True)
    pre_provision_snapshot_at = models.DateTimeField(blank=True, null=True)

    # Outcome of the last "Sync Users" run, which goes through Celery: a
    # router with dozens of customers takes longer than the web request
    # timeout, which used to kill the request mid-sync with no visible
    # error. {'status': 'running'|'done'|'error', 'started_at',
    # 'finished_at', 'success': [...], 'failed': [...], 'error'}.
    last_user_sync = models.JSONField(blank=True, null=True)

    # Reachability, refreshed by the usage poll (every USAGE_POLL_SECONDS)
    # and by every live health read. Pages render from these instead of
    # contacting the router: an offline router used to tie up a web worker
    # on every dashboard poll until the connect timed out, and with few
    # workers that froze the whole portal. is_online is None until the
    # first check. last_health is the last good /system/resource read, so
    # an offline router still shows what it looked like when last seen.
    is_online = models.BooleanField(null=True, blank=True)
    status_checked_at = models.DateTimeField(blank=True, null=True)
    last_seen_at = models.DateTimeField(blank=True, null=True)
    last_error = models.CharField(max_length=255, blank=True, default='')
    last_health = models.JSONField(blank=True, null=True)

    # The radio management VLAN's subnet on this router ("Enable Radio
    # Management VLAN"), e.g. 10.5.90.0/24; empty when it isn't set up.
    # Every router gets its own, so the VPN can route to each site's radios
    # (plan_management_vlan skips the ones other routers hold).
    mgmt_vlan_subnet = models.CharField(max_length=18, blank=True, default='')

    # Metadata
    location = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'routers'
        ordering = ['name']
        verbose_name = _('Router')
        verbose_name_plural = _('Routers')
    
    def __str__(self):
        return f"{self.name} - {self.ip_address}"


class PPPoESecret(models.Model):
    """
    PPPoE user credentials on MikroTik
    """
    STATUS_CHOICES = [
        ('enabled', 'Enabled'),
        ('disabled', 'Disabled'),
    ]
    
    customer = models.OneToOneField(
        Customer,
        on_delete=models.CASCADE,
        related_name='pppoe_secret'
    )
    router = models.ForeignKey(
        Router,
        on_delete=models.CASCADE,
        related_name='pppoe_secrets'
    )
    
    # PPPoE Credentials
    username = models.CharField(max_length=100, unique=True)
    password = models.CharField(max_length=100)
    
    # Profile & Speed
    profile = models.CharField(max_length=100)
    local_address = models.GenericIPAddressField(blank=True, null=True)
    remote_address = models.GenericIPAddressField(blank=True, null=True)
    
    # Status
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='enabled')
    
    # Sync Status
    synced_to_router = models.BooleanField(default=False)
    last_sync = models.DateTimeField(blank=True, null=True)

    # Set while the customer is expired and parked on the renewal-portal
    # profile: the fixed address the router gives them, and since when.
    # portal_since is part of the sign-in token, so a token stops working
    # the moment they renew (or are put on the portal again later).
    portal_address = models.GenericIPAddressField(blank=True, null=True)
    portal_since = models.DateTimeField(blank=True, null=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'pppoe_secrets'
        ordering = ['username']
        verbose_name = _('PPPoE Secret')
        verbose_name_plural = _('PPPoE Secrets')
    
    def __str__(self):
        return f"{self.username} - {self.profile}"


class HotspotUser(models.Model):
    """
    Hotspot user credentials on MikroTik
    """
    STATUS_CHOICES = [
        ('enabled', 'Enabled'),
        ('disabled', 'Disabled'),
    ]
    
    customer = models.OneToOneField(
        Customer,
        on_delete=models.CASCADE,
        related_name='hotspot_user'
    )
    router = models.ForeignKey(
        Router,
        on_delete=models.CASCADE,
        related_name='hotspot_users'
    )
    
    # Hotspot Credentials
    username = models.CharField(max_length=100, unique=True)
    password = models.CharField(max_length=100)
    
    # Profile & Limits
    profile = models.CharField(max_length=100)
    mac_address = models.CharField(max_length=17, blank=True, null=True)
    
    # Time & Data Limits
    uptime_limit = models.CharField(max_length=50, blank=True, null=True)
    bytes_limit = models.BigIntegerField(blank=True, null=True)
    
    # Status
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='enabled')
    
    # Sync Status
    synced_to_router = models.BooleanField(default=False)
    last_sync = models.DateTimeField(blank=True, null=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'hotspot_users'
        ordering = ['username']
        verbose_name = _('Hotspot User')
        verbose_name_plural = _('Hotspot Users')
    
    def __str__(self):
        return f"{self.username} - {self.profile}"


class ActiveSession(models.Model):
    """
    Current active network sessions
    """
    SESSION_TYPE_CHOICES = [
        ('pppoe', 'PPPoE'),
        ('hotspot', 'Hotspot'),
        ('static', 'Static IP'),
    ]
    
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='active_sessions'
    )
    router = models.ForeignKey(
        Router,
        on_delete=models.CASCADE,
        related_name='active_sessions'
    )
    
    # Session Details
    session_type = models.CharField(max_length=10, choices=SESSION_TYPE_CHOICES)
    session_id = models.CharField(max_length=100)
    username = models.CharField(max_length=100)
    
    # Network Information
    ip_address = models.GenericIPAddressField()
    mac_address = models.CharField(max_length=17, blank=True, null=True)
    # Hotspot sessions only: the router's hotspot server the client is on,
    # which is what tells one spot from another on a shared router (see
    # HotspotLocation).
    hotspot_server = models.CharField(max_length=64, blank=True, default='')
    
    # Usage Statistics
    upload_bytes = models.BigIntegerField(default=0)
    download_bytes = models.BigIntegerField(default=0)
    uptime_seconds = models.IntegerField(default=0)
    
    # Timestamps
    start_time = models.DateTimeField()
    last_update = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'active_sessions'
        ordering = ['-start_time']
        verbose_name = _('Active Session')
        verbose_name_plural = _('Active Sessions')
        unique_together = ['router', 'session_id']
    
    def __str__(self):
        return f"{self.username} - {self.ip_address} - {self.session_type}"
    
    @property
    def total_bytes(self):
        return self.upload_bytes + self.download_bytes
    
    @property
    def total_gb(self):
        return round(self.total_bytes / (1024 ** 3), 2)


class HotspotLocation(models.Model):
    """
    A named hotspot spot. A spot is recognised by either or both of:

    - a hotspot server on its router (its own interface/VLAN; RouterOS
      reports the server on every hotspot session), and/or
    - the access points that broadcast it (AccessPoint below): several
      spots can share one router port and one hotspot server, and then
      only the access points know which spot a device is at.

    Sessions and usage store the raw router + server (and access point),
    so naming or renaming a spot later also applies to what was recorded
    before. A server that isn't named yet still shows in the report under
    its router and server name.
    """
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='hotspot_locations')
    # Blank for a spot told apart only by its access points.
    hotspot_server = models.CharField(max_length=64, blank=True, default='')
    name = models.CharField(max_length=100)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'hotspot_locations'
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['router', 'hotspot_server'], condition=~models.Q(hotspot_server=''),
                                    name='hotspot_location_unique_server'),
        ]

    def __str__(self):
        return f'{self.name} ({self.router.name}{" / " + self.hotspot_server if self.hotspot_server else ""})'


class AccessPoint(models.Model):
    """
    A Wi-Fi unit broadcasting the hotspot SSID at a spot (e.g. a NanoStation
    M2). Polled every minute for the devices connected to it
    (services/access_points.py), which is how a buyer's device is placed
    at a spot when several spots share one router port. Needs a fixed IP
    the billing server can reach, and a login on the unit.
    """
    KIND_CHOICES = [
        ('airos', 'Ubiquiti airOS (NanoStation / airMAX M)'),
        ('tplink_eap', 'TP-Link EAP, standalone (EAP110-Outdoor)'),
    ]

    location = models.ForeignKey(HotspotLocation, on_delete=models.CASCADE, related_name='access_points')
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='airos')
    ip_address = models.GenericIPAddressField()
    use_https = models.BooleanField(default=True)
    username = models.CharField(max_length=100)
    # Encrypted at rest with NOTIFICATIONS_ENCRYPTION_KEY (same field as
    # the notification credentials); never returned by the API.
    password = EncryptedCharField(max_length=512, blank=True)
    is_active = models.BooleanField(default=True)

    # Written by the poll.
    last_polled_at = models.DateTimeField(null=True, blank=True)
    last_ok_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    client_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'access_points'
        ordering = ['location__name', 'name']

    def __str__(self):
        return f'{self.name} ({self.ip_address})'


class LoadTestAgentSettings(models.Model):
    """Where the load-test agent is (one row, set on the Load Test page).
    The token is encrypted at rest and never sent back out."""
    url = models.CharField(max_length=200, blank=True)
    token = EncryptedCharField(max_length=512, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'load_test_agent_settings'

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]


class LoadTest(models.Model):
    """
    One load test of a router (services/loadtest.py): N PPPoE and N hotspot
    customers played by the load-test agent, with the router's CPU, memory
    and session counts and the agent's login/traffic numbers sampled every
    few seconds into `timeline`, and the totals in `summary`.
    """
    STATUS_CHOICES = [(s, s) for s in ('queued', 'preparing', 'running', 'stopping', 'cleaning', 'finished',
                                        'stopped', 'failed')]
    router = models.ForeignKey(Router, on_delete=models.SET_NULL, null=True, related_name='load_tests')
    router_name = models.CharField(max_length=100)
    params = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='queued')
    log = models.JSONField(default=list)
    timeline = models.JSONField(default=list)
    summary = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'load_tests'
        ordering = ['-created_at']

    ACTIVE = ('queued', 'preparing', 'running', 'stopping', 'cleaning')


class WifiSighting(models.Model):
    """
    One unbroken stretch of a device being connected to one access point:
    opened when a poll first sees it there, its last_seen pushed forward by
    every poll that still does. "Where was this phone at 14:05?" is then
    the stretch covering 14:05 -- that is how a sale is placed at the spot
    the buyer was at when paying.
    """
    access_point = models.ForeignKey(AccessPoint, on_delete=models.CASCADE, related_name='sightings')
    mac_address = models.CharField(max_length=17)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()

    class Meta:
        db_table = 'wifi_sightings'
        indexes = [models.Index(fields=['mac_address', 'last_seen'])]


class StaticQueueCounter(models.Model):
    """
    Last-seen byte counters of a static customer's simple queue. Unlike a
    PPPoE/Hotspot session, a simple queue's counters survive the device
    going offline, so the baseline can't live on ActiveSession (deleted
    whenever the IP drops off the online list) -- otherwise every
    reappearance re-counted the queue's whole lifetime total as new usage.
    """
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='static_queue_counters')
    username = models.CharField(max_length=100)
    upload_bytes = models.BigIntegerField(default=0)
    download_bytes = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'static_queue_counters'
        unique_together = ['router', 'username']

    def __str__(self):
        return f"{self.username} @ {self.router_id}"
