"""
Which access point each Wi-Fi device is on, from polling the access points
themselves (network.AccessPoint). Used to place hotspot sales and usage at
a spot when several spots share one router port and hotspot server -- the
router can't tell them apart, the access points can.

Network calls (one per access point, in parallel) are kept apart from the
database writes so the threads never touch the ORM.
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import requests
import urllib3
from django.utils import timezone

logger = logging.getLogger(__name__)

# Polled every minute: a device missing from fewer polls than this is the
# same visit, not a new one.
SIGHTING_GAP = timedelta(minutes=3)
TIMEOUT = 6


def normalize_mac(mac):
    raw = re.sub(r'[^0-9A-Fa-f]', '', mac or '').upper()
    return ':'.join(raw[i:i + 2] for i in range(0, 12, 2)) if len(raw) == 12 else ''


class AccessPointError(Exception):
    pass


def _airos_clients(ap):
    """
    airOS 5.6/6.x (NanoStation M2 and the rest of airMAX M): sign in to the
    unit's web interface, then read /sta.cgi -- the JSON list of connected
    stations the web UI's "Stations" tab shows. The unit's certificate is
    self-signed, so it isn't verified (the login travels inside the LAN).
    """
    base = f"{'https' if ap.use_https else 'http'}://{ap.ip_address}"
    session = requests.Session()
    session.verify = False
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # self-signed on every unit
    try:
        # The first GET hands out the session cookie the login must carry.
        session.get(f'{base}/login.cgi', timeout=TIMEOUT)
        session.post(f'{base}/login.cgi', timeout=TIMEOUT, files={
            'uri': (None, '/sta.cgi'), 'username': (None, ap.username), 'password': (None, ap.password or ''),
        })
        response = session.get(f'{base}/sta.cgi', timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise AccessPointError(f'cannot reach {ap.ip_address}: {type(e).__name__}') from e
    try:
        stations = response.json()
    except ValueError:
        # Not signed in: airOS answers with its login page instead.
        raise AccessPointError('sign-in failed: check the username and password (or http/https)')
    if not isinstance(stations, list):
        raise AccessPointError('unexpected answer from /sta.cgi')
    return [m for m in (normalize_mac(s.get('mac')) for s in stations if isinstance(s, dict)) if m]


def _tplink_eap_clients(ap):
    """
    TP-Link EAP in standalone mode (EAP110-Outdoor and the other EAPs not
    managed by Omada): sign in to the web interface, then load the
    wireless client list (Status -> Clients). The firmware signs in with
    the MD5 of the password, upper-case hex; some versions take it plain,
    so both are tried. It rejects requests without a Referer from its own
    address, hence the header. MACs come back as AA-BB-CC-DD-EE-FF.
    """
    import hashlib

    base = f"{'https' if ap.use_https else 'http'}://{ap.ip_address}"
    session = requests.Session()
    session.verify = False
    session.headers.update({'Referer': f'{base}/', 'X-Requested-With': 'XMLHttpRequest'})
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    password = ap.password or ''
    tried_any = False
    for form in (hashlib.md5(password.encode()).hexdigest().upper(), password):
        try:
            session.get(f'{base}/', timeout=TIMEOUT)
            session.post(f'{base}/', data={'username': ap.username, 'password': form}, timeout=TIMEOUT)
            response = session.post(f'{base}/data/status.client.user.json', data={'operation': 'load'},
                                    timeout=TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise AccessPointError(f'cannot reach {ap.ip_address}: {type(e).__name__}') from e
        tried_any = True
        try:
            payload = response.json()
        except ValueError:
            continue  # the login page: this password form didn't sign in
        if isinstance(payload, dict) and payload.get('success') is not False and isinstance(
                payload.get('data'), list):
            return [m for m in (normalize_mac(c.get('MAC') or c.get('mac')) for c in payload['data']
                                if isinstance(c, dict)) if m]
    if tried_any:
        raise AccessPointError('sign-in failed: check the username and password (or http/https)')
    raise AccessPointError('no answer from the access point')


DRIVERS = {'airos': _airos_clients, 'tplink_eap': _tplink_eap_clients}


def fetch_clients(ap):
    """MACs connected to `ap` right now. Raises AccessPointError."""
    driver = DRIVERS.get(ap.kind)
    if driver is None:
        raise AccessPointError(f'unsupported access point type {ap.kind!r}')
    return driver(ap)


def record_poll(ap, macs, error=None, now=None):
    """Save one poll's result: sightings for `macs`, and the unit's status."""
    from apps.network.models import AccessPoint, WifiSighting

    now = now or timezone.now()
    if error:
        AccessPoint.objects.filter(pk=ap.pk).update(last_polled_at=now, last_error=str(error)[:255])
        return
    macs = set(macs)
    open_rows = {
        row.mac_address: row.pk for row in WifiSighting.objects.filter(
            access_point=ap, mac_address__in=macs, last_seen__gte=now - SIGHTING_GAP)
    }
    if open_rows:
        WifiSighting.objects.filter(pk__in=open_rows.values()).update(last_seen=now)
    WifiSighting.objects.bulk_create([
        WifiSighting(access_point=ap, mac_address=mac, first_seen=now, last_seen=now)
        for mac in macs - set(open_rows)
    ])
    AccessPoint.objects.filter(pk=ap.pk).update(last_polled_at=now, last_ok_at=now, last_error='',
                                                client_count=len(macs))


def poll(ap):
    """Poll one access point now; returns {'success', 'clients'|'error'}."""
    try:
        macs = fetch_clients(ap)
    except AccessPointError as e:
        record_poll(ap, [], error=e)
        return {'success': False, 'error': str(e)}
    record_poll(ap, macs)
    return {'success': True, 'clients': len(macs)}


def poll_all():
    from apps.network.models import AccessPoint

    aps = list(AccessPoint.objects.filter(is_active=True))
    if not aps:
        return {'polled': 0, 'failed': 0}

    def fetch(ap):
        try:
            return ap, fetch_clients(ap), None
        except AccessPointError as e:
            return ap, [], e
        except Exception as e:  # a driver bug must not stop the other units
            return ap, [], AccessPointError(f'{type(e).__name__}: {e}')

    with ThreadPoolExecutor(max_workers=min(8, len(aps))) as pool:
        results = list(pool.map(fetch, aps))
    now = timezone.now()
    failed = 0
    for ap, macs, error in results:
        record_poll(ap, macs, error=error, now=now)
        if error:
            failed += 1
            logger.warning('Access point %s (%s): %s', ap.name, ap.ip_address, error)
    return {'polled': len(aps), 'failed': failed}


def current_access_points(macs=None):
    """{mac: access_point_id} for devices seen in the last few minutes
    (the most recent unit, if a device moved)."""
    from apps.network.models import WifiSighting

    qs = WifiSighting.objects.filter(last_seen__gte=timezone.now() - SIGHTING_GAP)
    if macs is not None:
        qs = qs.filter(mac_address__in={normalize_mac(m) for m in macs} - {''})
    out = {}
    for mac, ap_id in qs.order_by('last_seen').values_list('mac_address', 'access_point_id'):
        out[mac] = ap_id
    return out


class SightingIndex:
    """Answers "which access point was this device on at time T?" for many
    (mac, time) questions with one query (see the hotspot location
    report)."""

    def __init__(self, points):
        from apps.network.models import WifiSighting

        points = [(normalize_mac(m), t) for m, t in points if normalize_mac(m) and t]
        self.by_mac = {}
        if not points:
            return
        start = min(t for _, t in points) - SIGHTING_GAP
        end = max(t for _, t in points) + SIGHTING_GAP
        for row in WifiSighting.objects.filter(
                mac_address__in={m for m, _ in points}, last_seen__gte=start, first_seen__lte=end,
        ).values('mac_address', 'access_point_id', 'first_seen', 'last_seen'):
            self.by_mac.setdefault(row['mac_address'], []).append(row)

    def access_point_at(self, mac, when):
        # Allow a poll interval either side: a phone paying the minute it
        # joined may not have been polled yet.
        best = None
        for row in self.by_mac.get(normalize_mac(mac), []):
            if row['first_seen'] - SIGHTING_GAP <= when <= row['last_seen'] + SIGHTING_GAP:
                if best is None or row['last_seen'] > best['last_seen']:
                    best = row
        return best['access_point_id'] if best else None
