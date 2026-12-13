"""
Django settings for isp_billing project.
"""

from pathlib import Path
from decouple import config
from datetime import timedelta
import dj_database_url

# Build paths inside the project like this: BASE_DIR / 'subdir'
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY', default='django-insecure-dev-key-change-in-production')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config('DEBUG', default=True, cast=bool)

ALLOWED_HOSTS = [h.strip() for h in config('ALLOWED_HOSTS', default='localhost,127.0.0.1,192.168.1.151,isp.hasalioma.online,192.168.88.13').split(',')]
if 'isp.hasalioma.online' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('isp.hasalioma.online')
if '192.168.88.13' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('192.168.88.13')
print(f"DEBUG: ALLOWED_HOSTS={ALLOWED_HOSTS}")

# Security settings for HTTP deployment
# Security settings (Enable only in production)
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
else:
    SECURE_SSL_REDIRECT = False
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_CROSS_ORIGIN_OPENER_POLICY = None

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third party apps
    'rest_framework',
    'rest_framework_simplejwt',
    'corsheaders',
    'django_filters',
    'django_celery_beat',
    'django_celery_results',
    
    # Local apps
    'apps.customers',
    'apps.billing',
    'apps.payments',
    'apps.notifications',
    'apps.network',
    'apps.analytics',
    'apps.sitesettings',
    'apps.accounting',
    'apps.inventory',
    'apps.audit',
    'apps.backups',
    'apps.archive',
    'apps.loyalty',
    'apps.invoicing',
    'apps.tr069',
]

if DEBUG:
    INSTALLED_APPS += ['debug_toolbar']

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # First, so nothing below touches the database while a backup is being restored.
    'apps.backups.middleware.MaintenanceMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # After auth so request.user exists; records who changed what (apps/audit).
    'apps.audit.middleware.AuditMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG:
    MIDDLEWARE.insert(0, 'debug_toolbar.middleware.DebugToolbarMiddleware')

# CSRF Trusted Origins (for production HTTPS). Django rejects any
# session-authenticated POST (e.g. every Django admin form) whose Origin
# isn't listed here, regardless of ALLOWED_HOSTS -- keep this in sync with
# wherever the app is actually being accessed from.
CSRF_TRUSTED_ORIGINS = config(
    'CSRF_TRUSTED_ORIGINS',
    default='http://localhost:8000,http://127.0.0.1:8000,https://isp.hasalioma.online'
).split(',')

ROOT_URLCONF = 'isp_billing.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'isp_billing.wsgi.application'

# Database
DATABASES = {
    'default': dj_database_url.config(
        default=config('DATABASE_URL', default='sqlite:///db.sqlite3'),
        conn_max_age=600
    )
}
# Persistent connections (above) go stale when Postgres drops them -- a db
# container restart, or a restore from Settings -> Backups, which ends every
# other session before pg_restore. Without this the first request on each
# stale connection fails with "server closed the connection unexpectedly";
# with it, Django pings the connection at the start of a request and
# reconnects if it's gone.
DATABASES['default']['CONN_HEALTH_CHECKS'] = True

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Nairobi'  # East Africa Time for Kenya
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files
MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'mediafiles'

# Matches nginx's client_max_body_size (nginx/default.conf) -- explicit
# here rather than relying on Django's 2.5MB default, which is too small
# for a phone camera photo (receipt/invoice attachments).
DATA_UPLOAD_MAX_MEMORY_SIZE = 15 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 15 * 1024 * 1024

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom User Model
AUTH_USER_MODEL = 'customers.Customer'

# REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        # SimpleJWT plus scoped tokens (the renewal portal's pass).
        'apps.customers.authentication.ScopedJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    'DATETIME_FORMAT': '%Y-%m-%d %H:%M:%S',
}

# JWT Configuration
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=24),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# CORS Configuration
CORS_ALLOWED_ORIGINS = config(
    'CORS_ALLOWED_ORIGINS',
    default='http://localhost:5173,http://127.0.0.1:5173'
).split(',') + ['http://192.168.1.151', 'http://192.168.88.11', 'https://isp.hasalioma.online', 'http://192.168.88.13', 'http://192.168.88.13:5173']

CORS_ALLOW_CREDENTIALS = True

# Celery Configuration
CELERY_BROKER_URL = config('CELERY_BROKER_URL', default='redis://localhost:6379/0')
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default='redis://localhost:6379/0')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE

