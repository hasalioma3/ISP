"""
MikroTik RouterOS API Service
Handles PPPoE and Hotspot user management via MikroTik API
"""

import ipaddress
import logging
import re
from routeros_api import RouterOsApiPool
from django.conf import settings

logger = logging.getLogger('mikrotik')

DURATION_RE = re.compile(r'(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?')

# A static customer's hotspot host entry only counts as online if it passed
# traffic this recently (its idle-time); the entry itself lingers for the
# host's whole idle-timeout after the device has gone.
STATIC_ONLINE_IDLE_SECONDS = 60

# RouterOS v7 ARP neighbour states that mean the address answered recently.
# 'stale'/'failed'/'incomplete' don't, and 'permanent' (static entries)
# says nothing either way.
ARP_LIVE_STATUSES = {'reachable', 'delay', 'probe'}


def parse_duration_seconds(value):
    """Best-effort parse of RouterOS durations like '1w2d3h4m5s' (or '01:02:03')."""
    if not value:
        return 0
    if ':' in value:
        days, _, clock = value.rpartition('d')
        try:
            parts = [int(p) for p in clock.split(':')]
            seconds = int(days) * 86400 if days else 0
        except ValueError:
            return 0
        for p in parts:
            seconds = seconds * 60 + p
        return seconds
    m = DURATION_RE.fullmatch(value)
    if not m:
        return 0
    w, d, h, mi, s = (int(g) if g else 0 for g in m.groups())
    return w * 604800 + d * 86400 + h * 3600 + mi * 60 + s

# --- MONKEY PATCH FOR ROUTEROS v7 ---
# Checks for !empty response and converts to !re to prevent library crash
import routeros_api.sentence

# Save original functionality
_original_parse = routeros_api.sentence.ResponseSentence.parse

def patched_parse(cls, serialized):
    if isinstance(serialized, list):
        clean_serialized = []
        tag_value = None
        
        for item in serialized:
            if item == b'!empty':
                # Convert !empty to !re so the parser receives a valid 'Result' frame
                # This will create an empty dict {} in the results, which we must handle downstream.
                clean_serialized.append(b'!re')
                continue
            
            if item.startswith(b'.tag='):
                # Extract tag manually to bypass parser validation
                try:
                    tag_value = item.split(b'=', 1)[1]
                except:
                    pass
            else:
                clean_serialized.append(item)
                
        # Parse the clean list using original method
        try:
            parsed = _original_parse(clean_serialized)
        except IndexError:
             # If clean_serialized is empty (shouldn't happen if !empty->!re), fallback
             return _original_parse([b'!re'])

        # Inject tag back if found
        if tag_value is not None:
             # Set both attribute and the tag property usually used by the library
            if hasattr(parsed, 'attributes') and isinstance(parsed.attributes, dict):
                # Library expects keys to be bytes (it decodes them later)
                # Value should also be bytes
                try:
                    parsed.attributes[b'.tag'] = tag_value
                except:
                    pass
            
            # Critical: Update the tag property.
            parsed.tag = tag_value
            
        return parsed
        
    return _original_parse(serialized)

# Apply patch
routeros_api.sentence.ResponseSentence.parse = classmethod(patched_parse)
# --- END MONKEY PATCH ---

class _TimedApiPool(RouterOsApiPool):
    """
    routeros-api uses one socket timeout for connect, login and reads.
    Connect and log in with a short timeout so an offline router fails fast,
    then raise it for the reads that follow (large lists and exports can
    legitimately take several seconds).
    """

    def get_api(self):
        if self.connected:
            return self.api
        self.socket_timeout = settings.MIKROTIK_CONNECT_TIMEOUT
        try:
            api = super().get_api()
        finally:
            self.socket_timeout = settings.MIKROTIK_READ_TIMEOUT
        self.socket.settimeout(settings.MIKROTIK_READ_TIMEOUT)
        return api


def list_router_files(api, extra=()):
    """
    [{'id', 'name'}] for every file on the router. A plain print of
    /file also returns the CONTENTS of small files, and the hotspot
    folder holds images: the API library decodes every reply as UTF-8,
    so one PNG broke the whole read ("'utf-8' codec can't decode byte
    0x89"). So only .id and name are asked for; if a RouterOS version
    sends more anyway, the list is read as raw bytes and only the names
    decoded.
    """
    props = ('name', *extra)
    try:
        rows = api.get_resource('/file').call('print', {'.proplist': ','.join(('.id', *props))})
        return [{'id': r.get('id'), **{p: r.get(p) or '' for p in props}} for r in rows if r.get('id')]
    except UnicodeDecodeError:
        pass
    text = lambda v: v.decode('utf-8', 'replace') if isinstance(v, (bytes, bytearray)) else (v or '')
    out = []
    for row in api.get_binary_resource('/file').get():
        row = {text(k): v for k, v in row.items()}
        if row.get('id'):
            out.append({'id': text(row['id']), **{p: text(row.get(p)) for p in props}})
    return out



