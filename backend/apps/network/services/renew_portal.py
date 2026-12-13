"""
Renewal portal for expired PPPoE customers -- the pieces that don't talk to
a router: which address an expired customer is parked on, the token that
signs them in, and the URL the router's web proxy redirects them to.

How it fits together (router side is MikroTikService.apply_expired_portal):

1. On expiry the customer's PPPoE secret stays ENABLED but moves to the
   `isp-expired` profile with a fixed remote-address from
   MIKROTIK_EXPIRED_SUBNET (portal_address_for). The profile puts every
   such session in the `isp_expired` address list, which the firewall only
   lets reach DNS and the portal.
2. Plain-HTTP requests from that list are redirected into the router's web
   proxy, and the proxy has one access rule per parked address that
   answers with a redirect to <portal>/renew?t=<token> -- the token names
   that customer. Phones and laptops probe a plain-HTTP URL after
   connecting, so they pop up "Sign in to network" with this page.
3. /renew trades the token for a RENEWAL PASS (RenewPortalSessionView in
   billing/views.py): a short-lived access token with scope "renew" and no
   refresh token. It is deliberately not a sign-in -- anyone on that
   customer's line sees the redirect, so it may only renew, change plan,
   use loyalty points and pay (RENEW_PASS_ENDPOINTS); every other
   endpoint refuses it (apps.customers.authentication). Anything else on
   the account still needs their password.

The token is signed and carries the secret's portal_since, so it stops
working as soon as the customer renews (portal_since is cleared) and an
older token from an earlier expiry can't be replayed.
"""
import ipaddress
from urllib.parse import urlparse

from django.conf import settings
from django.core import signing

PROFILE_NAME = 'isp-expired'
ADDRESS_LIST = 'isp_expired'
PORTAL_LIST = 'isp_portal'
COMMENT_PREFIX = 'ISP Billing - Renewal Portal'
TOKEN_SALT = 'isp.renew-portal'
# Long enough to cover a customer who stays expired for weeks; renewing (or
# being parked again) invalidates it long before that in practice.
TOKEN_MAX_AGE = 60 * 60 * 24 * 90


RENEW_SCOPE = 'renew'
RENEW_PASS_MINUTES = 60

# What a renewal pass may call: (methods, path regex). Kept to exactly what
# the renewal page uses -- anything added here is open to whoever is on an
# expired customer's line.
RENEW_PASS_ENDPOINTS = [
    ({'GET'}, r'^/api/billing/renew/summary/$'),
    ({'GET'}, r'^/api/billing/plans/$'),
    ({'GET'}, r'^/api/billing/purchase-quote/$'),
    ({'POST'}, r'^/api/billing/purchase-with-balance/$'),
    ({'POST'}, r'^/api/payments/initiate/$'),
    ({'GET'}, r'^/api/payments/status/\d+/$'),
    ({'GET', 'POST'}, r'^/api/loyalty/me/$'),
]


def renew_pass_allows(method, path):
    import re
    return any(method in methods and re.match(pattern, path) for methods, pattern in RENEW_PASS_ENDPOINTS)


def make_renew_pass(customer):
    """Access token for the renewal page only (see RENEW_PASS_ENDPOINTS)."""
    from datetime import timedelta
    from rest_framework_simplejwt.tokens import AccessToken
    token = AccessToken.for_user(customer)
    token['scope'] = RENEW_SCOPE
    token.set_exp(lifetime=timedelta(minutes=RENEW_PASS_MINUTES))
    return str(token)


def expired_network():
    return ipaddress.ip_network(settings.MIKROTIK_EXPIRED_SUBNET, strict=False)


def portal_address_for(customer_id):
    """
    The fixed address an expired customer is parked on. Derived from the
    customer id (not allocated and stored up front) so it's the same on
    every router and after a resync; .0 and .1 are skipped (network and a
    conventional gateway) as is the broadcast address.
    """
    net = expired_network()
    usable = net.num_addresses - 3
    return str(net[2 + (int(customer_id) % usable)])


def rule_comment(customer_id):
    return f'{COMMENT_PREFIX} [customer {customer_id}]'


def portal_origin(router):
    """scheme://host[:port] of the router's captive-portal URL -- the renewal
    page is served by the same web app, so the same host is already
    reachable (walled-gardened) for expired customers."""
    url = router.portal_url or settings.CAPTIVE_PORTAL_URL or ''
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ''
    return f'{parsed.scheme}://{parsed.netloc}'


def portal_hosts(router):
    host = urlparse(router.portal_url or settings.CAPTIVE_PORTAL_URL or '').hostname
    hosts = [host] if host else []
    hosts += [h for h in settings.MIKROTIK_WALLED_GARDEN_HOSTS if h not in hosts]
    return hosts


def _resolve(host):
    """IPv4 addresses `host` resolves to here, [] if it doesn't."""
    import socket
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)})
    except OSError:
        return []


def portal_entries(router):
    """
    What goes in the router's portal address list: each host name (the
    router resolves it itself) PLUS the addresses we resolve it to here.
    The names alone weren't enough: behind Cloudflare the router's own
    lookup didn't match the addresses clients were sent to, so every
    connection to the portal hit the "reset other TCP" rule and the
    renewal page showed "webpage not available". Re-resolved whenever a
    customer is parked, so a change of Cloudflare address is picked up.
    """
    entries = []
    for host in portal_hosts(router):
        entries.append(host)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            entries += [ip for ip in _resolve(host) if ip not in entries]
    return entries


def make_token(secret):
    return signing.dumps({'c': secret.customer_id, 's': secret.portal_since.isoformat()}, salt=TOKEN_SALT,
                         compress=True)


def _https_marker(origin):
    # The router's proxy can only send people to an http:// address (see
    # MikroTikService.PROXY_REDIRECT_FORMS), so a portal served over https
    # gets `s=1`: the page then reloads itself over https before using the
    # link. Not done blindly -- a LAN test portal may only speak http.
    return 's=1' if origin.startswith('https://') else ''


def renew_url(router, secret):
    origin = portal_origin(router)
    if not origin:
        return ''
    marker = _https_marker(origin)
    return f"{origin}/renew?t={make_token(secret)}" + (f'&{marker}' if marker else '')


def fallback_url(router):
    """Where the proxy sends an expired address it has no per-customer rule
    for (e.g. a rule that failed to push): the renewal page, which then asks
    the customer to sign in normally."""
    origin = portal_origin(router)
    if not origin:
        return ''
    marker = _https_marker(origin)
    return f'{origin}/renew' + (f'?{marker}' if marker else '')


def customer_for_token(token):
    """The Customer a /renew token belongs to, if it's genuine, not too old,
    and that customer is still parked on the portal with the same
    portal_since. None otherwise."""
    from apps.network.models import PPPoESecret

    try:
        data = signing.loads(token or '', salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
    except signing.BadSignature:
        return None
    secret = PPPoESecret.objects.select_related('customer').filter(
        customer_id=data.get('c'), portal_address__isnull=False, portal_since__isnull=False,
    ).first()
    if not secret or secret.portal_since.isoformat() != data.get('s'):
        return None
    return secret.customer