# Tests: an in-memory broker, so code that queues tasks (on_commit hooks,
# .delay calls) never waits on connection retries to a Redis that isn't there.
import sys as _sys
if 'test' in _sys.argv[1:2]:
    CELERY_BROKER_URL = 'memory://'
    CELERY_RESULT_BACKEND = 'cache+memory://'
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'

# M-Pesa Configuration
MPESA_ENVIRONMENT = config('MPESA_ENVIRONMENT', default='sandbox')
MPESA_CONSUMER_KEY = config('MPESA_CONSUMER_KEY', default='')
MPESA_CONSUMER_SECRET = config('MPESA_CONSUMER_SECRET', default='')
# The shortcode your Daraja app is actually authorized/API-enabled under
# (used for BusinessShortCode + STK password generation + C2B
# registration). For a till linked under a head-office/organization
# shortcode, this is the HEAD OFFICE number, not the till customers dial.
MPESA_SHORTCODE = config('MPESA_SHORTCODE', default='174379')
# 'paybill' or 'till' -- determines whether STK Push requests use
# CustomerPayBillOnline or CustomerBuyGoodsOnline as TransactionType.
# Safaricom rejects the wrong one for a given shortcode's account type.
MPESA_SHORTCODE_TYPE = config('MPESA_SHORTCODE_TYPE', default='paybill')
# Only needed when MPESA_SHORTCODE_TYPE=till and the till number customers
# actually pay to differs from MPESA_SHORTCODE (the head-office/API
# shortcode) -- used as PartyB in STK Push requests. Defaults to
# MPESA_SHORTCODE, which is correct whenever they're the same number.
MPESA_TILL_NUMBER = config('MPESA_TILL_NUMBER', default='')
MPESA_PASSKEY = config('MPESA_PASSKEY', default='')
MPESA_CALLBACK_URL = config('MPESA_CALLBACK_URL', default='https://isp.hasalioma.online/api/payments/callback/')

# Shared secret embedded in the C2B validation/confirmation URL paths, since
# Safaricom's webhooks can't send custom auth headers -- see
# apps/payments/views.py::_check_c2b_token.
MPESA_C2B_SECRET = config('MPESA_C2B_SECRET', default='')

# M-Pesa API URLs
if MPESA_ENVIRONMENT == 'production':
    MPESA_BASE_URL = 'https://api.safaricom.co.ke'
else:
    MPESA_BASE_URL = 'https://sandbox.safaricom.co.ke'

# Africa's Talking SMS Configuration
AFRICASTALKING_ENVIRONMENT = config('AFRICASTALKING_ENVIRONMENT', default='sandbox')
# Sandbox apps are always literally named "sandbox" regardless of your real
# AT account username -- set AFRICASTALKING_USERNAME=sandbox when testing.
AFRICASTALKING_USERNAME = config('AFRICASTALKING_USERNAME', default='sandbox')
AFRICASTALKING_API_KEY = config('AFRICASTALKING_API_KEY', default='')
# Optional alphanumeric Sender ID registered with AT -- omitted from the
# request entirely when blank, so AT falls back to its shared shortcode.
AFRICASTALKING_SENDER_ID = config('AFRICASTALKING_SENDER_ID', default='')

if AFRICASTALKING_ENVIRONMENT == 'production':
    AFRICASTALKING_BASE_URL = 'https://api.africastalking.com'
else:
    AFRICASTALKING_BASE_URL = 'https://api.sandbox.africastalking.com'

# Notifications: SMS/WhatsApp/Telegram credentials now live in the DB
# (NotificationSettings, encrypted) rather than env vars -- the
# AFRICASTALKING_* vars above are only read once, by a data migration, to
# seed that table on deploy so the already-working SMS flow doesn't go
# dark; the settings page is the source of truth after that.
#
# This key must stay out of the database -- encrypting DB-stored secrets
# with a key that's also DB-stored protects nothing. Required: generate one
# per tenant with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# and set NOTIFICATIONS_ENCRYPTION_KEY in that tenant's .env/.env.prod.
NOTIFICATIONS_ENCRYPTION_KEY = config('NOTIFICATIONS_ENCRYPTION_KEY', default='')