class MikroTikService:
    """
    MikroTik RouterOS API integration
    """
    
    def __init__(self, host=None, username=None, password=None, port=None, use_ssl=False):
        self.host = host or settings.MIKROTIK_HOST
        self.username = username or settings.MIKROTIK_USERNAME
        self.password = password or settings.MIKROTIK_PASSWORD
        self.port = port or settings.MIKROTIK_PORT
        self.use_ssl = use_ssl or settings.MIKROTIK_USE_SSL
        
    def _get_connection(self):
        """
        Get connection to MikroTik router
        """
        try:
            connection = _TimedApiPool(
                self.host,
                username=self.username,
                password=self.password,
                port=self.port,
                use_ssl=self.use_ssl,
                plaintext_login=True
            )
            return connection
        except Exception as e:
            logger.error(f"Failed to connect to MikroTik {self.host}: {str(e)}")
            raise
    
    # PPPoE Secret Management
    
    def add_pppoe_secret(self, username, password, profile, service='any', local_address='', remote_address=''):
        """
        Create the secret, or overwrite it in place if the router already
        has one by this name (e.g. left over from a previous billing system
        or added by hand) -- this system is the source of truth for its
        customers' credentials, so the new password/profile win. Address
        fields are only touched when passed, so an existing static
        remote-address on the router is kept.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ppp_secret = api.get_resource('/ppp/secret')
            params = {
                'password': password,
                'profile': profile,
                'service': service,
                **({'local-address': local_address} if local_address else {}),
                **({'remote-address': remote_address} if remote_address else {}),
            }
            existing = [s for s in ppp_secret.get(name=username) if s.get('id')]
            if existing:
                ppp_secret.set(id=existing[0]['id'], disabled='no', **params)
                logger.info(f"PPPoE secret {username} already existed on router; overwrote it")
            else:
                ppp_secret.add(name=username, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to add PPPoE secret {username}: {str(e)}")
            return {'success': False, 'error': str(e)}
    
    def update_pppoe_secret(self, username, **kwargs):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ppp_secret = api.get_resource('/ppp/secret')
            secrets = ppp_secret.get(name=username)
            if not secrets or (secrets and not secrets[0].get('id')):
                connection.disconnect()
                return {'success': False, 'error': 'Secret not found'}
            ppp_secret.set(id=secrets[0]['id'], **kwargs)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to update PPPoE secret {username}: {str(e)}")
            return {'success': False, 'error': str(e)}
    
    def disable_pppoe_secret(self, username):
        return self.update_pppoe_secret(username, disabled='yes')
    
    def disconnect_pppoe_session(self, username):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ppp_active = api.get_resource('/ppp/active')
            sessions = ppp_active.get(name=username)
            # Filter out empty results (ghost records)
            sessions = [s for s in sessions if s.get('id')]
            for session in sessions:
                ppp_active.remove(id=session['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to disconnect PPPoE session {username}: {str(e)}")
            return {'success': False, 'error': str(e)}
    
    # Hotspot User Management
    
    def add_hotspot_user(self, username, password, profile, mac_address='', limit_uptime='', limit_bytes_total=''):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_user = api.get_resource('/ip/hotspot/user')
            params = {'name': username, 'password': password, 'profile': profile}
            if mac_address: params['mac-address'] = mac_address
            if limit_uptime: params['limit-uptime'] = limit_uptime
            if limit_bytes_total: params['limit-bytes-total'] = str(limit_bytes_total)
            hotspot_user.add(**params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to add Hotspot user {username}: {str(e)}")
            return {'success': False, 'error': str(e)}
    
    def update_hotspot_user(self, username, **kwargs):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_user = api.get_resource('/ip/hotspot/user')
            users = hotspot_user.get(name=username)
            if not users or (users and not users[0].get('id')):
                connection.disconnect()
                return {'success': False, 'error': 'User not found'}
            
            # Handle potential param mapping. An empty mac-address isn't "no
            # change" to RouterOS -- it's rejected outright ("invalid value
            # of mac-address, mac address required"), so a customer with no
            # MAC on file (very common -- it's often only learned once they
            # actually connect) must have the key omitted entirely, not sent
            # as ''.
            mac_address = kwargs.pop('mac_address', None)
            if mac_address:
                kwargs['mac-address'] = mac_address

            hotspot_user.set(id=users[0]['id'], **kwargs)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to update Hotspot user {username}: {str(e)}")
            return {'success': False, 'error': str(e)}
    
    def ensure_hotspot_mac_login(self):
        """Enable MAC auto-login on every hotspot server profile in use."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            servers = [h for h in api.get_resource('/ip/hotspot').get() if h.get('id')]
            profiles = api.get_resource('/ip/hotspot/profile')
            used = {s.get('profile') for s in servers}
            for prof in [p for p in profiles.get() if p.get('id') and p.get('name') in used]:
                methods = [m for m in prof.get('login-by', '').split(',') if m]
                if 'mac' not in methods:
                    profiles.set(id=prof['id'], **{'login-by': ','.join(['mac'] + methods)})
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to enable hotspot MAC login: {str(e)}")
            return {'success': False, 'error': str(e)}

    def set_hotspot_mac_user(self, mac_address, profile, disabled=False):
        """User named after the MAC so RouterOS logs the device in automatically."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            users = api.get_resource('/ip/hotspot/user')
            mac = mac_address.upper()
            existing = [u for u in users.get(name=mac) if u.get('id')]
            flag = 'yes' if disabled else 'no'
            if existing:
                users.set(id=existing[0]['id'], profile=profile, disabled=flag)
            else:
                users.add(**{'name': mac, 'profile': profile, 'mac-address': mac,
                             'disabled': flag, 'comment': 'ISP Billing - roaming MAC login'})
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to set hotspot MAC user {mac_address}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def reset_unauthorized_hotspot_host(self, mac_address):
        """Drop a stale unauthorized host entry so RouterOS retries MAC login."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hosts = api.get_resource('/ip/hotspot/host')
            for h in hosts.get(**{'mac-address': mac_address.upper()}):
                if h.get('id') and h.get('authorized') in ('false', 'no', False):
                    hosts.remove(id=h['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to reset hotspot host {mac_address}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def disable_hotspot_user(self, username):
        return self.update_hotspot_user(username, disabled='yes')
    
    def disconnect_hotspot_session(self, username):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_active = api.get_resource('/ip/hotspot/active')
            sessions = hotspot_active.get(user=username)
            logger.info(f"Disconnect Hotspot: Found {len(sessions)} sessions for {username}")
            # Filter out empty results
            sessions = [s for s in sessions if s.get('id')]
            for session in sessions:
                logger.info(f"Removing Hotspot session: {session['id']}")
                hotspot_active.remove(id=session['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to disconnect Hotspot session {username}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def remove_hotspot_cookie(self, username):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_cookie = api.get_resource('/ip/hotspot/cookie')
            cookies = hotspot_cookie.get(user=username)
            logger.info(f"Suspend Cookie: Found {len(cookies)} cookies for {username}")
            # Filter out empty results
            cookies = [c for c in cookies if c.get('id')]
            for cookie in cookies:
                hotspot_cookie.remove(id=cookie['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to remove Hotspot cookie {username}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def disconnect_hotspot_by_mac(self, mac_address):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_active = api.get_resource('/ip/hotspot/active')
            sessions = hotspot_active.get(**{'mac-address': mac_address})
            # Filter out empty results
            sessions = [s for s in sessions if s.get('id')]
            for session in sessions:
                hotspot_active.remove(id=session['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to disconnect Hotspot session for MAC {mac_address}: {str(e)}")
            return {'success': False, 'error': str(e)}

    # Profile Management
    
    def add_pppoe_profile(self, name, rate_limit=None, remote_address=None, local_address=None, on_up=None, on_down=None):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ppp_profile = api.get_resource('/ppp/profile')
            params = {'dns-server': '8.8.8.8,8.8.4.4'}
            if rate_limit: params['rate-limit'] = rate_limit
            if remote_address: params['remote-address'] = remote_address
            if local_address: params['local-address'] = local_address
            if on_up: params['on-up'] = on_up
            if on_down: params['on-down'] = on_down
            existing = ppp_profile.get(name=name)
            existing = [p for p in existing if p.get('id')]
            if existing:
                ppp_profile.set(id=existing[0]['id'], **params)
            else:
                ppp_profile.add(name=name, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def update_pppoe_profile(self, name, rate_limit=None, remote_address=None, local_address=None, on_up=None, on_down=None):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ppp_profile = api.get_resource('/ppp/profile')
            profiles = ppp_profile.get()
            profile = next((p for p in profiles if p.get('name') == name), None)
            if not profile:
                connection.disconnect()
                return {'success': False, 'error': 'Profile not found'}
            params = {}
            if rate_limit: params['rate-limit'] = rate_limit
            if remote_address: params['remote-address'] = remote_address
            if local_address: params['local-address'] = local_address
            if on_up: params['on-up'] = on_up
            if on_down: params['on-down'] = on_down
            if params: ppp_profile.set(id=profile['id'], **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_hotspot_profile(self, name, rate_limit=None):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_profile = api.get_resource('/ip/hotspot/user/profile')
            params = {'shared-users': '1'}
            if rate_limit: params['rate-limit'] = rate_limit
            existing = hotspot_profile.get(name=name)
            existing = [p for p in existing if p.get('id')]
            if existing:
                hotspot_profile.set(id=existing[0]['id'], **params)
            else:
                hotspot_profile.add(name=name, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def update_hotspot_profile(self, name, rate_limit=None):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_profile = api.get_resource('/ip/hotspot/user/profile')
            profiles = hotspot_profile.get()
            profile = next((p for p in profiles if p.get('name') == name), None)
            if not profile:
                connection.disconnect()
                return {'success': False, 'error': 'Profile not found'}
            params = {}
            if rate_limit: params['rate-limit'] = rate_limit
            if params: hotspot_profile.set(id=profile['id'], **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    @staticmethod
    def _parse_rate_pair(value):
        """'5M/10M' or '5000000/10000000' -> (rx, tx) in bps, else None."""
        if not value:
            return None
        parts = value.split()[0].split('/')
        if len(parts) != 2:
            return None
        units = {'k': 1_000, 'M': 1_000_000, 'G': 1_000_000_000}
        try:
            return tuple(
                int(float(p[:-1]) * units[p[-1]]) if p and p[-1] in units else int(p)
                for p in parts
            )
        except ValueError:
            return None

    def refresh_hotspot_sessions(self):
        """
        RouterOS builds a session's queue at login and never updates it, so a
        changed profile rate only applies after reconnecting. Disconnect only
        the sessions whose running queue differs from their profile's rate.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            profiles = {p.get('name'): p.get('rate-limit') for p in api.get_resource('/ip/hotspot/user/profile').get()}
            users = {u.get('name'): u.get('profile') for u in api.get_resource('/ip/hotspot/user').get() if u.get('id')}
            queues = {q.get('name'): q.get('max-limit') for q in api.get_resource('/queue/simple').get()}
            active = api.get_resource('/ip/hotspot/active')

            refreshed = []
            for session in [s for s in active.get() if s.get('id')]:
                user = session.get('user')
                expected = self._parse_rate_pair(profiles.get(users.get(user)))
                actual = self._parse_rate_pair(queues.get(f'<hotspot-{user}>'))
                if expected and actual and expected != actual:
                    active.remove(id=session['id'])
                    refreshed.append(user)
            connection.disconnect()
            return {'success': True, 'refreshed': refreshed}
        except Exception as e:
            logger.error(f"Failed to refresh hotspot sessions: {str(e)}")
            return {'success': False, 'error': str(e)}

    def get_hotspot_servers(self):
        """Read-only: the router's hotspot servers (name, interface), for
        naming hotspot spots (see network.HotspotLocation)."""
        try:
            connection = self._get_connection()
            rows = [r for r in connection.get_api().get_resource('/ip/hotspot').get() if r.get('id')]
            connection.disconnect()
            return {'success': True, 'servers': [
                {'name': r.get('name') or '', 'interface': r.get('interface') or '',
                 'disabled': str(r.get('disabled', 'false')).lower() in ('true', 'yes')}
                for r in rows
            ]}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def refresh_pppoe_sessions(self, profile_names):
        """
        PPPoE twin of refresh_hotspot_sessions: a session's dynamic queue
        (<pppoe-user>) is built from its profile's rate-limit when it
        connects and never updated, so editing a plan's speed -- its own,
        its FUP or its daily-FUP speed -- left everyone already connected
        on the old one until they happened to redial. Drops only sessions
        whose secret is on one of `profile_names` (this plan's profiles,
        so editing one plan never kicks another plan's customers) AND whose
        running queue differs from that profile's rate; the client redials
        within seconds onto the new speed. Sessions with no queue (profile
        without a rate-limit) are left alone.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            wanted = set(profile_names)
            profiles = {p.get('name'): p.get('rate-limit') for p in api.get_resource('/ppp/profile').get()
                        if p.get('name') in wanted}
            secrets = {s.get('name'): s.get('profile') for s in api.get_resource('/ppp/secret').get()
                       if s.get('id') and s.get('profile') in profiles}
            queues = {q.get('name'): q.get('max-limit') for q in api.get_resource('/queue/simple').get()}
            active = api.get_resource('/ppp/active')

            refreshed = []
            for session in [s for s in active.get() if s.get('id')]:
                user = session.get('name')
                if user not in secrets:
                    continue
                expected = self._parse_rate_pair(profiles.get(secrets[user]))
                actual = self._parse_rate_pair(queues.get(f'<pppoe-{user}>'))
                if expected and actual and expected != actual:
                    active.remove(id=session['id'])
                    refreshed.append(user)
            connection.disconnect()
            return {'success': True, 'refreshed': refreshed}
        except Exception as e:
            logger.error(f"Failed to refresh PPPoE sessions: {str(e)}")
            return {'success': False, 'error': str(e)}

    # Simple Queue Management (Static IP customers -- no PPPoE/Hotspot auth,
    # just a bandwidth cap tied to their fixed address)

    def add_simple_queue(self, name, target, max_limit, comment=''):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            queue = api.get_resource('/queue/simple')
            existing = queue.get(name=name)
            existing = [q for q in existing if q.get('id')]
            params = {'target': target, 'max-limit': max_limit, 'disabled': 'no', 'comment': comment}
            if existing:
                queue.set(id=existing[0]['id'], **params)
            else:
                queue.add(name=name, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to add simple queue {name}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def disable_simple_queue(self, name):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            queue = api.get_resource('/queue/simple')
            existing = [q for q in queue.get(name=name) if q.get('id')]
            if existing:
                queue.set(id=existing[0]['id'], disabled='yes')
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to disable simple queue {name}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def remove_simple_queue(self, name):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            queue = api.get_resource('/queue/simple')
            for q in [q for q in queue.get(name=name) if q.get('id')]:
                queue.remove(id=q['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to remove simple queue {name}: {str(e)}")
            return {'success': False, 'error': str(e)}

    # Hotspot IP bindings: a static customer isn't authenticated, so without a
    # bypassed binding the hotspot on the same bridge blocks their traffic.

    def add_ip_binding_bypass(self, address, comment):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            bindings = api.get_resource('/ip/hotspot/ip-binding')
            existing = [b for b in bindings.get() if b.get('id') and b.get('comment') == comment]
            params = {'address': address, 'type': 'bypassed', 'disabled': 'no', 'comment': comment}
            if existing:
                bindings.set(id=existing[0]['id'], **params)
            else:
                bindings.add(**params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to add IP binding {comment}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def remove_ip_binding(self, comment):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            bindings = api.get_resource('/ip/hotspot/ip-binding')
            for b in [b for b in bindings.get() if b.get('id') and b.get('comment') == comment]:
                bindings.remove(id=b['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to remove IP binding {comment}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def get_static_sessions(self, targets):
        """
        Static IP customers have no login session, so one is reported for
        every target that has a simple queue or is visible on the router,
        with 'online' set only on live evidence: traffic on its queue right
        now, a hotspot host entry that's been active within
        STATIC_ONLINE_IDLE_SECONDS, or (RouterOS v7) a reachable ARP entry.
        Mere presence in either table isn't enough -- hotspot hosts linger
        until their idle-timeout, and static/DHCP-added ARP entries never
        expire at all, which is how long-gone devices stayed "online".
        targets: [{'username': ..., 'ip': ...}]. Byte counters come from the
        customer's simple queue ('bytes' is upload/download for the target)
        and are cumulative over the queue's lifetime, not per session.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            seen = {}
            for host in api.get_resource('/ip/hotspot/host').get():
                if not host.get('address'):
                    continue
                idle = host.get('idle-time')
                active = idle is not None and parse_duration_seconds(idle) <= STATIC_ONLINE_IDLE_SECONDS
                seen[host['address']] = {'mac': host.get('mac-address'), 'uptime': host.get('uptime'), 'active': active}
            for entry in api.get_resource('/ip/arp').get():
                if not entry.get('address') or entry.get('complete') == 'false' or entry.get('invalid') == 'true':
                    continue
                # v7 exposes neighbour state; v6 doesn't, so there only a
                # dynamic entry (which ages out on its own) counts as live.
                status = entry.get('status')
                active = status in ARP_LIVE_STATUSES if status else entry.get('dynamic') == 'true'
                info = seen.setdefault(entry['address'], {'mac': entry.get('mac-address'), 'uptime': None, 'active': False})
                info['active'] = info['active'] or active
            queues = {q.get('name'): q for q in api.get_resource('/queue/simple').get()}

            sessions = []
            for target in targets:
                info = seen.get(target['ip'])
                queue = queues.get(target['username'])
                if not info and not queue:
                    continue
                up, down = self._parse_rate_pair((queue or {}).get('bytes')) or (0, 0)
                rate = self._parse_rate_pair((queue or {}).get('rate')) or (0, 0)
                sessions.append({
                    'service_type': 'static',
                    'session_id': f"static-{target['username']}",
                    'username': target['username'],
                    'address': target['ip'],
                    'mac_address': (info or {}).get('mac'),
                    'uptime': (info or {}).get('uptime'),
                    'upload_bytes': up,
                    'download_bytes': down,
                    'online': bool(any(rate) or (info and info['active'])),
                })
            connection.disconnect()
            return {'success': True, 'sessions': sessions}
        except Exception as e:
            logger.error(f"Failed to read static sessions: {str(e)}")
            return {'success': False, 'error': str(e)}

    # Address List Management

    def add_to_address_list(self, list_name, address, comment=''):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            address_list = api.get_resource('/ip/firewall/address-list')
            address_list.add(list=list_name, address=address, comment=comment)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def remove_from_address_list(self, list_name, address):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            address_list = api.get_resource('/ip/firewall/address-list')
            entries = address_list.get(list=list_name, address=address)
            # Filter out empty results
            entries = [e for e in entries if e.get('id')]
            for entry in entries:
                address_list.remove(id=entry['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # Walled Garden Management

    def add_walled_garden_ip(self, dst_address, comment='', action='accept'):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            walled_garden = api.get_resource('/ip/hotspot/walled-garden/ip')
            # Check if exists
            params = {'dst-address': dst_address, 'action': action}
            existing = walled_garden.get(**params)
            # Check if truly exists (ignore ghost records)
            exists = existing and existing[0].get('id')
            if not exists:
                params['comment'] = comment
                walled_garden.add(**params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def remove_walled_garden_ip(self, dst_address):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            walled_garden = api.get_resource('/ip/hotspot/walled-garden/ip')
            entries = walled_garden.get(**{'dst-address': dst_address})
            # Filter out empty results
            entries = [e for e in entries if e.get('id')]
            for entry in entries:
                walled_garden.remove(id=entry['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_walled_garden_host(self, dst_host, comment=''):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            walled_garden = api.get_resource('/ip/hotspot/walled-garden')
            # Entries of ours with a path or scheme in dst-host (e.g.
            # 'portal.example.net/portal') never match anything -- RouterOS
            # compares dst-host to the bare host name -- so they only hide
            # the fact that the portal isn't actually allowed. Only rows with
            # our comment are touched, never an admin's own.
            if comment:
                for row in [r for r in walled_garden.get(comment=comment) if r.get('id')]:
                    if '/' in (row.get('dst-host') or ''):
                        walled_garden.remove(id=row['id'])
            params = {'dst-host': dst_host}
            existing = walled_garden.get(**params)
            # Check if truly exists
            exists = existing and existing[0].get('id')
            if not exists:
                params['comment'] = comment
                walled_garden.add(**params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_dns_static(self, name, address, comment=''):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            dns_static = api.get_resource('/ip/dns/static')
            params = {'name': name, 'address': address}
            existing = dns_static.get(**params)
            # Check if truly exists
            exists = existing and existing[0].get('id')
            if not exists:
                params['comment'] = comment
                dns_static.add(**params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # Router Provisioning (bootstrap a fresh router to serve Hotspot/PPPoE)

    def add_ip_pool(self, name, ranges):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            pool = api.get_resource('/ip/pool')
            existing = pool.get(name=name)
            existing = [p for p in existing if p.get('id')]
            if existing:
                pool.set(id=existing[0]['id'], ranges=ranges)
            else:
                pool.add(name=name, ranges=ranges)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_interface_address(self, address, interface, comment=''):
        """address is CIDR form e.g. '10.5.50.1/24'. With a comment, an
        earlier address of ours (same comment) on the interface is changed
        rather than kept beside the new one: a router moved to a bigger
        hotspot network (10.5.50.1/24 -> 10.5.48.1/22) otherwise had both,
        overlapping."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ip_address = api.get_resource('/ip/address')
            # Ours on another interface is a leftover from an earlier
            # provision on a different port (seen: the hotspot gateway on
            # ether1 as /23 *and* on hotspot_bridge as /24). It answers ARP
            # for the gateway on the uplink LAN, sends part of the range out
            # the WAN, and made the management VLAN take it for the LAN.
            # One address per comment is the rule, so it goes.
            if comment:
                for stray in ip_address.get(comment=comment):
                    if stray.get('id') and stray.get('interface') != interface:
                        ip_address.remove(id=stray['id'])
            existing = ip_address.get(interface=interface)
            existing = [a for a in existing if a.get('id')]
            if any(a.get('address') == address for a in existing):
                connection.disconnect()
                return {'success': True}
            ours = [a for a in existing if comment and a.get('comment') == comment]
            if ours:
                ip_address.set(id=ours[0]['id'], address=address)
                for extra in ours[1:]:
                    ip_address.remove(id=extra['id'])
                connection.disconnect()
                return {'success': True}
            same_ip = [a for a in existing if a.get('address', '').split('/')[0] == address.split('/')[0]]
            if same_ip:
                ip_address.set(id=same_ip[0]['id'], address=address)
                connection.disconnect()
                return {'success': True}
            ip_address.add(address=address, interface=interface, comment=comment)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_dhcp_server(self, name, interface, pool_name, lease_time='1h'):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            dhcp = api.get_resource('/ip/dhcp-server')
            existing = dhcp.get(interface=interface)
            existing = [d for d in existing if d.get('id')]
            if existing:
                dhcp.set(id=existing[0]['id'], name=name, **{'address-pool': pool_name, 'lease-time': lease_time, 'disabled': 'no'})
            else:
                dhcp.add(name=name, interface=interface, **{'address-pool': pool_name, 'lease-time': lease_time, 'disabled': 'no'})
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def get_interface_address(self, interface):
        """Read-only: this router's own current CIDR address on `interface`
        (e.g. '192.168.1.50/24'), or None if it has none (DHCP not yet
        bound, or a static interface with nothing configured)."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            ip_address = api.get_resource('/ip/address')
            entries = [a for a in ip_address.get(interface=interface) if a.get('id')]
            connection.disconnect()
            return {'success': True, 'address': entries[0]['address'] if entries else None}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_dhcp_network(self, subnet, gateway, dns_servers=''):
        """subnet is CIDR form e.g. '10.5.50.0/24'."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            dhcp_network = api.get_resource('/ip/dhcp-server/network')
            existing = dhcp_network.get(address=subnet)
            existing = [n for n in existing if n.get('id')]
            params = {'gateway': gateway}
            if dns_servers:
                params['dns-server'] = dns_servers
            if existing:
                dhcp_network.set(id=existing[0]['id'], **params)
            else:
                dhcp_network.add(address=subnet, **params)
            # Entries for a network this one now covers (or that covers it)
            # are a previous size of it: leases there would get the old
            # gateway. E.g. 10.5.50.0/24 once the hotspot is 10.5.48.0/22.
            import ipaddress
            new = ipaddress.ip_network(subnet, strict=False)
            for row in [n for n in dhcp_network.get() if n.get('id')]:
                try:
                    other = ipaddress.ip_network(row.get('address') or '', strict=False)
                except ValueError:
                    continue
                if other != new and other.overlaps(new):
                    dhcp_network.remove(id=row['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_hotspot_server_profile(self, name, hotspot_address, dns_name='', login_by='http-pap,cookie', html_directory='hotspot'):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hs_profile = api.get_resource('/ip/hotspot/profile')
            existing = hs_profile.get(name=name)
            existing = [p for p in existing if p.get('id')]
            params = {'hotspot-address': hotspot_address, 'login-by': login_by, 'html-directory': html_directory}
            if dns_name:
                params['dns-name'] = dns_name
            if existing:
                hs_profile.set(id=existing[0]['id'], **params)
            else:
                hs_profile.add(name=name, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_hotspot_server(self, name, interface, pool_name, profile_name):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            hotspot_server = api.get_resource('/ip/hotspot')
            existing = hotspot_server.get(interface=interface)
            existing = [h for h in existing if h.get('id')]
            params = {'address-pool': pool_name, 'profile': profile_name, 'disabled': 'no'}
            if existing:
                hotspot_server.set(id=existing[0]['id'], name=name, **params)
            else:
                hotspot_server.add(name=name, interface=interface, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_pppoe_server(self, service_name, interface, default_profile='default', one_session_per_host=True):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            pppoe_server = api.get_resource('/interface/pppoe-server/server')
            existing = pppoe_server.get(interface=interface)
            existing = [s for s in existing if s.get('id')]
            params = {
                'service-name': service_name,
                'default-profile': default_profile,
                'one-session-per-host': 'yes' if one_session_per_host else 'no',
                'disabled': 'no',
            }
            if existing:
                pppoe_server.set(id=existing[0]['id'], **params)
            else:
                pppoe_server.add(interface=interface, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def add_bridge(self, name):
        """
        fast-forward is explicitly disabled -- RouterOS defaults a new
        bridge to fast-forward=yes, which routes eligible bridged traffic
        around the normal CPU forwarding path and, with it, around Simple
        Queue rate-limiting entirely. Since the PPPoE server is bound to
        this same bridge, that silently let PPPoE customers run uncapped
        despite a correctly-configured profile rate-limit. Applied
        idempotently (also corrects an already-existing bridge that
        predates this fix), not just at creation.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            bridge = api.get_resource('/interface/bridge')
            existing = bridge.get(name=name)
            existing = [b for b in existing if b.get('id')]
            if existing:
                bridge.set(id=existing[0]['id'], **{'fast-forward': 'no'})
            else:
                bridge.add(name=name, **{'fast-forward': 'no'})
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def set_bridge_port(self, interface, bridge, comment=None):
        """
        Enslave `interface` to `bridge`, moving it off whatever bridge it
        currently belongs to (if any). Idempotent. `comment` replaces the
        port's comment -- a port moved off another bridge otherwise keeps
        that bridge's (Provision's hotspot ports came out labelled
        "Management (port)" after a factory reset).
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            bridge_port = api.get_resource('/interface/bridge/port')
            existing = bridge_port.get(interface=interface)
            existing = [p for p in existing if p.get('id')]
            extra = {'comment': comment} if comment is not None else {}
            if existing:
                changes = {}
                if existing[0].get('bridge') != bridge:
                    changes['bridge'] = bridge
                if comment is not None and (existing[0].get('comment') or '') != comment:
                    changes['comment'] = comment
                if changes:
                    bridge_port.set(id=existing[0]['id'], **changes)
            else:
                bridge_port.add(interface=interface, bridge=bridge, **extra)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def upload_file(self, path, contents):
        """
        Write a text file to the router's flash storage (e.g. a Hotspot
        login.html). RouterOS's API `set contents=` *appends* rather than
        overwrites, so an existing file is removed and re-added fresh each
        time to keep this idempotent.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            file_resource = api.get_resource('/file')
            existing = file_resource.get(name=path)
            existing = [f for f in existing if f.get('id')]
            for f in existing:
                file_resource.remove(id=f['id'])
            file_resource.add(name=path, contents=contents)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def configure_hotspot_login_page(self, profile_name, contents):
        """Place login.html in the router's active storage layout and point
        the Hotspot profile at that same directory."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            file_resource = api.get_resource('/file')
            flash_entries = file_resource.get(name='flash')
            has_flash = any(entry.get('id') for entry in flash_entries)
            html_directory = 'flash/hotspot' if has_flash else 'hotspot'
            path = f'{html_directory}/login.html'

            profiles = api.get_resource('/ip/hotspot/profile')
            profile_rows = [p for p in profiles.get(name=profile_name) if p.get('id')]
            if not profile_rows:
                connection.disconnect()
                return {'success': False, 'error': f'Hotspot profile {profile_name!r} was not found'}
            profiles.set(id=profile_rows[0]['id'], **{'html-directory': html_directory})

            for entry in file_resource.get(name=path):
                if entry.get('id'):
                    file_resource.remove(id=entry['id'])
            file_resource.add(name=path, contents=contents)
            uploaded = [f for f in file_resource.get(name=path) if f.get('id')]
            if not uploaded:
                connection.disconnect()
                return {'success': False, 'error': f'Router did not report the uploaded file {path!r}'}

            connection.disconnect()
            return {'success': True, 'path': path, 'html_directory': html_directory}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def list_interfaces(self):
        """Read-only: real interface names on this router, for picking the
        correct MIKROTIK_PROVISION_INTERFACE value before provisioning."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            interfaces = api.get_resource('/interface').get()
            interfaces = [
                {'name': i.get('name'), 'type': i.get('type'), 'running': i.get('running') == 'true', 'disabled': i.get('disabled') == 'true'}
                for i in interfaces if i.get('name')
            ]
            connection.disconnect()
            return {'success': True, 'interfaces': interfaces}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def get_system_health(self):
        """
        Read-only: CPU load, memory/disk usage, and uptime from
        /system/resource, plus cumulative rx/tx byte counters on
        settings.MIKROTIK_WAN_INTERFACE -- RouterOS only exposes running
        totals here, not a rate, so the caller derives live throughput by
        diffing two polls a few seconds apart (same approach as
        get_active_sessions' PPPoE byte counters).
        """
        try:
            from django.conf import settings

            connection = self._get_connection()
            api = connection.get_api()

            resource = api.get_resource('/system/resource').get()
            res = resource[0] if resource else {}

            total_memory = int(res.get('total-memory', 0) or 0)
            free_memory = int(res.get('free-memory', 0) or 0)
            total_hdd = int(res.get('total-hdd-space', 0) or 0)
            free_hdd = int(res.get('free-hdd-space', 0) or 0)

            wan_rx, wan_tx = 0, 0
            wan_iface = settings.MIKROTIK_WAN_INTERFACE
            wan_interfaces = api.get_resource('/interface').get(name=wan_iface)
            if wan_interfaces:
                wan_rx = int(wan_interfaces[0].get('rx-byte', 0) or 0)
                wan_tx = int(wan_interfaces[0].get('tx-byte', 0) or 0)

            connection.disconnect()
            return {
                'success': True,
                'cpu_load': int(res.get('cpu-load', 0) or 0),
                'memory_used_pct': round((1 - free_memory / total_memory) * 100, 1) if total_memory else None,
                'disk_used_pct': round((1 - free_hdd / total_hdd) * 100, 1) if total_hdd else None,
                'uptime': res.get('uptime'),
                'board_name': res.get('board-name'),
                'version': res.get('version'),
                'wan_interface': wan_iface,
                'wan_rx_bytes': wan_rx,
                'wan_tx_bytes': wan_tx,
            }
        except Exception as e:
            logger.error(f"Failed to get system health: {str(e)}")
            return {'success': False, 'error': str(e)}

    def get_active_sessions(self):
        """
        Read-only: currently connected Hotspot + PPPoE users with live byte
        counters, for usage tracking and dashboard online-user counts.

        Hotspot sessions report bytes-in/out directly on /ip/hotspot/active.
        PPPoE sessions don't -- RouterOS exposes those on the dynamic
        "<pppoe-USERNAME>" interface it creates while the session is up, so
        we cross-reference /interface for rx-byte/tx-byte per username.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()

            hotspot_active = [
                s for s in api.get_resource('/ip/hotspot/active').get() if s.get('id')
            ]
            sessions = [
                {
                    'service_type': 'hotspot',
                    'session_id': s.get('id'),
                    'username': s.get('user'),
                    'address': s.get('address'),
                    'mac_address': s.get('mac-address'),
                    'hotspot_server': s.get('server') or '',
                    'uptime': s.get('uptime'),
                    'upload_bytes': int(s.get('bytes-in', 0) or 0),
                    'download_bytes': int(s.get('bytes-out', 0) or 0),
                }
                for s in hotspot_active
            ]

            ppp_active = [
                s for s in api.get_resource('/ppp/active').get() if s.get('id')
            ]
            if ppp_active:
                interfaces = api.get_resource('/interface').get()
                iface_bytes = {}
                for i in interfaces:
                    name = i.get('name', '')
                    if name.startswith('<pppoe-') and name.endswith('>'):
                        iface_bytes[name[len('<pppoe-'):-1]] = (
                            int(i.get('rx-byte', 0) or 0), int(i.get('tx-byte', 0) or 0)
                        )
                for s in ppp_active:
                    username = s.get('name')
                    rx, tx = iface_bytes.get(username, (0, 0))
                    sessions.append({
                        'service_type': 'pppoe',
                        'session_id': s.get('id'),
                        'username': username,
                        'address': s.get('address'),
                        'mac_address': s.get('caller-id'),
                        'uptime': s.get('uptime'),
                        'upload_bytes': rx,
                        'download_bytes': tx,
                    })

            connection.disconnect()
            return {'success': True, 'sessions': sessions}
        except Exception as e:
            logger.error(f"Failed to get active sessions: {str(e)}")
            return {'success': False, 'error': str(e)}

    def get_provisioning_snapshot(self, interface, pool_names, profile_names, bridge_ports=None):
        """
        Read the current state of every resource `provision_router` is about
        to touch, so there's a record of what existed beforehand. Read-only.

        bridge_ports, if given, records which bridge (if any) each of those
        physical ports currently belongs to -- provisioning moves them onto
        the new hotspot/PPPoE bridge, so this is what you'd restore to undo
        that move manually.
        """
        snapshot = {}
        try:
            connection = self._get_connection()
            api = connection.get_api()

            def clean(resource, **filters):
                items = resource.get(**filters) if filters else resource.get()
                return [i for i in items if i.get('id')]

            snapshot['bridges'] = clean(api.get_resource('/interface/bridge'))
            if bridge_ports:
                all_ports = clean(api.get_resource('/interface/bridge/port'))
                snapshot['bridge_ports'] = [p for p in all_ports if p.get('interface') in bridge_ports]
            snapshot['ip_addresses'] = clean(api.get_resource('/ip/address'), interface=interface)
            snapshot['dhcp_servers'] = clean(api.get_resource('/ip/dhcp-server'), interface=interface)
            snapshot['dhcp_networks'] = clean(api.get_resource('/ip/dhcp-server/network'))
            snapshot['hotspot_servers'] = clean(api.get_resource('/ip/hotspot'), interface=interface)
            snapshot['pppoe_servers'] = clean(api.get_resource('/interface/pppoe-server/server'), interface=interface)
            snapshot['ip_pools'] = [
                p for p in clean(api.get_resource('/ip/pool')) if p.get('name') in pool_names
            ]
            snapshot['hotspot_profiles'] = [
                p for p in clean(api.get_resource('/ip/hotspot/profile')) if p.get('name') in profile_names
            ]
            snapshot['hotspot_user_profiles'] = [
                p for p in clean(api.get_resource('/ip/hotspot/user/profile')) if p.get('name') in profile_names
            ]
            snapshot['ppp_profiles'] = [
                p for p in clean(api.get_resource('/ppp/profile')) if p.get('name') in profile_names
            ]
            snapshot['nat_rules'] = clean(api.get_resource('/ip/firewall/nat'), chain='srcnat')
            snapshot['hotspot_login_html'] = clean(api.get_resource('/file'), name='hotspot/login.html')

            connection.disconnect()
            return {'success': True, 'snapshot': snapshot}
        except Exception as e:
            logger.error(f"Failed to snapshot router before provisioning: {str(e)}")
            return {'success': False, 'error': str(e)}

    def add_nat_masquerade(self, src_address, comment=''):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            nat = api.get_resource('/ip/firewall/nat')
            params = {'chain': 'srcnat', 'src-address': src_address, 'action': 'masquerade'}
            existing = nat.get(**params)
            existing = [n for n in existing if n.get('id')]
            ours = [n for n in nat.get() if n.get('id') and comment and n.get('comment') == comment
                    and n.get('src-address') != src_address]
            if existing:
                for stale in ours:  # our rule for a previous size of the network
                    nat.remove(id=stale['id'])
            elif ours:
                nat.set(id=ours[0]['id'], **{'src-address': src_address})
                for stale in ours[1:]:
                    nat.remove(id=stale['id'])
            else:
                nat.add(comment=comment, **params)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def disable_fasttrack(self):
        """
        Disable any `forward` chain `fasttrack-connection` firewall rule --
        RouterOS's own quick-setup wizard adds one by default on virtually
        every router (usually commented "defconf: fasttrack"), and it
        explicitly bypasses simple queues (and mangle) for the bulk of a
        connection's traffic after the first few packets. Combined with
        bridge fast-forward (see add_bridge), this is how a customer can
        blow straight through their plan's rate-limit despite the profile
        being configured correctly -- the queue only ever sees a trickle
        before fasttrack routes the rest of the connection around it.
        Matched by chain+action, not the comment text, since a router set
        up differently from the default wizard may have retitled or
        recreated the rule.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            filter_rules = api.get_resource('/ip/firewall/filter')
            rules = filter_rules.get(chain='forward', action='fasttrack-connection')
            rules = [r for r in rules if r.get('id')]
            for rule in rules:
                if rule.get('disabled') != 'true':
                    filter_rules.set(id=rule['id'], disabled='yes')
            connection.disconnect()
            return {'success': True, 'disabled_count': len(rules)}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def allow_management_access(self, interface, src_address, comment_prefix, tag=''):
        """
        Adds Winbox (8291) + SSH (22) input-chain accept rules scoped to
        `src_address`, placed above the firewall's existing rules -- a
        typical default config has a catch-all drop later in the input
        chain that would otherwise shadow these. Both rules share
        `comment_prefix` so revoke_management_access can find and remove
        exactly these two later, not anything else an admin added by hand.

        RouterOS's `place-before` add-time directive takes an existing
        rule's own ID, not a numeric position -- so this reads the
        current first rule in the list (if any) and places before that,
        rather than passing a bare index.

        `interface=None` omits the in-interface match (for LAN/VPN source
        subnets that can arrive on any interface); `tag` keeps each source's
        rules distinct so several can coexist under the same prefix.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            filter_rules = api.get_resource('/ip/firewall/filter')

            all_rules = [r for r in filter_rules.get() if r.get('id')]
            first_rule_id = all_rules[0]['id'] if all_rules else None

            for port, label in [(8291, 'Winbox'), (22, 'SSH')]:
                comment = f'{comment_prefix}{tag} ({label})'
                rule_fields = {
                    'src-address': src_address,
                    'protocol': 'tcp', 'dst-port': str(port), 'action': 'accept',
                }
                if interface:
                    rule_fields['in-interface'] = interface
                existing = [r for r in filter_rules.get(comment=comment) if r.get('id')]
                if existing:
                    filter_rules.set(id=existing[0]['id'], disabled='no', **rule_fields)
                else:
                    add_kwargs = {'chain': 'input', 'comment': comment, **rule_fields}
                    if first_rule_id:
                        add_kwargs['place-before'] = first_rule_id
                    filter_rules.add(**add_kwargs)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def ensure_service_access(self, services, addresses):
        """
        Checks /ip/service entries (winbox, ssh, ...) and fixes what would
        block `addresses` even with a firewall accept rule: a disabled
        service is enabled, and an existing address allow-list gets the
        missing entries appended (an empty list already means "any" and is
        left alone). Returns a human-readable list of what was found/changed.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            svc_resource = api.get_resource('/ip/service')
            report = []
            for name in services:
                entries = [e for e in svc_resource.get(name=name) if e.get('id')]
                if not entries:
                    report.append(f'{name}: service not found')
                    continue
                entry = entries[0]
                changes = {}
                if entry.get('disabled') == 'true':
                    changes['disabled'] = 'no'
                current = [a for a in (entry.get('address') or '').split(',') if a]
                missing = [a for a in addresses if a not in current]
                if current and missing:
                    changes['address'] = ','.join(current + missing)
                if changes:
                    svc_resource.set(id=entry['id'], **changes)
                    parts = []
                    if 'disabled' in changes:
                        parts.append('was disabled, enabled')
                    if 'address' in changes:
                        parts.append(f"allow-list extended with {', '.join(missing)}")
                    report.append(f"{name}: {'; '.join(parts)}")
                else:
                    report.append(f'{name}: OK')
            connection.disconnect()
            return {'success': True, 'report': report}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def ensure_forward_accept(self, src_address, out_interface_not, comment):
        """Accept forwarded traffic from `src_address` to anything except
        `out_interface_not` (the WAN), so LAN/VPN hosts can reach devices
        behind this router (e.g. radios on a management subnet)."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            filter_rules = api.get_resource('/ip/firewall/filter')
            all_rules = [r for r in filter_rules.get() if r.get('id')]
            first_rule_id = all_rules[0]['id'] if all_rules else None
            fields = {
                'src-address': src_address, 'out-interface': f'!{out_interface_not}', 'action': 'accept',
            }
            existing = [r for r in filter_rules.get(comment=comment) if r.get('id')]
            if existing:
                filter_rules.set(id=existing[0]['id'], disabled='no', **fields)
            else:
                add_kwargs = {'chain': 'forward', 'comment': comment, **fields}
                if first_rule_id:
                    add_kwargs['place-before'] = first_rule_id
                filter_rules.add(**add_kwargs)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def read_network_layout(self):
        """
        Read-only: what's already configured, for plan_management_vlan to
        pick a VLAN ID and subnet that don't collide with anything --
        interface names, IPv4 addresses, IP pools and VLAN interfaces.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()

            def rows(path, *keys):
                return [r for r in api.get_resource(path).get() if r.get(keys[0])]

            layout = {
                'interfaces': [r['name'] for r in rows('/interface', 'name')],
                'addresses': [
                    {'address': r['address'], 'interface': r.get('interface', ''),
                     'dynamic': r.get('dynamic') == 'true'}
                    for r in rows('/ip/address', 'address')
                ],
                'pools': [{'name': r['name'], 'ranges': r.get('ranges', '')} for r in rows('/ip/pool', 'name')],
                'vlans': [
                    {'name': r['name'], 'vlan_id': r.get('vlan-id'), 'interface': r.get('interface', ''),
                     'comment': r.get('comment', '')}
                    for r in rows('/interface/vlan', 'name')
                ],
            }
            connection.disconnect()
            return {'success': True, 'layout': layout}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # Names for the RouterOS objects apply_management_vlan creates; every
    # object also carries the caller's comment prefix, which is what
    # re-runs and remove_management_vlan actually match on.
    MGMT_POOL_NAME = 'isp-mgmt-pool'
    MGMT_DHCP_NAME = 'isp-mgmt-dhcp'

    @staticmethod
    def _wireguard_networks(api):
        """
        [(interface, subnet)] for each WireGuard interface with an address,
        e.g. ('hasanet_vpn', '192.168.4.0/24') -- the management VPN the
        router dials into (frontend/src/content/mikrotik-wireguard-setup.rsc).
        Staff on that VPN reach the radio management VLAN through this
        interface, not through the WAN port the LAN/Teleport accepts match,
        so it needs its own accept. Matching in-interface keeps it safe: a
        customer can't send traffic in through the tunnel. Empty on RouterOS
        6 (no WireGuard) or when there is none.
        """
        try:
            names = {w.get('name') for w in api.get_resource('/interface/wireguard').get() if w.get('name')}
        except Exception:
            return []
        if not names:
            return []
        # Routes through the tunnel come first: a UniFi client .conf gives
        # the router a /32 (e.g. 192.168.4.4/32), so the address alone
        # names only the router itself and staff laptops elsewhere in
        # 192.168.4.x would never match. The setup script routes the whole
        # VPN network (and the ISP system's LAN) via the interface, and
        # those routes are exactly the sources that can arrive through it.
        # The default route is skipped -- that would accept everything.
        nets = []
        try:
            routes = api.get_resource('/ip/route').get()
        except Exception:
            routes = []
        for route in routes:
            iface, dst = route.get('gateway'), route.get('dst-address')
            if iface in names and dst:
                try:
                    net = ipaddress.ip_network(dst, strict=False)
                except ValueError:
                    continue
                if net.prefixlen and (iface, str(net)) not in nets:
                    nets.append((iface, str(net)))
        for addr in api.get_resource('/ip/address').get():
            if addr.get('interface') in names and addr.get('address'):
                try:
                    net = ipaddress.ip_interface(addr['address']).network
                except ValueError:
                    continue
                covered = any(
                    i == addr['interface'] and net.subnet_of(ipaddress.ip_network(n))
                    for i, n in nets
                )
                if not covered and (addr['interface'], str(net)) not in nets:
                    nets.append((addr['interface'], str(net)))
        return nets

    # Routing table for replies to staff VPN traffic that came in over the
    # LAN (see _vpn_via_lan). Same name as the manual fix it replaces, so a
    # router set up by hand is adopted rather than given a second table.
    MGMT_REPLY_TABLE = 'mgmt-reply'
    # Comments of that manual fix, cleared when the button takes over.
    LEGACY_VPN_VIA_LAN_COMMENTS = ('Staff VPN to radios via LAN', 'Staff VPN via LAN')

    @staticmethod
    def _lan_gateway(api, wan_interface, lan_subnet):
        """The LAN router's address on the WAN port: the DHCP client's
        gateway, else a main-table default route's gateway inside the LAN
        subnet. None when neither is known."""
        lan = ipaddress.ip_network(lan_subnet, strict=False)
        try:
            for client in api.get_resource('/ip/dhcp-client').get():
                if client.get('interface') == wan_interface and client.get('gateway'):
                    return client['gateway']
        except Exception:
            pass
        for route in api.get_resource('/ip/route').get():
            if route.get('dst-address') != '0.0.0.0/0' or route.get('routing-table', 'main') != 'main':
                continue
            try:
                if ipaddress.ip_address(route.get('gateway', '')) in lan:
                    return route['gateway']
            except ValueError:
                continue
        return None

    def _vpn_via_lan(self, api, plan, comment_prefix, wg_nets):
        """
        Staff on the VPN reaching the radios when this router sits on the
        VPN server's own LAN (UniFi routes 10.5.90.0/24 to this router's LAN
        address). Their traffic then arrives on the WAN port from 192.168.4.x,
        but the WireGuard setup routes 192.168.4.0/24 into the tunnel -- the
        replies went that way, and UniFi drops them (it only accepts the
        router's own /32 from its tunnel). So connections that came in on
        the WAN from a VPN network are marked, and their replies (from the
        radios, and from the router itself) are routed back out the WAN via
        the LAN router. Traffic through the tunnel is untouched.

        Only for a WAN on a private network: a router on a public address
        has no LAN router to come back through, and an accept for a private
        source on a public WAN would only invite spoofing.

        Returns (filter rules to add, report lines).
        """
        lan = ipaddress.ip_network(plan['lan_subnet'], strict=False)
        mgmt = ipaddress.ip_network(plan['subnet'])
        nets = []
        for _iface, net in wg_nets:
            n = ipaddress.ip_network(net)
            if not n.overlaps(lan) and not n.overlaps(mgmt) and net not in nets:
                nets.append(net)
        mangle = api.get_resource('/ip/firewall/mangle')
        routes = api.get_resource('/ip/route')

        def ours(row):
            c = row.get('comment') or ''
            return c.startswith(comment_prefix) or c.startswith(self.LEGACY_VPN_VIA_LAN_COMMENTS)
        for resource in (mangle, routes):
            for row in [r for r in resource.get() if r.get('id')]:
                if ours(row):
                    resource.remove(id=row['id'])
        try:
            rules = api.get_resource('/routing/rule')
            for row in [r for r in rules.get() if r.get('id')]:
                if ours(row):
                    rules.remove(id=row['id'])
        except Exception:
            pass

        if not nets or not lan.is_private:
            return [], []
        gateway = self._lan_gateway(api, plan['wan_interface'], plan['lan_subnet'])
        if not gateway:
            return [], [f"VPN over the LAN not set up: couldn't find the LAN router's address on {plan['wan_interface']}"]

        tables = api.get_resource('/routing/table')
        table_comment = f'{comment_prefix} (VPN reply table)'
        existing = [t for t in tables.get(name=self.MGMT_REPLY_TABLE) if t.get('id')]
        if existing:
            tables.set(id=existing[0]['id'], comment=table_comment)
        else:
            tables.add(name=self.MGMT_REPLY_TABLE, fib='', comment=table_comment)
        routes.add(**{'dst-address': '0.0.0.0/0', 'gateway': gateway, 'routing-table': self.MGMT_REPLY_TABLE,
                      'comment': f'{comment_prefix} (VPN replies via LAN)'})

        wan = plan['wan_interface']
        new_mangle = [
            {'chain': 'prerouting', 'in-interface': wan, 'src-address': net, 'connection-state': 'new',
             'action': 'mark-connection', 'new-connection-mark': 'isp-vpn-via-lan', 'passthrough': 'yes',
             'comment': f'{comment_prefix} [{net}] (VPN via LAN)'}
            for net in nets
        ] + [
            {'chain': 'prerouting', 'in-interface': f'!{wan}', 'connection-mark': 'isp-vpn-via-lan',
             'action': 'mark-routing', 'new-routing-mark': self.MGMT_REPLY_TABLE, 'passthrough': 'no',
             'comment': f'{comment_prefix} (VPN via LAN: radio replies)'},
            {'chain': 'output', 'connection-mark': 'isp-vpn-via-lan',
             'action': 'mark-routing', 'new-routing-mark': self.MGMT_REPLY_TABLE, 'passthrough': 'no',
             'comment': f'{comment_prefix} (VPN via LAN: router replies)'},
        ]
        # Above anything else in mangle, in this order, so another rule's
        # passthrough=no can't skip the marks.
        first = next((r['id'] for r in mangle.get() if r.get('id')), None)
        for rule in new_mangle:
            if first:
                rule['place-before'] = first
            mangle.add(**rule)
        filters = [
            {'chain': 'forward', 'in-interface': wan, 'src-address': net, 'dst-address': plan['subnet'],
             'action': 'accept', 'comment': f'{comment_prefix} [{net} via {wan}] (VPN over LAN)'}
            for net in nets
        ]
        return filters, [f"VPN over the LAN: {', '.join(nets)} via {wan}, replies back through {gateway}"]

    def apply_management_vlan(self, plan, comment_prefix, dns_servers=''):
        """
        Create (or update in place) the radio management network described
        by `plan` (see plan_management_vlan): VLAN interface on the bridge,
        gateway address, DHCP pool/server/network, NAT for internet access,
        and firewall rules -- LAN (WAN-side subnet) may reach it, customer
        subnets may not. Objects are found by comment, so a re-run updates
        them instead of duplicating. Firewall rules are rebuilt each run
        since the set of customer subnets to block can change.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            report = []

            def upsert(path, tag, fields):
                resource = api.get_resource(path)
                comment = f'{comment_prefix} ({tag})'
                existing = [r for r in resource.get(comment=comment) if r.get('id')]
                if existing:
                    resource.set(id=existing[0]['id'], **fields)
                else:
                    resource.add(comment=comment, **fields)

            vlan = plan['vlan_name']
            upsert('/interface/vlan', 'VLAN', {
                'name': vlan, 'vlan-id': str(plan['vlan_id']), 'interface': plan['bridge'], 'disabled': 'no',
            })
            upsert('/ip/address', 'Gateway', {'address': plan['gateway'], 'interface': vlan, 'disabled': 'no'})
            upsert('/ip/pool', 'Pool', {'name': self.MGMT_POOL_NAME, 'ranges': plan['pool_range']})
            upsert('/ip/dhcp-server', 'DHCP', {
                'name': self.MGMT_DHCP_NAME, 'interface': vlan, 'address-pool': self.MGMT_POOL_NAME,
                'lease-time': '1d', 'disabled': 'no',
            })
            network_fields = {'address': plan['subnet'], 'gateway': plan['gateway'].split('/')[0]}
            if dns_servers:
                network_fields['dns-server'] = dns_servers
            upsert('/ip/dhcp-server/network', 'DHCP Network', network_fields)
            upsert('/ip/firewall/nat', 'NAT', {
                'chain': 'srcnat', 'src-address': plan['subnet'], 'out-interface': plan['wan_interface'],
                'action': 'masquerade', 'disabled': 'no',
            })
            report.append(f"VLAN {plan['vlan_id']} ({vlan}) on {plan['bridge']}, gateway {plan['gateway']}, "
                          f"DHCP {plan['pool_range']}")

            # Factory-config routers drop input from anything outside the
            # LAN interface list -- radios couldn't get a DHCP lease.
            lan_lists = [r for r in api.get_resource('/interface/list').get(name='LAN') if r.get('id')]
            if lan_lists:
                upsert('/interface/list/member', 'LAN list', {'list': 'LAN', 'interface': vlan})
                report.append('added to the LAN interface list')

            filter_rules = api.get_resource('/ip/firewall/filter')
            for rule in [r for r in filter_rules.get() if r.get('id')]:
                comment = rule.get('comment') or ''
                if comment.startswith(comment_prefix) or comment.startswith(self.LEGACY_VPN_VIA_LAN_COMMENTS):
                    filter_rules.remove(id=rule['id'])

            wg_nets = self._wireguard_networks(api)
            try:
                lan_vpn_filters, lan_vpn_report = self._vpn_via_lan(api, plan, comment_prefix, wg_nets)
            except Exception as e:
                # RouterOS 6 has no /routing/table; the VLAN itself still works.
                lan_vpn_filters, lan_vpn_report = [], [f'VPN over the LAN not set up: {e}']

            # Each rule is placed above the current first rule, so the
            # last one added ends up on top: drops go in last, above the
            # LAN/VPN accepts, so no broad accept can ever shadow them.
            # Accepts match in-interface=WAN too: LAN and VPN traffic (e.g.
            # UniFi Teleport) arrives via the LAN router on that port, and a
            # customer spoofing one of those sources can't come in that way.
            allowed = plan.get('allowed') or [plan['lan_subnet']]
            new_rules = [
                {'chain': 'input', 'in-interface': vlan, 'protocol': 'udp', 'dst-port': '67',
                 'action': 'accept', 'comment': f'{comment_prefix} (DHCP)'},
            ] + [
                {'chain': 'forward', 'in-interface': plan['wan_interface'], 'src-address': net,
                 'dst-address': plan['subnet'], 'action': 'accept', 'comment': f'{comment_prefix} [{net}] (Access)'}
                for net in allowed
            ] + [
                {'chain': 'forward', 'in-interface': iface, 'src-address': net,
                 'dst-address': plan['subnet'], 'action': 'accept',
                 'comment': f'{comment_prefix} [{net} via {iface}] (VPN access)'}
                for iface, net in wg_nets
            ] + [
                {'chain': 'forward', 'in-interface': iface, 'src-address': net,
                 'dst-address': plan['subnet'], 'action': 'accept',
                 'comment': f'{comment_prefix} [{net} via {iface}] (Staff port)'}
                for iface, net in plan.get('port_allowed') or []
            ] + lan_vpn_filters + [
                {'chain': 'forward', 'src-address': blocked, 'dst-address': plan['subnet'],
                 'action': 'drop', 'comment': f'{comment_prefix} [{blocked}] (Block)'}
                for blocked in plan['blocked']
            ]
            for rule in new_rules:
                current = [r for r in filter_rules.get() if r.get('id')]
                if current:
                    rule['place-before'] = current[0]['id']
                filter_rules.add(**rule)
            vpn = [f"{net} (VPN, {iface})" for iface, net in wg_nets]
            ports = [f"{net} ({iface})" for iface, net in plan.get('port_allowed') or []]
            report.append(f"reachable from {', '.join(list(allowed) + vpn + ports)}")
            report.extend(lan_vpn_report)
            if plan['blocked']:
                report.append(f"blocked from customer subnets: {', '.join(plan['blocked'])}")

            connection.disconnect()
            return {'success': True, 'report': report}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def remove_management_vlan(self, comment_prefix):
        """Removes exactly what apply_management_vlan created (matched by
        comment prefix), dependants first, plus the DHCP server's leases."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            removed = 0

            leases = api.get_resource('/ip/dhcp-server/lease')
            for lease in [r for r in leases.get(server=self.MGMT_DHCP_NAME) if r.get('id')]:
                leases.remove(id=lease['id'])

            # Routes before their table; /routing/table is RouterOS 7 only.
            for path in ['/ip/firewall/filter', '/ip/firewall/mangle', '/ip/firewall/nat', '/ip/route',
                         '/routing/table', '/ip/dhcp-server/network', '/ip/dhcp-server', '/ip/pool',
                         '/interface/list/member', '/ip/address', '/interface/vlan']:
                try:
                    rows = [r for r in api.get_resource(path).get() if r.get('id')]
                except Exception:
                    if path == '/routing/table':
                        continue
                    raise
                resource = api.get_resource(path)
                for row in rows:
                    if (row.get('comment') or '').startswith(comment_prefix):
                        resource.remove(id=row['id'])
                        removed += 1
            connection.disconnect()
            return {'success': True, 'removed_count': removed}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def revoke_management_access(self, comment_prefix):
        """Removes exactly the rules allow_management_access added (matched
        by comment prefix), leaving everything else untouched."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            filter_rules = api.get_resource('/ip/firewall/filter')
            all_rules = [r for r in filter_rules.get() if r.get('id')]
            matched = [r for r in all_rules if (r.get('comment') or '').startswith(comment_prefix)]
            for rule in matched:
                filter_rules.remove(id=rule['id'])
            connection.disconnect()
            return {'success': True, 'removed_count': len(matched)}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # --- Renewal portal for expired PPPoE customers (see network/services/renew_portal.py) ---

    def apply_expired_portal(self, *, subnet, local_address, dns_servers, rate_limit, proxy_port, portal_hosts,
                             fallback_url, comment_prefix, profile_name, address_list, portal_list,
                             passthrough_hosts=()):
        """
        Router-side setup (re-runnable; objects are found by comment or name
        and updated in place):

        - PPP profile `profile_name`: what an expired secret is moved onto.
          Its address-list puts every such session in `address_list`.
        - `portal_list`: the portal's host name(s) and addresses (see
          renew_portal.portal_entries).
        - NAT: masquerade for the parked subnet (so it can reach the portal
          and DNS), and plain HTTP from parked clients to anywhere but the
          portal redirected into the web proxy.
        - Firewall: parked clients may reach DNS and the portal only;
          other TCP is reset (so HTTPS fails fast instead of hanging) and
          the rest dropped. The proxy port is opened to parked clients and
          closed to everyone else -- without that guard, enabling the proxy
          would make the router an open proxy on its WAN.
        - Web proxy: enabled (without caching) if it isn't already; if an
          admin already runs it, their port is kept and used.
        - Proxy access "fallback": any parked address without its own rule
          is sent to `fallback_url` (the renewal page's sign-in).
        - Proxy access "allow" rules, above every redirect, for the portal's
          host name(s) and `passthrough_hosts`.
        - DNS from parked clients is answered by this router, and they may
          ping out (see the comments below for why both matter).

        Returns {'success', 'report', 'proxy_port'}.
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            report = []

            # PPP profile (matched by name: secrets reference it by name).
            profiles = api.get_resource('/ppp/profile')
            fields = {'local-address': local_address, 'address-list': address_list, 'rate-limit': rate_limit,
                      'comment': f'{comment_prefix} (Profile)'}
            if dns_servers:
                fields['dns-server'] = dns_servers
            existing = [p for p in profiles.get(name=profile_name) if p.get('id')]
            if existing:
                profiles.set(id=existing[0]['id'], **fields)
            else:
                profiles.add(name=profile_name, **fields)
            report.append(f'PPP profile {profile_name} ({rate_limit}, list {address_list})')

            self._sync_portal_list(api, portal_list, portal_hosts, comment_prefix)
            report.append(f"portal reachable: {', '.join(portal_hosts)}")

            # Web proxy.
            proxy = api.get_resource('/ip/proxy')
            current = (proxy.get() or [{}])[0]
            # "Ours" = we turned it on (or it's on our port, i.e. a re-run).
            # Someone else's proxy keeps its own access control: our guard
            # rule would cut off whoever already uses it.
            ours = True
            if str(current.get('enabled', 'false')).lower() in ('true', 'yes'):
                port = int(str(current.get('port') or proxy_port).split(',')[0])
                ours = port == proxy_port
                if not ours:
                    report.append(f'web proxy already enabled on port {port}; using it as it is (its own access '
                                  'rules decide who else may use it)')
            else:
                proxy.set(enabled='yes', port=str(proxy_port), **{'max-cache-size': 'none'})
                port = proxy_port
                report.append(f'web proxy enabled on port {port} (no caching)')

            access = api.get_resource('/ip/proxy/access')
            fallback_comment = f'{comment_prefix} (Fallback)'
            self._proxy_redirect_upsert(access, fallback_comment, subnet, fallback_url)

            # A request for the portal itself must never be redirected. It
            # normally bypasses the proxy (its address is in `portal_list`),
            # but when the client was handed a portal address the list
            # doesn't have, it landed here and the customer's own rule sent
            # it back to the portal: a redirect loop, which the phone shows
            # as "can't connect". Matched by Host header, so it works
            # whatever address the name resolved to. Placed above all other
            # rules (per-customer ones are inserted above the fallback, i.e.
            # below these).
            allow_hosts = []
            for host in list(portal_hosts) + list(passthrough_hosts):
                if host not in allow_hosts and not self._is_ip(host):
                    allow_hosts.append(host)
            for row in [r for r in access.get() if r.get('id')]:
                if (row.get('comment') or '').startswith(f'{comment_prefix} (Allow'):
                    access.remove(id=row['id'])
            for host in reversed(allow_hosts):
                rows = [r for r in access.get() if r.get('id')]
                extra = {'place-before': rows[0]['id']} if rows else {}
                access.add(comment=f'{comment_prefix} (Allow {host})', action='allow',
                           **{'src-address': subnet, 'dst-host': host}, **extra)

            # Parked clients' DNS is answered by this router, whichever
            # server their own Wi-Fi router asks. The portal list is filled
            # from this router's lookups, so the client then always connects
            # to an address that list has; before, a client asking another
            # resolver could get a different Cloudflare address and every
            # HTTPS request to the portal was reset ("webpage not available"
            # -- the "sometimes it works" part). Needs the router's resolver
            # to answer remote requests: if it doesn't, it's turned on with
            # a guard so only parked clients can use it (an open resolver on
            # the WAN is a DDoS amplifier), and turned off again by
            # remove_expired_portal.
            dns = api.get_resource('/ip/dns')
            dns_on = str((dns.get() or [{}])[0].get('allow-remote-requests', 'false')).lower() in ('true', 'yes')
            filter_res = api.get_resource('/ip/firewall/filter')
            dns_guard_comment = f'{comment_prefix} (DNS guard)'
            dns_guard = not dns_on or any(r.get('id') for r in filter_res.get(comment=dns_guard_comment))
            if not dns_on:
                dns.set(**{'allow-remote-requests': 'yes'})
                report.append('router DNS now answers remote requests (parked clients only; others dropped)')

            # Rules are removed and re-added (not updated) so their ORDER is
            # right: each is placed above the current first rule, so the
            # list below is added bottom-up.
            def rebuild(path, rules):
                resource = api.get_resource(path)
                for row in [r for r in resource.get() if r.get('id')]:
                    if (row.get('comment') or '').startswith(comment_prefix):
                        resource.remove(id=row['id'])
                for rule in reversed(rules):
                    rows = [r for r in resource.get() if r.get('id')]
                    if rows:
                        rule = {**rule, 'place-before': rows[0]['id']}
                    resource.add(**rule)

            c = lambda tag: f'{comment_prefix} ({tag})'
            parked = {'src-address-list': address_list}
            rebuild('/ip/firewall/nat', [
                {'chain': 'dstnat', **parked, 'protocol': 'udp', 'dst-port': '53', 'action': 'redirect',
                 'to-ports': '53', 'comment': c('DNS via router')},
                {'chain': 'dstnat', **parked, 'protocol': 'tcp', 'dst-port': '53', 'action': 'redirect',
                 'to-ports': '53', 'comment': c('DNS tcp via router')},
                {'chain': 'dstnat', **parked, 'protocol': 'tcp', 'dst-port': '80',
                 'dst-address-list': f'!{portal_list}', 'action': 'redirect', 'to-ports': str(port),
                 'comment': c('Redirect HTTP')},
                {'chain': 'srcnat', 'src-address': subnet, 'action': 'masquerade', 'comment': c('NAT')},
            ])
            rebuild('/ip/firewall/filter', [
                {'chain': 'input', **parked, 'protocol': 'tcp', 'dst-port': str(port), 'action': 'accept',
                 'comment': c('Proxy')},
            ] + ([
                {'chain': 'input', 'protocol': 'tcp', 'dst-port': str(port), 'action': 'drop',
                 'comment': c('Proxy guard')},
            ] if ours else []) + [
                {'chain': 'input', **parked, 'protocol': 'udp', 'dst-port': '53', 'action': 'accept',
                 'comment': c('DNS to router')},
                {'chain': 'input', **parked, 'protocol': 'tcp', 'dst-port': '53', 'action': 'accept',
                 'comment': c('DNS tcp to router')},
            ] + ([
                {'chain': 'input', 'protocol': 'udp', 'dst-port': '53', 'action': 'drop',
                 'comment': dns_guard_comment},
                {'chain': 'input', 'protocol': 'tcp', 'dst-port': '53', 'action': 'drop',
                 'comment': c('DNS guard tcp')},
            ] if dns_guard else []) + [
                {'chain': 'forward', **parked, 'dst-address-list': portal_list, 'action': 'accept',
                 'comment': c('Portal')},
                # Many Wi-Fi routers (the customer's own, behind the PPPoE
                # line) decide "the internet is down" from failed pings and
                # then hijack every page with their own status page instead
                # of letting the phone see our redirect. Echo only, and the
                # line is rate-limited by the profile.
                {'chain': 'forward', **parked, 'protocol': 'icmp', 'icmp-options': '8:0', 'action': 'accept',
                 'comment': c('Ping')},
                {'chain': 'forward', **parked, 'protocol': 'udp', 'dst-port': '53', 'action': 'accept',
                 'comment': c('DNS')},
                {'chain': 'forward', **parked, 'protocol': 'tcp', 'dst-port': '53', 'action': 'accept',
                 'comment': c('DNS tcp')},
                {'chain': 'forward', **parked, 'protocol': 'tcp', 'action': 'reject', 'reject-with': 'tcp-reset',
                 'comment': c('Reset other TCP')},
                {'chain': 'forward', **parked, 'action': 'drop', 'comment': c('Drop the rest')},
            ])
            report.append(f'firewall: parked clients reach DNS and the portal only; HTTP redirected via port {port}')
            connection.disconnect()
            return {'success': True, 'report': report, 'proxy_port': port}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # How a proxy access rule says "send them to this URL" changed between
    # RouterOS versions: v7 has action=redirect + action-data=<url>, v6 had
    # action=deny + redirect-to=<url> (v7 rejects that with "unknown
    # parameter redirect-to", v6 doesn't know action-data). Tried in that
    # order; only an unknown-parameter/value error moves on to the next.
    # The router puts "http://" in front of the value itself (a full URL
    # came out as http://https://...), so the scheme is stripped here --
    # the renewal page moves itself to https (see renew_portal.renew_url).
    @staticmethod
    def _is_ip(value):
        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            return False

    @staticmethod
    def _no_scheme(url):
        return re.sub(r'^https?://', '', url)

    PROXY_REDIRECT_FORMS = (
        lambda url: {'action': 'redirect', 'action-data': MikroTikService._no_scheme(url)},
        lambda url: {'action': 'deny', 'redirect-to': MikroTikService._no_scheme(url)},
    )

    def _proxy_redirect_upsert(self, access, comment, src_address, url, place_before=None):
        existing = [r for r in access.get(comment=comment) if r.get('id')]
        last_error = None
        for form in self.PROXY_REDIRECT_FORMS:
            fields = {'src-address': src_address, **form(url)}
            try:
                if existing:
                    access.set(id=existing[0]['id'], **fields)
                else:
                    extra = {'place-before': place_before} if place_before else {}
                    access.add(comment=comment, **fields, **extra)
                return
            except Exception as e:
                text = str(e).lower()
                if 'unknown parameter' not in text and 'invalid value' not in text:
                    raise
                last_error = e
        raise last_error

    @staticmethod
    def _sync_portal_list(api, portal_list, entries, comment_prefix):
        """Make our tagged entries in `portal_list` exactly `entries`: missing
        ones added, stale ones removed, unchanged ones left alone (so a
        resync never briefly empties the list under a customer paying)."""
        addr_list = api.get_resource('/ip/firewall/address-list')
        rows = [r for r in addr_list.get(list=portal_list) if r.get('id')]
        ours = {r.get('address'): r for r in rows if (r.get('comment') or '').startswith(comment_prefix)}
        for address, row in ours.items():
            if address not in entries:
                addr_list.remove(id=row['id'])
        # A list can't hold the same address twice, and the router adds its
        # own (dynamic) entries for the addresses a host-name entry resolves
        # to -- an address already there, from whoever, is already allowed.
        present = {r.get('address') for r in rows}
        for entry in entries:
            if entry in present:
                continue
            try:
                addr_list.add(list=portal_list, address=entry, comment=f'{comment_prefix} (Portal host)')
            except Exception as e:
                # Raced with the router's own resolver adding it meanwhile.
                if 'already have such entry' not in str(e):
                    raise

    def sync_portal_list(self, portal_list, entries, comment_prefix):
        try:
            connection = self._get_connection()
            self._sync_portal_list(connection.get_api(), portal_list, entries, comment_prefix)
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def remove_expired_portal(self, *, comment_prefix, profile_name, proxy_port):
        """Undo apply_expired_portal: removes exactly the objects it tagged,
        turns the web proxy off again only if nothing else uses it (no other
        access rules) and it's on our port, and deletes the profile only if
        no secret still references it."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            removed = 0
            notes = []
            # apply_expired_portal turned remote DNS on only if it was off,
            # and left this guard as the marker; with the guard gone the
            # resolver would be open on the WAN, so turn it back off.
            we_enabled_dns = any(r.get('id') for r in api.get_resource('/ip/firewall/filter').get(
                comment=f'{comment_prefix} (DNS guard)'))
            for path in ['/ip/firewall/filter', '/ip/firewall/nat', '/ip/firewall/address-list', '/ip/proxy/access']:
                resource = api.get_resource(path)
                for row in [r for r in resource.get() if r.get('id')]:
                    if (row.get('comment') or '').startswith(comment_prefix):
                        resource.remove(id=row['id'])
                        removed += 1
            if we_enabled_dns:
                api.get_resource('/ip/dns').set(**{'allow-remote-requests': 'no'})
                notes.append('router DNS remote requests turned off again')
            proxy = api.get_resource('/ip/proxy')
            current = (proxy.get() or [{}])[0]
            others = [r for r in api.get_resource('/ip/proxy/access').get() if r.get('id')]
            if not others and str(current.get('port')) == str(proxy_port):
                proxy.set(enabled='no')
                notes.append('web proxy turned off')
            in_use = [s for s in api.get_resource('/ppp/secret').get(profile=profile_name) if s.get('id')]
            profiles = api.get_resource('/ppp/profile')
            if not in_use:
                for p in [p for p in profiles.get(name=profile_name) if p.get('id')]:
                    profiles.remove(id=p['id'])
                    removed += 1
            else:
                notes.append(f'profile {profile_name} kept: {len(in_use)} secret(s) still use it')
            connection.disconnect()
            return {'success': True, 'removed_count': removed, 'notes': notes}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def park_expired_secret(self, username, *, profile, address, rule_comment, redirect_url, fallback_comment):
        """Move an expired customer's secret onto the portal profile at its
        fixed address (enabled, so they stay connected), give that address
        its own redirect to the customer's /renew link -- placed above the
        fallback rule, which would otherwise answer first -- and drop the
        live session so the client redials onto the new profile."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            secrets = api.get_resource('/ppp/secret')
            rows = [s for s in secrets.get(name=username) if s.get('id')]
            if not rows:
                connection.disconnect()
                return {'success': False, 'error': 'Secret not found'}
            secrets.set(id=rows[0]['id'], profile=profile, **{'remote-address': address}, disabled='no')

            access = api.get_resource('/ip/proxy/access')
            fb = [r for r in access.get(comment=fallback_comment) if r.get('id')]
            self._proxy_redirect_upsert(access, rule_comment, address, redirect_url,
                                        place_before=fb[0]['id'] if fb else None)

            active = api.get_resource('/ppp/active')
            for session in [s for s in active.get(name=username) if s.get('id')]:
                active.remove(id=session['id'])
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to park expired PPPoE secret {username}: {e}")
            return {'success': False, 'error': str(e)}

    def unpark_secret(self, username, *, rule_comment, remote_address=None):
        """Undo park_expired_secret's extras: the customer's proxy redirect,
        and the parked remote-address (restored to their own static one if
        they have it, otherwise unset so the profile's pool applies). The
        profile itself is set by the normal activation that follows."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            access = api.get_resource('/ip/proxy/access')
            for row in [r for r in access.get(comment=rule_comment) if r.get('id')]:
                access.remove(id=row['id'])
            secrets = api.get_resource('/ppp/secret')
            rows = [s for s in secrets.get(name=username) if s.get('id')]
            if rows:
                if remote_address:
                    secrets.set(id=rows[0]['id'], **{'remote-address': remote_address})
                else:
                    secrets.call('unset', {'numbers': rows[0]['id'], 'value-name': 'remote-address'})
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            logger.error(f"Failed to unpark PPPoE secret {username}: {e}")
            return {'success': False, 'error': str(e)}

    # Scheduled maintenance runs on the router itself (/system/scheduler), so
    # it still fires if the billing server is offline.
    MAINTENANCE_COMMENT_PREFIX = 'ISP Billing - Scheduled'
    MAINTENANCE_INTERVALS = {'daily': '1d', 'weekly': '7d', 'monthly': '30d'}
    MAINTENANCE_SCRIPTS = {
        'backup': '/system backup save name=isp-auto-backup; /export file=isp-auto-export',
        'update': (
            '/system package update check-for-updates once; :delay 15s; '
            ':if ([/system package update get status] = "New version is available") do={ '
            '/system backup save name=isp-pre-update; /system package update install }'
        ),
    }

    def reboot(self):
        """Sends the reboot command; the router drops the connection as it
        goes down, so a failure after the command is sent counts as success."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
        except Exception as e:
            return {'success': False, 'error': str(e)}
        try:
            api.get_resource('/system').call('reboot')
        except Exception as e:
            logger.info(f"Reboot sent to {self.host}; connection closed: {e}")
        return {'success': True}

    def read_wan_setup(self, wan_interface):
        """What a factory reset would lose that the portal needs to reach
        the router again: how the WAN gets its address, the default
        route and DNS (static WANs), the router's name and API ports."""
        try:
            connection = self._get_connection()
            api = connection.get_api()
            dhcp = [c for c in api.get_resource('/ip/dhcp-client').get(interface=wan_interface)
                    if c.get('id') and str(c.get('disabled', 'false')).lower() not in ('true', 'yes')]
            addresses = [a.get('address') for a in api.get_resource('/ip/address').get(interface=wan_interface)
                         if a.get('id') and str(a.get('dynamic', 'false')).lower() not in ('true', 'yes')]
            gateways = [r.get('gateway') for r in api.get_resource('/ip/route').get()
                        if r.get('dst-address') == '0.0.0.0/0' and r.get('gateway')
                        and str(r.get('dynamic', 'false')).lower() not in ('true', 'yes')]
            dns = (api.get_resource('/ip/dns').get() or [{}])[0].get('servers', '')
            identity = (api.get_resource('/system/identity').get() or [{}])[0].get('name', '')
            services = {sv.get('name'): sv for sv in api.get_resource('/ip/service').get()}
            files = [f['name'] for f in self._list_files(api)]
            wireguard = self._read_wireguard(api)
            connection.disconnect()
            return {
                'success': True, 'dhcp': bool(dhcp), 'addresses': addresses,
                'gateway': gateways[0] if gateways else '', 'dns': dns, 'identity': identity,
                'api_port': (services.get('api') or {}).get('port', '8728'),
                'api_ssl_port': (services.get('api-ssl') or {}).get('port', '8729'),
                'has_flash': 'flash' in files,
                'wireguard': wireguard,
            }
        except Exception as e:
            return {'success': False, 'error': str(e)}

    # The firewall-rule settings copied for a WireGuard rule across a reset:
    # the matchers a hand-written "let the VPN in" rule uses. Counters and
    # other read-only fields the API prints are left out, so the add can't
    # fail on them.
    WIREGUARD_RULE_FIELDS = ('chain', 'action', 'in-interface', 'out-interface', 'src-address', 'dst-address',
                             'protocol', 'src-port', 'dst-port', 'connection-state', 'to-addresses', 'to-ports',
                             'disabled', 'comment')

    @staticmethod
    def _read_wireguard(api):
        """
        The router's WireGuard tunnels and what hangs off them -- the
        addresses on them, the static routes through them and the firewall
        and NAT rules naming them -- so a factory reset can put them back.
        A remote router is often reached *only* through such a tunnel, and
        losing it on reset would leave it unreachable with nobody on site.

        The interface's private key is needed to rebuild it (a new key
        means a new peer on the VPN server); if the API user can't read it
        (no "sensitive" policy) `error` says so and the reset is refused.
        RouterOS 6 has no WireGuard: then the lists are empty.
        """
        def live(row):
            return row.get('id') and str(row.get('dynamic', 'false')).lower() not in ('true', 'yes')

        empty = {'interfaces': [], 'peers': [], 'addresses': [], 'routes': [], 'filter': [], 'nat': [], 'error': ''}
        try:
            interfaces = [i for i in api.get_resource('/interface/wireguard').get() if i.get('id')]
        except Exception:
            return empty
        if not interfaces:
            return empty
        names = {i.get('name') for i in interfaces}
        missing_key = [i.get('name') for i in interfaces if not i.get('private-key')]
        peers = [p for p in api.get_resource('/interface/wireguard/peers').get()
                 if p.get('id') and p.get('interface') in names]
        addresses = [a for a in api.get_resource('/ip/address').get() if live(a) and a.get('interface') in names]

        def through_tunnel(route):
            gateway = route.get('gateway') or ''
            return gateway in names or gateway.rsplit('%', 1)[-1] in names

        routes = [r for r in api.get_resource('/ip/route').get()
                  if live(r) and through_tunnel(r) and r.get('routing-table', 'main') == 'main']

        def rules(path):
            return [r for r in api.get_resource(path).get()
                    if live(r) and (r.get('in-interface') in names or r.get('out-interface') in names)]

        return {
            'interfaces': interfaces, 'peers': peers, 'addresses': addresses, 'routes': routes,
            'filter': rules('/ip/firewall/filter'), 'nat': rules('/ip/firewall/nat'),
            'error': (f"can't read the private key of WireGuard {', '.join(missing_key)} (the portal's router "
                      f"login needs the 'sensitive' policy), so the tunnel couldn't be rebuilt after the reset"
                      if missing_key else ''),
        }

    @staticmethod
    def _list_files(api, extra=()):
        return list_router_files(api, extra)

    @staticmethod
    def _is_hotspot_file(name):
        return bool(re.match(r'^(flash/)?hotspot(/|$)', name or ''))

    def factory_reset_keeping_access(self, script_path, script):
        """
        Reset the router to an empty configuration, keeping its users, and
        have it run `script` (uploaded to `script_path`) as soon as it's
        back -- RouterOS's own run-after-reset, so the access the script
        restores is there without anyone at the router. Files survive a
        reset, so the hotspot folder (login page and the rest) is deleted
        first for a clean re-provision. The connection drops as the router
        resets, so an error after the reset command is sent counts as
        success, like reboot().
        """
        try:
            connection = self._get_connection()
            api = connection.get_api()
            files = api.get_resource('/file')
            listed = self._list_files(api)
            hotspot = [f for f in listed if self._is_hotspot_file(f['name'])]
            # Deepest first, so a folder is empty by the time it's removed.
            for f in sorted(hotspot, key=lambda f: -len(f.get('name', ''))):
                try:
                    files.remove(id=f['id'])
                except Exception as e:  # already gone with its folder
                    logger.info(f"{self.host}: could not remove {f.get('name')}: {e}")
            for f in [f for f in listed if f['name'] == script_path]:
                files.remove(id=f['id'])
            files.add(name=script_path, contents=script)
        except Exception as e:
            return {'success': False, 'error': str(e)}
        try:
            api.get_resource('/system').call('reset-configuration', {
                'keep-users': 'yes', 'no-defaults': 'yes', 'skip-backup': 'yes', 'run-after-reset': script_path,
            })
        except Exception as e:
            logger.info(f"Reset sent to {self.host}; connection closed: {e}")
        return {'success': True, 'hotspot_files_removed': len(hotspot)}

    def get_load_metrics(self):
        """Read-only sample for a load test: CPU, memory, and how many PPPoE
        and hotspot sessions are up (all, and the test's own). One API
        connection, a handful of prints -- cheap enough every few seconds."""
        try:
            from django.conf import settings
            prefix = settings.LOADTEST_PREFIX
            connection = self._get_connection()
            api = connection.get_api()
            res = (api.get_resource('/system/resource').get() or [{}])[0]
            ppp = [a.get('name', '') for a in api.get_resource('/ppp/active').get() if a.get('id')]
            hotspot = [a.get('user', '') for a in api.get_resource('/ip/hotspot/active').get() if a.get('id')]
            connection.disconnect()
            total = int(res.get('total-memory') or 0)
            free = int(res.get('free-memory') or 0)
            return {
                'success': True,
                'cpu': int(res.get('cpu-load') or 0),
                'memory_pct': round((total - free) * 100 / total, 1) if total else None,
                'ppp_active': len(ppp), 'ppp_test': sum(1 for n in ppp if n.startswith(prefix)),
                'hotspot_active': len(hotspot), 'hotspot_test': sum(1 for n in hotspot if n.startswith(prefix)),
            }
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def find_bridge_host(self, mac):
        """Which port the router last saw `mac` on ({'interface', 'bridge'}),
        or None -- e.g. to check a load-test agent is cabled to THIS router."""
        try:
            connection = self._get_connection()
            hosts = connection.get_api().get_resource('/interface/bridge/host').get()
            connection.disconnect()
        except Exception as e:
            return {'error': str(e)}
        for h in hosts:
            if (h.get('mac-address') or '').upper() == mac.upper():
                return {'interface': h.get('on-interface') or h.get('interface'), 'bridge': h.get('bridge')}
        return None

    def hotspot_pool_room(self, pool_name='hotspot_pool', server='hotspot_dhcp'):
        """(addresses in the hotspot DHCP pool, leases holding one) -- how
        many more hotspot devices can get an address."""
        try:
            import ipaddress
            connection = self._get_connection()
            api = connection.get_api()
            pools = [p for p in api.get_resource('/ip/pool').get(name=pool_name) if p.get('id')]
            leases = [l for l in api.get_resource('/ip/dhcp-server/lease').get()
                      if l.get('id') and l.get('server') == server]
            connection.disconnect()
            size = 0
            for part in ((pools[0].get('ranges') or '') if pools else '').split(','):
                if '-' in part:
                    lo, hi = (ipaddress.ip_address(x.strip()) for x in part.split('-', 1))
                    size += int(hi) - int(lo) + 1
                elif part.strip():
                    size += 1
            return {'success': True, 'size': size, 'used': len(leases)}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def remove_by_prefix(self, prefix):
        """Remove every PPPoE secret/session, hotspot user/session and
        PPP/hotspot user profile whose name starts with `prefix` -- the
        sweep after a load test, so nothing of it stays on the router even
        if the per-customer cleanup missed something."""
        removed = 0
        try:
            connection = self._get_connection()
            api = connection.get_api()
            from django.conf import settings
            mac = settings.LOADTEST_MAC_PREFIX.upper()
            for path, key, match in (
                    ('/ppp/active', 'name', prefix), ('/ip/hotspot/active', 'user', prefix),
                    ('/ppp/secret', 'name', prefix), ('/ip/hotspot/user', 'name', prefix),
                    ('/ppp/profile', 'name', prefix), ('/ip/hotspot/user/profile', 'name', prefix),
                    # What the simulated devices leave behind: their address
                    # leases (held an hour otherwise -- enough runs emptied
                    # the hotspot pool) and hotspot host entries.
                    ('/ip/dhcp-server/lease', 'mac-address', mac), ('/ip/hotspot/host', 'mac-address', mac)):
                resource = api.get_resource(path)
                for row in resource.get():
                    value = row.get(key) or ''
                    if key == 'mac-address':
                        value = value.upper()
                    if row.get('id') and value.startswith(match):
                        try:
                            resource.remove(id=row['id'])
                            removed += 1
                        except Exception as e:
                            logger.info(f"{self.host}: could not remove {path} {row.get(key)}: {e}")
            connection.disconnect()
            return {'success': True, 'removed': removed}
        except Exception as e:
            return {'success': False, 'error': str(e), 'removed': removed}

    def set_maintenance_schedule(self, task, frequency, time_of_day):
        """Creates/replaces the router scheduler entry for `task` ('backup' or
        'update'); frequency 'off' removes it. time_of_day is 'HH:MM'."""
        name = f'isp-auto-{task}'
        try:
            connection = self._get_connection()
            api = connection.get_api()
            scheduler = api.get_resource('/system/scheduler')
            for entry in scheduler.get(name=name):
                if entry.get('id'):
                    scheduler.remove(id=entry['id'])
            if frequency != 'off':
                scheduler.add(
                    name=name,
                    **{
                        'start-time': f'{time_of_day}:00',
                        'interval': self.MAINTENANCE_INTERVALS[frequency],
                        'on-event': self.MAINTENANCE_SCRIPTS[task],
                        'policy': 'read,write,policy,test,reboot',
                        'comment': f'{self.MAINTENANCE_COMMENT_PREFIX} ({task})',
                    },
                )
            connection.disconnect()
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def get_maintenance_schedules(self):
        try:
            connection = self._get_connection()
            api = connection.get_api()
            entries = api.get_resource('/system/scheduler').get()
            connection.disconnect()
            by_interval = {v: k for k, v in self.MAINTENANCE_INTERVALS.items()}
            schedules = {}
            for task in self.MAINTENANCE_SCRIPTS:
                entry = next((e for e in entries if e.get('name') == f'isp-auto-{task}'), None)
                if entry:
                    schedules[task] = {
                        'frequency': by_interval.get(entry.get('interval'), 'custom'),
                        'time': (entry.get('start-time') or '')[:5],
                    }
                else:
                    schedules[task] = {'frequency': 'off', 'time': ''}
            return {'success': True, 'schedules': schedules}
        except Exception as e:
            return {'success': False, 'error': str(e)}

# Default instance
mikrotik_service = MikroTikService()