# Internal-only Docker service name of the WhatsApp (Baileys) sidecar --
# wiring, not a secret, so it's fine as a plain default.
WHATSAPP_SIDECAR_URL = config('WHATSAPP_SIDECAR_URL', default='http://whatsapp_service:3000')
# Pause between WhatsApp sends in a bulk broadcast, to reduce the ban risk
# that comes with QR-paired (unofficial) WhatsApp automation.
WHATSAPP_BROADCAST_DELAY_SECONDS = config('WHATSAPP_BROADCAST_DELAY_SECONDS', default=4, cast=int)

# TR-069 (GenieACS, apps/tr069). ACS_NBI_URL is GenieACS's admin API: an
# internal Docker service name, never published -- it has no auth of its
# own (same network-isolation-as-access-control as the WhatsApp sidecar).
ACS_NBI_URL = config('ACS_NBI_URL', default='http://genieacs_nbi:7557')
# What customer devices are told to connect to (shown on the CPE page for
# technicians to type into a device's TR-069 settings), e.g.
# http://192.168.58.252:7547 -- the Pi's address as the CPEs reach it.
ACS_PUBLIC_URL = config('ACS_PUBLIC_URL', default='')
# What technicians type as the device's "ACS username/password" (Huawei
# won't save TR-069 settings without them). GenieACS accepts any by
# default; these are just one value everyone uses, shown on the CPE page.
ACS_USERNAME = config('ACS_USERNAME', default='acs')
ACS_PASSWORD = config('ACS_PASSWORD', default='')
# The login GenieACS uses to knock on a device ("connection request") so
# a reboot / PPPoE push runs now instead of at its next periodic check-in.
# A device never reveals its own, so the sync sets these on every device
# once (apps.tr069.tasks.sync_cpe_devices); then GenieACS knows them.
ACS_CR_USERNAME = config('ACS_CR_USERNAME', default='')
ACS_CR_PASSWORD = config('ACS_CR_PASSWORD', default='')

# MikroTik Configuration
MIKROTIK_HOST = config('MIKROTIK_HOST', default='192.168.88.1')
MIKROTIK_USERNAME = config('MIKROTIK_USERNAME', default='admin')
MIKROTIK_PASSWORD = config('MIKROTIK_PASSWORD', default='')
MIKROTIK_PORT = config('MIKROTIK_PORT', default=8728, cast=int)
MIKROTIK_USE_SSL = config('MIKROTIK_USE_SSL', default=False, cast=bool)
# TCP connect + login timeout for the RouterOS API. A reachable router
# answers in well under a second; routeros-api's own default (15s) meant
# every request touching an offline router stalled a web worker that long.
# Reads after login keep the longer MIKROTIK_READ_TIMEOUT so big lists and
# exports still finish.
MIKROTIK_CONNECT_TIMEOUT = config('MIKROTIK_CONNECT_TIMEOUT', default=4.0, cast=float)
MIKROTIK_READ_TIMEOUT = config('MIKROTIK_READ_TIMEOUT', default=15.0, cast=float)
# How long a router marked offline is trusted as offline before a page
# request is allowed to try it live again. The usage poll re-checks offline
# routers every USAGE_POLL_SECONDS regardless, so this only matters when
# the Celery workers are down.
MIKROTIK_OFFLINE_RECHECK_SECONDS = config('MIKROTIK_OFFLINE_RECHECK_SECONDS', default=60, cast=int)

# Bridge that Hotspot and PPPoE servers are bound to on every router.
# Provisioning creates it (if missing) and puts the router's ports on it so
# both services share one LAN-side bridge. Port roles, on every model:
#   ether1                         internet (MIKROTIK_WAN_INTERFACE)
#   MIKROTIK_MANAGEMENT_PORTS      management, never touched (ether2)
#   every other physical port      hotspot/PPPoE: ether3..etherN, SFP and
#                                  Wi-Fi -- read from the router itself, so a
#                                  10-port model gets all 8, a 5-port one 3
#                                  (NetworkAutomation.provision_bridge_ports).
# MIKROTIK_PROVISION_BRIDGE_PORTS, if set, replaces the automatic list with a
# fixed one (the old behaviour) -- leave it empty normally.
MIKROTIK_PROVISION_INTERFACE = config('MIKROTIK_PROVISION_INTERFACE', default='hotspot_bridge')
MIKROTIK_MANAGEMENT_PORTS = [
    p.strip() for p in config('MIKROTIK_MANAGEMENT_PORTS', default='ether2').split(',') if p.strip()
]
MIKROTIK_PROVISION_BRIDGE_PORTS = [
    p.strip() for p in config('MIKROTIK_PROVISION_BRIDGE_PORTS', default='').split(',') if p.strip()
]

# The internet-facing port, by the same ether1-as-WAN convention noted
# above -- used only to read live WAN throughput counters for the admin
# dashboard's Router View card (get_system_health). Not enforced anywhere;
# if a router's actual WAN port differs, override per-deployment via env.
MIKROTIK_WAN_INTERFACE = config('MIKROTIK_WAN_INTERFACE', default='ether1')

# Source subnets allowed to reach Winbox/SSH via "Enable WAN Management Access",
# on any interface. Defaults to all private (RFC1918) ranges, which covers any
# LAN or VPN; public addresses stay blocked. Override via env to narrow it.
MIKROTIK_MGMT_ALLOWED_SUBNETS = [
    s.strip() for s in config(
        'MIKROTIK_MGMT_ALLOWED_SUBNETS', default='10.0.0.0/8,172.16.0.0/12,192.168.0.0/16'
    ).split(',') if s.strip()
]

# Preferred VLAN ID for the radio management network ("Enable Radio
# Management VLAN" on the MikroTik page). If this ID is already used on the
# router, the next free one is picked; the subnet is always chosen
# automatically from what's free on the router (see plan_management_vlan).
MIKROTIK_MGMT_VLAN_ID = config('MIKROTIK_MGMT_VLAN_ID', default=90, cast=int)

# Subnets besides the router's own WAN-side LAN that may reach the radio
# management VLAN -- they arrive through the WAN port via the LAN router,
# e.g. the UniFi Teleport VPN (192.168.2.0/24). The default lives here, not
# in .env.prod, because deploy_update.sh doesn't sync .env.prod to the Pi.
# Customer subnets are always blocked above these, even if they overlap.
MIKROTIK_MGMT_VLAN_ALLOWED_SUBNETS = [
    s.strip() for s in config('MIKROTIK_MGMT_VLAN_ALLOWED_SUBNETS', default='192.168.2.0/24').split(',')
    if s.strip()
]

# Rate-limit applied to the built-in "default" Hotspot/PPPoE profiles at
# provisioning time. Whoever ends up on "default" isn't on a real billing
# plan's profile -- either a session that was never (or failed to be)
# assigned to their plan's profile, or a walled-garden/unrecognized dial-in.
# Leaving it unlimited (RouterOS's own default) means any such gap silently
# hands out full-speed, uncapped internet -- this is a deliberately
# conservative throttle, not a real plan.
MIKROTIK_DEFAULT_PROFILE_RATE_LIMIT = config('MIKROTIK_DEFAULT_PROFILE_RATE_LIMIT', default='1M/1M')

# Extra hosts (beyond CAPTIVE_PORTAL_URL's own host, which is always
# walled-gardened automatically during provisioning) that must stay
# reachable to unauthenticated Hotspot clients. Usually not needed.
MIKROTIK_WALLED_GARDEN_HOSTS = [
    h.strip() for h in config('MIKROTIK_WALLED_GARDEN_HOSTS', default='').split(',')
    if h.strip()
]

# Default external captive portal URL (CaptivePortal.tsx) suggested when
# adding/provisioning a router -- set this per environment (a LAN IP while
# testing, the real domain once one is actually deployed and reachable).
CAPTIVE_PORTAL_URL = config('CAPTIVE_PORTAL_URL', default='')

# The customer sign-in page put in the login details sent to a newly
# registered customer. Empty = CAPTIVE_PORTAL_URL's site + /login.
CUSTOMER_PORTAL_URL = config('CUSTOMER_PORTAL_URL', default='')

# Renewal portal for expired PPPoE customers (Network -> router -> "Expired
# PPPoE renewal portal"). Instead of disabling an expired secret, the router
# keeps it connected on a walled-off profile: each expired customer gets a
# fixed address from MIKROTIK_EXPIRED_SUBNET (derived from their customer
# id, so the router knows who is behind every address without asking us),
# web traffic from those addresses goes through the router's web proxy, and
# the proxy redirects each one to /renew with that customer's own signed
# token -- that's how the portal can sign them in without a password.
# The subnet must not overlap any LAN/PPPoE/hotspot subnet on the routers.
# A /16 has room for ~65,000 customer ids; beyond that addresses wrap and
# two expired customers could collide.
MIKROTIK_EXPIRED_SUBNET = config('MIKROTIK_EXPIRED_SUBNET', default='10.255.0.0/16')
MIKROTIK_EXPIRED_PROXY_PORT = config('MIKROTIK_EXPIRED_PROXY_PORT', default=8082, cast=int)
# Enough to load the portal and approve an M-Pesa prompt, not to keep using
# the connection for free.
# A PPPoE/static subscription longer than this (e.g. a 3-month plan) gets
# a fresh FUP allowance every FUP_PERIOD_DAYS, counted from when it was
# bought -- 30, the length of a "month" in plan durations, so a 3-month
# plan is exactly three FUP periods. See apps.network.tasks.roll_fup_periods.
FUP_PERIOD_DAYS = config('FUP_PERIOD_DAYS', default=30, cast=int)

# Load testing (apps.network.services.loadtest): the agent that plays N
# PPPoE/hotspot customers from a Linux machine cabled to a hotspot port
# (loadtest-agent/), and the prefix of the temporary test plans/customers
# it creates -- everything with it is removed after a test, and it keeps
# hotspot test accounts off every router but the one under test.
LOADTEST_AGENT_URL = config('LOADTEST_AGENT_URL', default='')
LOADTEST_AGENT_TOKEN = config('LOADTEST_AGENT_TOKEN', default='')
LOADTEST_PREFIX = 'loadtest-'
# MAC prefix of the agent's simulated customers (loadtest-agent/agent.py
# MAC_PREFIX): their DHCP leases and hotspot hosts are removed after a test.
LOADTEST_MAC_PREFIX = '02:15:7E'
# Test accounts are activated on the router this many at a time (each on
# its own API connection) -- one after another, 50 took minutes.
LOADTEST_ACTIVATION_WORKERS = config('LOADTEST_ACTIVATION_WORKERS', default=8, cast=int)

MIKROTIK_EXPIRED_RATE_LIMIT = config('MIKROTIK_EXPIRED_RATE_LIMIT', default='512k/512k')
# Plain-HTTP host names a parked line may still fetch for real instead of
# being redirected (comma-separated; the web proxy matches the Host header,
# `*` wildcards allowed). For a customer's own Wi-Fi router's "am I online?"
# check: some (e.g. Huawei) treat the redirect as "no internet" and then
# answer every page with their own status page (192.168.8.1). Leave empty
# unless you've seen the host in the router's web-proxy log -- each host
# listed here also stops being a captive-portal trigger for phones.
MIKROTIK_EXPIRED_PASSTHROUGH_HOSTS = [
    h.strip() for h in config('MIKROTIK_EXPIRED_PASSTHROUGH_HOSTS', default='').split(',') if h.strip()
]

# RADIUS Configuration (Optional)
RADIUS_SERVER = config('RADIUS_SERVER', default='127.0.0.1')
RADIUS_SECRET = config('RADIUS_SECRET', default='testing123')
RADIUS_AUTH_PORT = config('RADIUS_AUTH_PORT', default=1812, cast=int)
RADIUS_ACCT_PORT = config('RADIUS_ACCT_PORT', default=1813, cast=int)

# Debug Toolbar
INTERNAL_IPS = ['127.0.0.1', 'localhost']

# Logging Configuration
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file': {
            'class': 'logging.FileHandler',
            'filename': BASE_DIR / 'logs' / 'isp_billing.log',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
        },
        'apps': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
        },
        'mpesa': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
        },
        'mikrotik': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
        },
        # SMS/WhatsApp/Telegram senders log here -- unconfigured, only
        # WARNING+ leaked out via Python's last-resort stderr handler and
        # nothing reached the log file.
        'notifications': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
        },
        'tr069': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
        },
    },
}


# Audit log (apps/audit): rows older than this are purged nightly. 0 = keep forever.
AUDIT_RETENTION_DAYS = config('AUDIT_RETENTION_DAYS', default=365, cast=int)

# Backups (apps/backups). In Docker, /backups is its own volume
# (isp_backup_volume) -- outside the ./backend bind mount so an rsync
# deploy with --delete can never touch it. Locally it falls back to
# backend/backups/ (gitignored).
BACKUP_DIR = config('BACKUP_DIR', default='/backups' if Path('/backups').is_dir() else str(BASE_DIR / 'backups'))
# The WhatsApp sidecar's login, mounted read-only into celery_worker so
# backups can include it (encrypted archives only).
WHATSAPP_AUTH_BACKUP_DIR = config('WHATSAPP_AUTH_BACKUP_DIR', default='/whatsapp_auth')
