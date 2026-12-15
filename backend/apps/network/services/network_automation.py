"""
Network Automation Service
Handles automatic network access control based on payment and subscription status
"""

import ipaddress
import logging
from urllib.parse import urlparse
from django.conf import settings
from django.utils import timezone
from apps.network.models import PPPoESecret, HotspotUser, Router
from apps.network.services.mikrotik_service import MikroTikService

logger = logging.getLogger('apps.network')


def validate_portal_url(url):
    """
    Returns an error string if `url` isn't a usable absolute URL, else None.
    A scheme-less value (e.g. a bare IP) is silently valid JavaScript but
    resolves as a *relative* path against whatever page is loading it --
    the router's own gateway -- producing a broken URL instead of an error,
    so this must be checked explicitly rather than left to fail naturally.
    """
    parsed = urlparse(url or '')
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return (
            f"Captive portal URL {url!r} must be a full URL including scheme, "
            f"e.g. https://192.168.88.254/portal -- a bare IP or host resolves "
            f"as a relative link off the router's own gateway and won't load."
        )
    return None


def _pool_networks(ranges):
    """RouterOS pool ranges ('10.5.60.2-10.5.60.254,10.5.61.0/24,...') ->
    the smallest network covering each range."""
    networks = []
    for part in (ranges or '').split(','):
        part = part.strip()
        if not part:
            continue
        try:
            if '/' in part:
                networks.append(ipaddress.ip_network(part, strict=False))
                continue
            start, _, end = part.partition('-')
            first = ipaddress.ip_address(start)
            last = ipaddress.ip_address(end) if end else first
            for prefix in range(32, -1, -1):
                net = ipaddress.ip_network(f'{first}/{prefix}', strict=False)
                if last in net:
                    networks.append(net)
                    break
        except ValueError:
            continue
    return networks


def plan_management_vlan(layout, wan_interface, bridge, comment_prefix, preferred_vlan_id=90, extra_allowed=(),
                         taken_elsewhere=()):
    """
    Decide the radio management network from what the router actually has
    configured (layout from MikroTikService.read_network_layout):

    - VLAN ID: an existing management VLAN's (re-run), else
      preferred_vlan_id, else the next ID no VLAN on the router uses.
    - Subnet: the existing management VLAN's, else the first /24 in the
      same /16 as the bridge's own (hotspot) address -- from .90 up, so
      it reads as "next to" the customer subnets -- that overlaps no
      address, pool or the WAN subnet already on the router, nor any
      other router's management subnet (taken_elsewhere): each site gets
      its own (10.5.90.0/24, 10.5.91.0/24, ...) so a VPN can route to the
      radios at every site. An existing subnet that another router turns
      out to hold too is replaced; the plan's `moved_from` says so.
    - Allowed in (through the WAN port): the WAN interface's current
      network, plus extra_allowed (e.g. a VPN like UniFi Teleport).
    - Blocked: every customer-facing subnet -- the bridge's addresses and
      every IP pool (hotspot, PPPoE, ...).
    - Staff ports (`port_allowed`): the management port's bridge
      (management_bridge, ether2) is staff, not customers -- its subnet
      and pool are let in on that interface instead of being blocked.

    Raises ValueError when there's nothing sensible to plan against.
    """
    if bridge not in layout['interfaces']:
        raise ValueError(f"Interface {bridge!r} doesn't exist on this router -- provision it first.")

    static_addresses = [a for a in layout['addresses'] if not a['dynamic']]
    # The WAN port can also carry a customer gateway (a router whose
    # hotspot was set up on ether1 has "10.5.50.1/23 ISP Billing - Hotspot
    # gateway" next to its DHCP uplink address). Taking that as the LAN
    # made the hotspot range *allowed* into the management VLAN and gave a
    # wrong next hop, so addresses inside a customer pool are skipped;
    # the old order (static first, then DHCP) only applies to the rest.
    staff_pools = ('isp-mgmt-pool', 'management_pool')
    pool_nets = [n for p in layout['pools'] if p['name'] not in staff_pools for n in _pool_networks(p['ranges'])]

    def in_pool(a):
        net = ipaddress.ip_interface(a['address']).network
        return any(net.overlaps(p) for p in pool_nets)

    on_wan = [a for a in layout['addresses'] if a['interface'] == wan_interface]
    uplink = [a for a in on_wan if not in_pool(a)]
    wan_addresses = [a for a in uplink if not a['dynamic']] or uplink or \
        [a for a in on_wan if not a['dynamic']] or on_wan
    if not wan_addresses:
        raise ValueError(f"{wan_interface} has no IP address right now (DHCP not bound yet?).")
    wan_if = ipaddress.ip_interface(wan_addresses[0]['address'])
    lan_subnet = wan_if.network

    try:
        extra_nets = [ipaddress.ip_network(s, strict=False) for s in extra_allowed]
    except ValueError as e:
        raise ValueError(f'Invalid MIKROTIK_MGMT_VLAN_ALLOWED_SUBNETS entry: {e}')

    existing = next((v for v in layout['vlans'] if (v['comment'] or '').startswith(comment_prefix)), None)
    mgmt_interface = existing['name'] if existing else None

    try:
        other_sites = [ipaddress.ip_network(s, strict=False) for s in taken_elsewhere if s]
    except ValueError as e:
        raise ValueError(f'Invalid management subnet recorded on another router: {e}')
    used = [lan_subnet] + extra_nets + other_sites
    customer = []
    existing_subnet = None
    port_allowed = []
    for a in static_addresses:
        net = ipaddress.ip_interface(a['address']).network
        if a['interface'] == mgmt_interface:
            existing_subnet = net
            continue
        used.append(net)
        if a['interface'] == bridge:
            customer.append(net)
        if a['interface'] == NetworkAutomation.MGMT_BRIDGE and \
                (a['interface'], str(net)) not in port_allowed:
            port_allowed.append((a['interface'], str(net)))
    for pool in layout['pools']:
        if pool['name'] == 'isp-mgmt-pool':
            continue
        nets = _pool_networks(pool['ranges'])
        used.extend(nets)
        if pool['name'] != 'management_pool':
            customer.extend(nets)

    if existing:
        vlan_id = int(existing['vlan_id'])
        vlan_name = existing['name']
    else:
        taken_ids = {int(v['vlan_id']) for v in layout['vlans'] if str(v.get('vlan_id') or '').isdigit()}
        vlan_id = next(i for i in list(range(preferred_vlan_id, 4095)) + list(range(2, preferred_vlan_id))
                       if i not in taken_ids)
        vlan_name = f'mgmt-vlan{vlan_id}'

    subnet = existing_subnet
    if subnet is None or any(subnet.overlaps(u) for u in used):
        bridge_nets = [ipaddress.ip_interface(a['address']).network for a in static_addresses if a['interface'] == bridge]
        base = bridge_nets[0] if bridge_nets and bridge_nets[0].prefixlen >= 16 else ipaddress.ip_network('10.5.0.0/16')
        first_two = '.'.join(str(base.network_address).split('.')[:2])
        subnet = None
        for third in list(range(90, 256)) + list(range(0, 90)):
            candidate = ipaddress.ip_network(f'{first_two}.{third}.0/24')
            if not any(candidate.overlaps(u) for u in used):
                subnet = candidate
                break
        if subnet is None:
            raise ValueError(f'No free /24 left in {first_two}.0.0/16 for the management network.')

    blocked = sorted({str(n) for n in customer if not n.overlaps(lan_subnet) and not n.overlaps(subnet)})
    allowed = [str(lan_subnet)]
    for net in extra_nets:
        if str(net) not in allowed and not net.overlaps(subnet):
            allowed.append(str(net))
    return {
        'vlan_id': vlan_id,
        'vlan_name': vlan_name,
        'bridge': bridge,
        'wan_interface': wan_interface,
        'wan_ip': str(wan_if.ip),
        'subnet': str(subnet),
        'gateway': f'{subnet[1]}/{subnet.prefixlen}',
        'pool_range': f'{subnet[100]}-{subnet[200]}',
        'lan_subnet': str(lan_subnet),
        'allowed': allowed,
        'blocked': blocked,
        'port_allowed': port_allowed,
        'reused': existing is not None,
        'moved_from': str(existing_subnet) if existing_subnet is not None and existing_subnet != subnet else None,
    }


def is_load_test_customer(customer):
    return (customer.username or '').startswith(settings.LOADTEST_PREFIX)


def _queue(task, *args):
    try:
        task.delay(*args)
    except Exception:
        logger.exception('Could not queue %s', getattr(task, 'name', task))


def build_hotspot_login_html(portal_url):
    """
    RouterOS hotspot login.html: the $(...) tokens are literal text in the
    file that RouterOS substitutes itself when serving the page to a client
    (not Python string formatting) -- only `portal_url` is filled in here.
    Redirects unauthenticated clients to the external captive portal
    (CaptivePortal.tsx), passing MAC + the router's own login/orig links so
    it can log the client back in after payment/voucher redemption.
    """
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Connecting...</title></head>
<body>
<script>
  window.location.replace(
    "{portal_url}" +
    "?mac=$(mac)" +
    "&link-login=" + encodeURIComponent("$(link-login-only)") +
    "&link-orig=" + encodeURIComponent("$(link-orig)")
  );
</script>
<noscript>Please enable JavaScript, or visit {portal_url} to continue.</noscript>
</body>
</html>
"""


class NetworkAutomation:
    """
    Automate network access based on billing status
    """
    
    
    def suspend_customer(self, customer, portal=False):
        """
        Suspend network access for a customer on every active router
        (hotspot access is provisioned on all of them for roaming).

        portal=True is for a plan that simply ran out: a PPPoE customer on
        a router with the renewal portal enabled is parked on it (still
        connected, but only to the renewal page) instead of disabled.
        Cancellations and staff suspensions keep portal=False -- those
        customers shouldn't be invited to buy their way back in.
        """
        routers = list(Router.objects.filter(is_active=True))
        if is_load_test_customer(customer):
            # Only where the test put them, not every router.
            ids = set(PPPoESecret.objects.filter(customer=customer).values_list('router_id', flat=True))
            ids |= set(HotspotUser.objects.filter(customer=customer).values_list('router_id', flat=True))
            routers = [r for r in routers if r.pk in ids]
            if not routers:
                return {'success': True}
        if not routers:
            return {'success': False, 'error': 'No active router configured'}

        errors = []
        for router in routers:
            res = self._suspend_on_router(customer, router, portal=portal)
            if not res.get('success'):
                errors.append(f"{router.name}: {res.get('error')}")
        if errors:
            return {'success': False, 'error': ", ".join(errors)}
        return {'success': True}

    def _suspend_on_router(self, customer, router, portal=False):
        mikrotik = MikroTikService(
            host=router.ip_address, username=router.username, 
            password=router.password, port=router.port, use_ssl=router.use_ssl
        )
        
        results = {'success': True, 'errors': []}
        
        try:
            # Suspend PPPoE
            parked = False
            if customer.service_type in ['pppoe', 'both'] and portal and router.expired_portal_enabled:
                secret = PPPoESecret.objects.filter(customer=customer, router=router).first()
                if secret:
                    res = self._park_on_portal(secret, router, mikrotik)
                    parked = res['success']
                    if not parked:
                        # Fall back to a plain disable below: an expired
                        # customer must never keep full access because the
                        # portal push failed.
                        logger.error(f"Renewal portal park failed for {customer.username}: {res.get('error')}")
            if customer.service_type in ['pppoe', 'both'] and not parked:
                # Update Local
                PPPoESecret.objects.filter(customer=customer).update(status='disabled')
                
                # Update Router
                username = customer.pppoe_username or customer.username
                res1 = mikrotik.disable_pppoe_secret(username)
                res2 = mikrotik.disconnect_pppoe_session(username)
                
                if not res1['success']: results['errors'].append(f"PPPoE Disable: {res1.get('error')}")
                if not res2['success']: results['errors'].append(f"PPPoE Disconnect: {res2.get('error')}")

            # Suspend Hotspot
            if customer.service_type in ['hotspot', 'both']:
                # Update Local
                HotspotUser.objects.filter(customer=customer).update(status='disabled')
                
                # Update Router
                username = customer.hotspot_username or customer.username
                res1 = mikrotik.disable_hotspot_user(username)
                res2 = mikrotik.disconnect_hotspot_session(username)
                if customer.hotspot_mac_address:
                    mikrotik.set_hotspot_mac_user(customer.hotspot_mac_address, 'default', disabled=True)
                    # The MAC login's own cookies too, or the device logs
                    # straight back in with them.
                    mikrotik.remove_hotspot_cookie(customer.hotspot_mac_address.upper())
                    mikrotik.disconnect_hotspot_by_mac(customer.hotspot_mac_address)
                
                if not res1['success']: results['errors'].append(f"Hotspot Disable: {res1.get('error')}")
                if not res2['success']: results['errors'].append(f"Hotspot Disconnect: {res2.get('error')}")
                
                # Remove Hotspot Cookies to force re-login
                res3 = mikrotik.remove_hotspot_cookie(username)
                if not res3['success']: logger.warning(f"Failed to remove cookie for {username}: {res3.get('error')}")

            # Suspend Static IP (just disable their bandwidth queue -- there's
            # no auth session to disconnect for a static/manually-configured IP)
            if customer.service_type == 'static':
                res1 = mikrotik.disable_simple_queue(customer.username)
                if not res1['success']: results['errors'].append(f"Static Queue Disable: {res1.get('error')}")
                res2 = mikrotik.remove_ip_binding(f"static-{customer.username}")
                if not res2['success']: results['errors'].append(f"Static IP Binding Remove: {res2.get('error')}")

            if results['errors']:
                logger.error(f"Suspend customer {customer.username} errors: {results['errors']}")
                return {'success': False, 'error': ", ".join(results['errors'])}
            logger.info(f"Suspend customer {customer.username} completed successfully")
            return {'success': True}
            
        except Exception as e:
            logger.error(f"Failed to suspend customer {customer.username}: {str(e)}")
            return {'success': False, 'error': str(e)}

    def activate_customer(self, customer, plan):
        """
        Raises on failure (no active router, or a real push failure on any
        target router) rather than returning a swallow-able error dict --
        Subscription creation is the one moment that's actually supposed to
        mean "this customer is now connected", so a caller creating one
        needs to find out if that didn't actually happen. Callers that want
        best-effort behavior (e.g. a payment already succeeded, activation
        can be retried later) should wrap the call in their own try/except,
        same as apps/payments/services/payment_processor.py already does.
        """
        # Determine target routers: either from plan or fallback to all active
        plan_routers = plan.routers.filter(is_active=True)
        all_routers = Router.objects.filter(is_active=True)
        target_routers = plan_routers if plan_routers.exists() else all_routers
        if is_load_test_customer(customer):
            # Never roam a load test's accounts onto the other routers.
            all_routers = target_routers

        if not all_routers.exists():
            raise Exception('No active router configured')

        from apps.network.services import router_status

        errors = []
        roaming_errors = []
        hotspot_ok, hotspot_errors = [], []

        for router in all_routers:
            customer_hotspot = (customer.service_type in ['hotspot', 'both']) and (plan.service_type in ['hotspot', 'both'])
            # Hotspot access is honored on every router (roaming); other
            # services stay limited to the plan's routers.
            if not customer_hotspot and not target_routers.filter(pk=router.pk).exists():
                continue
            if customer_hotspot and not target_routers.filter(pk=router.pk).exists():
                enable_only_hotspot = True
            else:
                enable_only_hotspot = False
            # Roaming is a bonus on top of the plan's own routers: one
            # remote router being down or slow (it once timed out on every
            # login over a flaky VPN) must not fail -- and roll back -- every
            # hotspot payment on the network. Roaming routers known to be
            # offline are skipped without a connect attempt; a failure on
            # one is logged, not raised. Sync Users puts the account there
            # once it's back.
            if router_status.known_offline(router):
                # Known to be down: don't spend connect timeouts on it. A
                # hotspot account counts like a hotspot failure (fine if
                # another router took it); PPPoE/static on a plan router is
                # a failure -- a paid plan is then kept and retried in the
                # background (apps.billing.activation).
                hotspot_only = enable_only_hotspot or not (
                    customer.service_type in ['pppoe', 'both', 'static'] and plan.service_type in ['pppoe', 'both', 'static'])
                (hotspot_errors if hotspot_only else errors).append(f"{router.name}: offline")
                continue
            mikrotik = MikroTikService(
                host=router.ip_address, username=router.username,
                password=router.password, port=router.port, use_ssl=router.use_ssl
            )

            try:
                # Determine overlapping services
                # Only activate if BOTH Customer and Plan support the service
                enable_pppoe = (customer.service_type in ['pppoe', 'both']) and (plan.service_type in ['pppoe', 'both'])
                enable_hotspot = (customer.service_type in ['hotspot', 'both']) and (plan.service_type in ['hotspot', 'both'])
                enable_static = (customer.service_type == 'static') and (plan.service_type == 'static')

                if enable_pppoe and not enable_only_hotspot:
                    self._activate_pppoe(customer, plan, router, mikrotik)

                if enable_hotspot:
                    try:
                        self._activate_hotspot(customer, plan, router, mikrotik)
                        hotspot_ok.append(router.name)
                    except Exception as e:
                        hotspot_errors.append(f"{router.name}: {str(e)}")

                if enable_static and not enable_only_hotspot:
                    self._activate_static(customer, plan, router, mikrotik)

            except Exception as e:
                (roaming_errors if enable_only_hotspot else errors).append(f"{router.name}: {str(e)}")

        # A hotspot account is the same on every router it's put on, and the
        # customer only needs it where they are. A plan with no routers of
        # its own targets them all, so one slow remote router (Citrix 210
        # over a flaky VPN, timing out on every login) failed and rolled
        # back every hotspot payment. So hotspot activation counts as done
        # if it worked on at least one router; the others are logged, and
        # Sync Users adds the account there once they answer.
        if hotspot_errors and not hotspot_ok:
            errors.extend(hotspot_errors)
        else:
            roaming_errors.extend(hotspot_errors)
        if roaming_errors:
            logger.warning(f"{customer.username} activated without roaming on: {', '.join(roaming_errors)} "
                           f"(Sync Users adds them there later)")
        if errors:
            error_msg = ", ".join(errors)
            logger.error(f"Failed to activate customer {customer.username}: {error_msg}")
            raise Exception(error_msg)

    def _customer_has_fup(self, customer, plan):
        from apps.billing.models import Subscription
        subscription = Subscription.objects.filter(
            customer=customer,
            plan=plan,
            status='active',
            expiry_date__gt=timezone.now(),
        ).order_by('-created_at').first()
        return bool(subscription and subscription.fup_applied)

    def _pppoe_profile_for(self, customer, plan):
        """Which profile a (re)activated PPPoE secret should carry right now:
        the plan-period FUP one if that applies, else the daily-FUP one if
        today's limit was hit, else the plan's own. Re-activations (router
        resync, password change) must not lift a throttle by accident."""
        from apps.billing.models import Subscription
        sub = Subscription.objects.filter(
            customer=customer, plan=plan, status='active', expiry_date__gt=timezone.now(),
        ).order_by('-created_at').first()
        if sub and sub.fup_applied:
            return plan.get_fup_mikrotik_profile()
        if sub and plan.has_daily_fup and sub.daily_fup_date == timezone.localdate():
            return plan.get_daily_fup_mikrotik_profile()
        return plan.mikrotik_profile

    def apply_customer_fup(self, customer, plan, profile_name=None):
        """Apply reduced speeds to this customer's active network account.

        profile_name picks the PPPoE/hotspot profile to move them onto: the
        plan-period FUP profile by default, the "-dfup" one for the daily
        FUP, or the plan's own profile to lift a daily FUP at midnight.
        Static customers always get the plan-period FUP queue (daily FUP is
        PPPoE-only)."""
        profile_name = profile_name or plan.get_fup_mikrotik_profile()
        plan_routers = plan.routers.filter(is_active=True)
        target_routers = plan_routers if plan_routers.exists() else Router.objects.filter(is_active=True)
        all_routers = Router.objects.filter(is_active=True)
        if not all_routers.exists():
            return {'success': False, 'error': 'No active router configured'}
        errors = []

        for router in all_routers:
            customer_hotspot = customer.service_type in ['hotspot', 'both'] and plan.service_type in ['hotspot', 'both']
            if not customer_hotspot and not target_routers.filter(pk=router.pk).exists():
                continue
            enable_only_hotspot = customer_hotspot and not target_routers.filter(pk=router.pk).exists()
            mikrotik = MikroTikService(
                host=router.ip_address,
                username=router.username,
                password=router.password,
                port=router.port,
                use_ssl=router.use_ssl,
            )
            try:
                if customer.service_type in ['pppoe', 'both'] and plan.service_type in ['pppoe', 'both'] and not enable_only_hotspot:
                    self._activate_pppoe(customer, plan, router, mikrotik, profile_name=profile_name)
                if customer_hotspot:
                    self._activate_hotspot(customer, plan, router, mikrotik, profile_name=profile_name)
                if customer.service_type == 'static' and plan.service_type == 'static' and not enable_only_hotspot:
                    self._activate_static(customer, plan, router, mikrotik, fup_applied=True)
            except Exception as e:
                errors.append(f"{router.name}: {e}")

        if errors:
            return {'success': False, 'error': ', '.join(errors)}
        return {'success': True}
    
    def _park_on_portal(self, secret, router, mikrotik):
        """Park an expired PPPoE secret on the renewal portal (see
        services/renew_portal.py). portal_since is kept if they're already
        parked, so the repeated suspend calls an expiry makes don't keep
        changing the link they were sent to."""
        from apps.network.services import renew_portal as rp

        secret.portal_address = rp.portal_address_for(secret.customer_id)
        secret.portal_since = secret.portal_since or timezone.now()
        url = rp.renew_url(router, secret)
        if not url:
            return {'success': False, 'error': f'{router.name} has no portal URL set'}
        res = mikrotik.park_expired_secret(
            secret.username, profile=rp.PROFILE_NAME, address=secret.portal_address,
            rule_comment=rp.rule_comment(secret.customer_id), redirect_url=url,
            fallback_comment=f'{rp.COMMENT_PREFIX} (Fallback)',
        )
        if not res['success']:
            return res
        # Keep the portal's addresses current (Cloudflare can move them);
        # best-effort -- the customer is parked either way.
        sync = mikrotik.sync_portal_list(rp.PORTAL_LIST, rp.portal_entries(router), rp.COMMENT_PREFIX)
        if not sync.get('success'):
            logger.warning(f"Could not refresh the portal address list on {router.name}: {sync.get('error')}")
        secret.status = 'disabled'
        secret.profile = rp.PROFILE_NAME
        secret.synced_to_router = True
        secret.save(update_fields=['portal_address', 'portal_since', 'status', 'profile', 'synced_to_router',
                                   'updated_at'])
        return {'success': True}

    def _unpark_from_portal(self, secret, mikrotik):
        from apps.network.services import renew_portal as rp

        res = mikrotik.unpark_secret(secret.username, rule_comment=rp.rule_comment(secret.customer_id),
                                     remote_address=secret.remote_address)
        if not res['success']:
            # Not fatal: the secret is back on a normal profile either way
            # (outside the parked address list, so unrestricted); the
            # leftover is a stale redirect rule / parked address.
            logger.warning(f"Unparking {secret.username} left router leftovers: {res.get('error')}")
        secret.portal_address = None
        secret.portal_since = None

    def enable_expired_portal(self, router):
        """
        Set up the renewal portal on `router` and turn it on: from now on
        PPPoE customers whose plan runs out are parked on it instead of
        disabled. Customers already expired (secret disabled) are parked
        straight away. Safe to re-run (e.g. after changing the portal URL).
        """
        from apps.network.services import renew_portal as rp

        if not rp.fallback_url(router):
            return {'error': "Set this router's portal URL first (the renewal page is served from the same address)."}
        try:
            pppoe_net = ipaddress.ip_network(router.pppoe_subnet, strict=False)
            expired_net = rp.expired_network()
            others = [ipaddress.ip_network(n, strict=False) for n in (router.pppoe_subnet, router.hotspot_subnet) if n]
        except ValueError as e:
            return {'error': f'Invalid subnet: {e}'}
        clash = [str(n) for n in others if n.overlaps(expired_net)]
        if clash:
            return {'error': f'MIKROTIK_EXPIRED_SUBNET {expired_net} overlaps {", ".join(clash)} on this router; '
                             'set a free subnet in the environment file first.'}

        mikrotik = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                                   port=router.port, use_ssl=router.use_ssl)
        res = mikrotik.apply_expired_portal(
            subnet=str(expired_net), local_address=str(pppoe_net[1]), dns_servers=router.dns_servers,
            rate_limit=settings.MIKROTIK_EXPIRED_RATE_LIMIT, proxy_port=settings.MIKROTIK_EXPIRED_PROXY_PORT,
            portal_hosts=rp.portal_entries(router), fallback_url=rp.fallback_url(router),
            comment_prefix=rp.COMMENT_PREFIX, profile_name=rp.PROFILE_NAME, address_list=rp.ADDRESS_LIST,
            portal_list=rp.PORTAL_LIST, passthrough_hosts=settings.MIKROTIK_EXPIRED_PASSTHROUGH_HOSTS,
        )
        if not res.get('success'):
            return {'error': res.get('error')}
        router.expired_portal_enabled = True
        router.save(update_fields=['expired_portal_enabled'])

        report = list(res['report'])
        parked, failed = 0, []
        # Already-expired customers not yet on the portal, plus those already
        # on it -- a re-run refreshes their redirect rule too (e.g. after a
        # portal URL change); their link stays the same (portal_since kept).
        from django.db.models import Q
        waiting = PPPoESecret.objects.filter(router=router).filter(
            Q(status='disabled', portal_address__isnull=True, customer__status='expired')
            | Q(portal_address__isnull=False)
        ).select_related('customer')
        for secret in waiting:
            r = self._park_on_portal(secret, router, mikrotik)
            if r['success']:
                parked += 1
            else:
                failed.append(f"{secret.username}: {r.get('error')}")
        report.append(f'{parked} expired customer(s) on the portal (moved there or refreshed)')
        return {'success': True, 'report': report, 'failed': failed}

    # Factory reset keeping the portal's access (RouterViewSet.factory_reset).
    AFTER_RESET_SCRIPT = 'isp-after-reset.rsc'
    PORTAL_ACCESS_PREFIX = 'ISP Billing - Portal Access'  # same comments as the reset guide's Step 1
    PORTAL_ACCESS_SOURCES = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')

    @staticmethod
    def _rsc_quote(value):
        return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$') + '"'

    MGMT_BRIDGE = 'management_bridge'
    MGMT_PREFIX = 'ISP Billing - Management'

    def validate_management_subnet(self, router, value):
        """The management network typed on reset: an IPv4 private network
        between /16 and /29 that doesn't clash with the router's own
        subnets or its WAN address. Returns (network, error)."""
        from apps.network.services import renew_portal as rp
        try:
            net = ipaddress.ip_network((value or '').strip(), strict=False)
        except ValueError:
            return None, 'Enter the management network like 192.168.88.0/24.'
        if net.version != 4 or not net.is_private or not 16 <= net.prefixlen <= 29:
            return None, 'Use a private IPv4 network between /16 and /29, e.g. 192.168.88.0/24.'
        others = [('hotspot', router.hotspot_subnet), ('PPPoE', router.pppoe_subnet),
                  ('renewal portal', settings.MIKROTIK_EXPIRED_SUBNET)]
        for label, other in others:
            try:
                if other and net.overlaps(ipaddress.ip_network(other, strict=False)):
                    return None, f'{net} overlaps the {label} network ({other}).'
            except ValueError:
                continue
        try:
            if ipaddress.ip_address(router.ip_address) in net:
                return None, f"{net} contains the router's WAN address {router.ip_address}; pick another network."
        except ValueError:
            pass
        return net, None

    def build_after_reset_script(self, wan, wan_interface, script_path, mgmt_net):
        """
        The script a reset router runs on its empty configuration:

        - no default bridge / DHCP server / pool (a no-defaults reset has
          none; removed anyway in case the reset kept them);
        - internet automatic: a DHCP client on the WAN;
        - `management_bridge` with every other ethernet port, the first
          address of `mgmt_net`, a DHCP server for the rest, and the
          router answering DNS for it (closed to the WAN, so it isn't an
          open resolver) plus NAT out to the internet. Provision later
          moves every port but ether2 (ether3 and up, SFP, Wi-Fi) to the
          hotspot bridge, leaving ether2 here for management;
        - the reset guide's Step 1 portal-access rules and services;
        - the router's WireGuard tunnels with their addresses, routes and
          firewall/NAT rules (_wireguard_restore_lines), so a remote router
          reached over a VPN comes back on it.

        Then it deletes itself. Users survive the reset on their own
        (keep-users), including the portal's login.
        """
        q = self._rsc_quote
        gateway = mgmt_net[1]
        first = mgmt_net[10] if mgmt_net.num_addresses > 16 else mgmt_net[2]
        last = mgmt_net[-2]
        mgmt = lambda tag: q(f'{self.MGMT_PREFIX} ({tag})')
        lines = [
            '# Written by the ISP billing portal before a factory reset. Runs once on the',
            '# empty configuration so the portal can reach this router again, then',
            '# deletes itself. Next: Provision, Sync Profiles, Sync Users in the portal.',
            ':delay 15s',
            ':do { /ip dhcp-server network remove [find] } on-error={}',
            ':do { /ip dhcp-server remove [find] } on-error={}',
            ':do { /ip pool remove [find] } on-error={}',
            ':do { /interface bridge port remove [find] } on-error={}',
            ':do { /interface bridge remove [find] } on-error={}',
            f'/system identity set name={q(wan["identity"] or "MikroTik")}',
            '/system clock set time-zone-name=Africa/Nairobi',
            # A correct clock before the tunnels: most MikroTiks have no
            # battery clock, and a WireGuard server silently ignores
            # handshakes stamped earlier than the last one it accepted --
            # a router back on a wrong date never reconnects (seen on
            # Citrix 210, 12 days behind). The tunnel retries on its own
            # once NTP has set the time.
            ':do { /system ntp client set enabled=yes servers=time.cloudflare.com,pool.ntp.org } on-error={}',
            *self._wireguard_restore_lines(wan.get('wireguard') or {}),
            # Internet: automatic.
            f'/ip dhcp-client add interface={wan_interface} disabled=no use-peer-dns=yes add-default-route=yes '
            f'comment={q(self.PORTAL_ACCESS_PREFIX + " (WAN DHCP)")}',
            # Management network.
            f'/interface bridge add name={self.MGMT_BRIDGE} comment={mgmt("bridge")}',
            f':foreach i in=[/interface ethernet find where name!="{wan_interface}"] do={{ '
            f'/interface bridge port add bridge={self.MGMT_BRIDGE} interface=[/interface ethernet get $i name] '
            f'comment={mgmt("port")} }}',
            f'/ip address add address={gateway}/{mgmt_net.prefixlen} interface={self.MGMT_BRIDGE} '
            f'comment={mgmt("address")}',
            f'/ip pool add name=management_pool ranges={first}-{last} comment={mgmt("pool")}',
            f'/ip dhcp-server add name=management_dhcp interface={self.MGMT_BRIDGE} address-pool=management_pool '
            f'lease-time=1d disabled=no',
            f'/ip dhcp-server network add address={mgmt_net} gateway={gateway} dns-server={gateway} '
            f'comment={mgmt("dhcp")}',
            '/ip dns set allow-remote-requests=yes servers=8.8.8.8,1.1.1.1',
            f'/ip firewall nat add chain=srcnat src-address={mgmt_net} out-interface={wan_interface} '
            f'action=masquerade comment={mgmt("NAT")}',
        ]
        ports = f'{wan["api_port"]},{wan["api_ssl_port"]},8291,22'
        for net in self.PORTAL_ACCESS_SOURCES:
            lines.append(f'/ip firewall filter add chain=input in-interface={wan_interface} src-address={net} '
                         f'protocol=tcp dst-port={ports} action=accept '
                         f'comment={q(f"{self.PORTAL_ACCESS_PREFIX} [{net}]")}')
        lines.append(f'/ip firewall filter add chain=input in-interface={wan_interface} protocol=icmp action=accept '
                     f'comment={q(self.PORTAL_ACCESS_PREFIX + " (ping)")}')
        for proto in ('udp', 'tcp'):
            lines.append(f'/ip firewall filter add chain=input in-interface={wan_interface} protocol={proto} '
                         f'dst-port=53 action=drop comment={mgmt(f"no DNS from WAN {proto}")}')
        for service, port in (('api', wan['api_port']), ('api-ssl', wan['api_ssl_port']), ('winbox', None),
                              ('ssh', None)):
            extra = f' port={port}' if port else ''
            lines.append(f':do {{ /ip service set {service} disabled=no{extra} }} on-error={{}}')
        lines.append(f'/file remove [find where name={q(script_path)}]')
        return '\n'.join(lines) + '\n'

    def _wireguard_restore_lines(self, wg):
        """
        Script lines rebuilding the router's WireGuard tunnels as they were
        (MikroTikService._read_wireguard): interface with its own private
        key (so the VPN server still knows it), peers, addresses, routes,
        and the firewall/NAT rules naming the tunnel. They come before every
        other firewall rule, so a "let the VPN in" accept stays on top as
        it was. Each line is wrapped so one that RouterOS rejects is logged
        and skipped rather than ending the script -- the rest of it is what
        brings the router back.
        """
        q = self._rsc_quote

        def args(row, fields):
            # disabled is printed as true/false; only a disabled row says so.
            out = [f'{f}={q(row[f])}' for f in fields if f != 'disabled' and row.get(f) not in (None, '')]
            if 'disabled' in fields and str(row.get('disabled', '')).lower() in ('true', 'yes'):
                out.append('disabled=yes')
            return ' '.join(out)

        def safe(command, what):
            return f':do {{ {command} }} on-error={{ :log warning {q("ISP after-reset: could not restore " + what)} }}'

        lines = []
        for i in wg.get('interfaces', []):
            lines.append(safe(f'/interface wireguard add {args(i, ("name", "private-key", "listen-port", "mtu", "disabled", "comment"))}',
                              f'WireGuard {i.get("name")}'))
        for p in wg.get('peers', []):
            lines.append(safe('/interface wireguard peers add ' + args(p, (
                'interface', 'public-key', 'preshared-key', 'endpoint-address', 'endpoint-port', 'allowed-address',
                'persistent-keepalive', 'disabled', 'comment')), f'WireGuard peer on {p.get("interface")}'))
        for a in wg.get('addresses', []):
            lines.append(safe(f'/ip address add {args(a, ("address", "interface", "disabled", "comment"))}',
                              f'address {a.get("address")}'))
        for r in wg.get('routes', []):
            lines.append(safe(f'/ip route add {args(r, ("dst-address", "gateway", "distance", "disabled", "comment"))}',
                              f'route {r.get("dst-address")}'))
        fields = MikroTikService.WIREGUARD_RULE_FIELDS
        for table in ('filter', 'nat'):
            for r in wg.get(table, []):
                lines.append(safe(f'/ip firewall {table} add {args(r, fields)}', f'firewall {table} rule'))
        return lines

    def _wireguard_clash(self, wg, mgmt_net):
        """The management network must not take over a network the router
        reaches through its tunnel (e.g. the ISP system's LAN): the
        connected route would win and the portal couldn't reach it."""
        for row, key in [(a, 'address') for a in wg.get('addresses', [])] + \
                        [(r, 'dst-address') for r in wg.get('routes', [])]:
            try:
                net = ipaddress.ip_network(row.get(key) or '', strict=False)
            except ValueError:
                continue
            if net.version == 4 and net.prefixlen > 0 and net.overlaps(mgmt_net):
                return f'{mgmt_net} overlaps {net}, which this router reaches over WireGuard; pick another network.'
        return None

    def factory_reset_router(self, router, management_subnet):
        """
        Reset `router` to an empty configuration while keeping what the
        portal needs to reach it: its users and the portal-access rules
        from the reset guide, re-created by a script the router runs after
        the reset, which also sets internet to automatic and builds the
        management network on `management_subnet`
        (build_after_reset_script). The hotspot folder is deleted so
        the next Provision starts clean. A full configuration backup is
        saved first, and nothing happens if it can't be.

        Afterwards the router has none of what Provision and the syncs put
        on it, so the records that said it did are reset too: it's
        unprovisioned, its secrets/users unsynced, its sessions gone, and
        parked renewal-portal customers waiting to be parked again.
        """
        from apps.backups.routers import backup_router
        from apps.network.models import ActiveSession, StaticQueueCounter
        from apps.network.services import router_status

        mgmt_net, error = self.validate_management_subnet(router, management_subnet)
        if error:
            return {'error': error}
        if router_status.known_offline(router):
            return {'error': f'{router.name} is offline; it must be reachable to reset it.'}
        backup = backup_router(router)
        # Any error, not just ok=False: ok only says the settings dump was
        # saved, and a backup that broke after that (it once did, on a
        # hotspot image in the file list) must not let a reset through.
        if not backup['ok'] or backup.get('error'):
            return {'error': f"Could not back up {router.name} first, so nothing was changed: "
                             f"{backup.get('error') or 'backup failed'}"}
        saved = self._save_reset_backup(router, backup)

        mikrotik = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                                   port=router.port, use_ssl=router.use_ssl)
        wan_interface = settings.MIKROTIK_WAN_INTERFACE
        wan = mikrotik.read_wan_setup(wan_interface)
        if not wan.get('success'):
            return {'error': f"Could not read the router's WAN setup, so nothing was changed: {wan.get('error')}"}
        wg = wan.get('wireguard') or {}
        if wg.get('error'):
            return {'error': f"Nothing was changed: {wg['error']}."}
        clash = self._wireguard_clash(wg, mgmt_net)
        if clash:
            return {'error': clash}
        script_path = ('flash/' if wan['has_flash'] else '') + self.AFTER_RESET_SCRIPT
        script = self.build_after_reset_script(wan, wan_interface, script_path, mgmt_net)
        res = mikrotik.factory_reset_keeping_access(script_path, script)
        if not res.get('success'):
            return {'error': f"Reset not started: {res.get('error')}"}

        router.provisioned = False
        router.provisioned_at = None
        router.expired_portal_enabled = False
        router.last_user_sync = None
        router.save(update_fields=['provisioned', 'provisioned_at', 'expired_portal_enabled', 'last_user_sync'])
        PPPoESecret.objects.filter(router=router).update(synced_to_router=False, portal_address=None,
                                                          portal_since=None)
        HotspotUser.objects.filter(router=router).update(synced_to_router=False)
        ActiveSession.objects.filter(router=router).delete()
        StaticQueueCounter.objects.filter(router=router).delete()
        logger.info(f"{router.name} factory reset (users and portal access kept); backup in {saved}")
        return {
            'success': True,
            'backup': saved,
            # The WAN is automatic (DHCP) after the reset; a static one may
            # come back on another address unless the uplink reserves it.
            'was_static_wan': ', '.join(wan['addresses']) if not wan['dhcp'] and wan['addresses'] else '',
            'management': f'{mgmt_net[1]} on {mgmt_net}',
            'hotspot_files_removed': res.get('hotspot_files_removed', 0),
            'wireguard_kept': ', '.join(i.get('name', '') for i in wg.get('interfaces', [])),
        }

    @staticmethod
    def _save_reset_backup(router, backup):
        """The pre-reset backup, kept in the backup volume next to the
        scheduled backups (BACKUP_DIR/router-resets/...)."""
        import re as _re
        from apps.backups.runner import backup_dir
        stamp = timezone.localtime().strftime('%Y%m%d-%H%M%S')
        slug = _re.sub(r'[^a-z0-9]+', '-', router.name.lower()).strip('-') or 'router'
        folder = backup_dir() / 'router-resets' / f'{slug}-{router.pk}-{stamp}'
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in backup['files'].items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(data)
        return str(folder)

    def disable_expired_portal(self, router):
        """Turn the renewal portal off on `router`: parked customers go back
        to a plain disabled secret, then the router-side setup is removed."""
        from apps.network.services import renew_portal as rp

        mikrotik = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                                   port=router.port, use_ssl=router.use_ssl)
        failed = []
        for secret in PPPoESecret.objects.filter(router=router, portal_address__isnull=False):
            self._unpark_from_portal(secret, mikrotik)
            # Off the portal profile (so it can be removed); a renewal sets
            # the plan's profile again.
            res = mikrotik.update_pppoe_secret(secret.username, profile='default', disabled='yes')
            if not res['success']:
                failed.append(f"{secret.username}: {res.get('error')}")
            mikrotik.disconnect_pppoe_session(secret.username)
            secret.profile = 'default'
            secret.save(update_fields=['portal_address', 'portal_since', 'profile', 'updated_at'])
        res = mikrotik.remove_expired_portal(comment_prefix=rp.COMMENT_PREFIX, profile_name=rp.PROFILE_NAME,
                                             proxy_port=settings.MIKROTIK_EXPIRED_PROXY_PORT)
        router.expired_portal_enabled = False
        router.save(update_fields=['expired_portal_enabled'])
        if not res.get('success'):
            return {'error': res.get('error'), 'failed': failed}
        return {'success': True, 'removed_count': res['removed_count'], 'notes': res['notes'], 'failed': failed}

    def _activate_pppoe(self, customer, plan, router, mikrotik, profile_name=None):
        profile_name = profile_name or self._pppoe_profile_for(customer, plan)
        pppoe_secret, created = PPPoESecret.objects.get_or_create(
            customer=customer,
            defaults={
                'router': router,
                'username': customer.pppoe_username or customer.username,
                'password': customer.pppoe_password or customer.username,
                'profile': profile_name,
                'status': 'enabled'
            }
        )
        
        # Ensure we sync to router regardless of whether created locally or not
        # If created locally, we definitely add.
        # If existing locally, we update. BUT if missing on router, update fails, so we must add.

        # needs_update tracks whether anything *locally recorded* changed --
        # used below to decide whether to interrupt an already-connected
        # session. It must NOT be used to skip the router push itself: local
        # DB state can drift from what's actually on the router (a prior
        # sync failure, a manual change on the router, an expiry/resubscribe
        # cycle, etc), so every activation always re-confirms the enabled
        # state on the router rather than trusting the local record.
        needs_update = False
        if not created:
             if pppoe_secret.profile != profile_name:
                 needs_update = True
             if pppoe_secret.password != (customer.pppoe_password or customer.username):
                 needs_update = True
             # If status was disabled locally, we need to re-enable
             if pppoe_secret.status != 'enabled':
                 needs_update = True

        success = False
        error = None
        if not created:
            # Try updating first
            res = mikrotik.update_pppoe_secret(
                username=pppoe_secret.username,
                profile=profile_name,
                password=customer.pppoe_password or customer.username,
                disabled='no'
            )
            if res['success']:
                success = True
            elif 'not found' in res.get('error', '').lower():
                # It's missing on router, so let's fall through to add it
                created = True
            else:
                error = res.get('error')
                logger.error(f"Failed to update PPPoE secret: {error}")

        if created:
            res = mikrotik.add_pppoe_secret(
                username=pppoe_secret.username,
                password=customer.pppoe_password or customer.username,
                profile=profile_name
            )
            if res['success']:
                success = True
            else:
                error = res.get('error')
                logger.error(f"Failed to add PPPoE secret: {error}")

        # Only record the customer as synced -- and only overwrite the
        # locally-recorded profile/password/status -- if the router actually
        # confirmed it. Recording success regardless of what the router said
        # is exactly how a customer ends up silently uncapped: their secret
        # keeps referencing (or falls back to) a profile that was never
        # actually applied, while the app believes activation succeeded.
        if not success:
            pppoe_secret.router = router
            pppoe_secret.synced_to_router = False
            pppoe_secret.save()
            raise Exception(f"Failed to activate PPPoE for {customer.username}: {error}")

        if not created:
            pppoe_secret.profile = profile_name
            pppoe_secret.password = customer.pppoe_password or customer.username
            pppoe_secret.status = 'enabled'

        # Back from the renewal portal: drop its redirect and parked address.
        # needs_update forces the reconnect below, which is what actually
        # moves the customer off the walled-off session.
        if pppoe_secret.portal_address:
            self._unpark_from_portal(pppoe_secret, mikrotik)
            needs_update = True

        pppoe_secret.router = router
        pppoe_secret.synced_to_router = True
        pppoe_secret.save()

        # Only interrupt an existing session if something actually changed
        # (or we just (re)created the secret) -- otherwise leave an
        # already-working connection alone.
        if needs_update or created:
            mikrotik.disconnect_pppoe_session(pppoe_secret.username)
    
    def push_pppoe_secret(self, pppoe_secret, previous_username=None):
        """
        Push a PPPoESecret's current username/password/profile/status to its
        router -- used after a manual edit (Django admin), which otherwise
        only changes the database. previous_username is the name the router
        knows it by, if the edit renamed it. Kicks the live session so the
        new credentials/profile take effect instead of waiting for a
        reconnect. Returns {'success': bool, 'error'?: str}.
        """
        router = pppoe_secret.router
        if not router:
            return {'success': False, 'error': 'no router assigned to this secret'}

        mikrotik = MikroTikService(
            host=router.ip_address, username=router.username,
            password=router.password, port=router.port, use_ssl=router.use_ssl
        )
        lookup = previous_username or pppoe_secret.username
        # A parked (renewal portal) secret is 'disabled' for billing but must
        # stay enabled on the router, or the customer can't reach the portal.
        disabled = 'no' if pppoe_secret.status == 'enabled' or pppoe_secret.portal_address else 'yes'
        res = mikrotik.update_pppoe_secret(
            lookup, name=pppoe_secret.username, password=pppoe_secret.password,
            profile=pppoe_secret.profile, disabled=disabled,
        )
        if not res['success'] and 'not found' in res.get('error', '').lower():
            res = mikrotik.add_pppoe_secret(pppoe_secret.username, pppoe_secret.password, pppoe_secret.profile)
            if res['success'] and disabled == 'yes':
                res = mikrotik.disable_pppoe_secret(pppoe_secret.username)

        PPPoESecret.objects.filter(pk=pppoe_secret.pk).update(synced_to_router=res['success'])
        if res['success']:
            mikrotik.disconnect_pppoe_session(lookup)
        else:
            logger.error(f"Failed to push PPPoE secret {pppoe_secret.username} to {router.name}: {res.get('error')}")
        return res

    def update_pppoe_credentials(self, customer, username, password):
        """
        Change a customer's PPPoE login everywhere it lives: the Customer
        fields (what the frontend shows and activation reads) and, if they
        already have a PPPoESecret, that record and the router. Returns
        push_pppoe_secret's result, or {'success': True, 'synced': False}
        when the customer was never activated on a router -- their next
        activation will simply use the new values.
        """
        customer.pppoe_username = username
        customer.pppoe_password = password
        customer.save(update_fields=['pppoe_username', 'pppoe_password'])

        secret = PPPoESecret.objects.select_related('router').filter(customer=customer).first()
        if not secret:
            return {'success': True, 'synced': False}
        previous_username = secret.username
        secret.username = username or customer.username
        secret.password = password or customer.username
        secret.save(update_fields=['username', 'password'])
        result = {**self.push_pppoe_secret(secret, previous_username=previous_username), 'synced': True}
        # Their router must get the new login too, or it dials with the
        # old one and they're offline: queued for the one linked over
        # TR-069 (see apps.tr069), if any.
        from apps.tr069.models import CPEDevice
        if CPEDevice.objects.filter(customer=customer).exists():
            from django.db import transaction
            from apps.tr069.tasks import push_pppoe_for_customer
            transaction.on_commit(lambda: _queue(push_pppoe_for_customer, customer.pk))
        return result

    def _activate_hotspot(self, customer, plan, router, mikrotik, profile_name=None):
        profile_name = profile_name or (
            plan.get_fup_mikrotik_profile() if self._customer_has_fup(customer, plan) else plan.mikrotik_profile
        )
        hotspot_user, created = HotspotUser.objects.get_or_create(
            customer=customer,
            defaults={
                'router': router,
                'username': customer.hotspot_username or customer.username,
                'password': customer.hotspot_password or customer.username,
                'profile': profile_name,
                'mac_address': customer.hotspot_mac_address,
                'status': 'enabled'
            }
        )

        # needs_update tracks whether anything *locally recorded* changed --
        # used below to decide whether to interrupt an already-connected
        # session. It must NOT be used to skip the router push itself: local
        # DB state can drift from what's actually on the router (a prior
        # sync failure, a manual change on the router, an expiry/resubscribe
        # cycle, etc), so every activation always re-confirms the enabled
        # state on the router rather than trusting the local record.
        needs_update = False
        if not created:
            if hotspot_user.profile != profile_name:
                needs_update = True
            if hotspot_user.password != (customer.hotspot_password or customer.username):
                needs_update = True
            current_mac = hotspot_user.mac_address or ''
            target_mac = customer.hotspot_mac_address or ''
            if current_mac != target_mac:
                needs_update = True
            if hotspot_user.status != 'enabled':
                needs_update = True

        success = False
        error = None
        if not created:
             res = mikrotik.update_hotspot_user(
                username=hotspot_user.username,
                     profile=profile_name,
                password=customer.hotspot_password or customer.username,
                disabled='no',
                mac_address=customer.hotspot_mac_address or ''
            )
             if res['success']:
                 success = True
             elif 'not found' in res.get('error', '').lower():
                 created = True
             else:
                 error = res.get('error')
                 logger.error(f"Failed to update Hotspot user: {error}")

        if created:
            res = mikrotik.add_hotspot_user(
                username=hotspot_user.username,
                password=hotspot_user.password,
                profile=profile_name,
                mac_address=hotspot_user.mac_address or ''
            )
            if res['success']:
                success = True
            else:
                error = res.get('error')
                logger.error(f"Failed to add Hotspot user: {error}")

        # Only record the customer as synced -- and only overwrite the
        # locally-recorded profile/password/status -- if the router actually
        # confirmed it. Recording success regardless of what the router said
        # is exactly how a customer ends up silently uncapped: their user
        # keeps referencing (or falls back to) a profile that was never
        # actually applied, while the app believes activation succeeded.
        if not success:
            hotspot_user.router = router
            hotspot_user.synced_to_router = False
            hotspot_user.save()
            raise Exception(f"Failed to activate Hotspot for {customer.username}: {error}")

        if not created:
            hotspot_user.profile = profile_name
            hotspot_user.password = customer.hotspot_password or customer.username
            hotspot_user.status = 'enabled'
            if customer.hotspot_mac_address:
                hotspot_user.mac_address = customer.hotspot_mac_address

        hotspot_user.router = router
        hotspot_user.synced_to_router = True
        hotspot_user.save()

        # Only interrupt an existing session if something actually changed
        # (or we just (re)created the user) -- otherwise leave an
        # already-working connection alone.
        if customer.hotspot_mac_address:
            mikrotik.ensure_hotspot_mac_login()
            res_mac = mikrotik.set_hotspot_mac_user(customer.hotspot_mac_address, profile_name)
            if not res_mac['success']:
                logger.error(f"{router.name}: MAC login user failed for {customer.username}: {res_mac.get('error')}")
            else:
                mikrotik.reset_unauthorized_hotspot_host(customer.hotspot_mac_address)

        if needs_update or created:
            mikrotik.disconnect_hotspot_session(hotspot_user.username)
            if customer.hotspot_mac_address:
                mikrotik.disconnect_hotspot_by_mac(customer.hotspot_mac_address)

    def _activate_static(self, customer, plan, router, mikrotik, fup_applied=None):
        """
        Static IP customers have no PPPoE/Hotspot auth -- their IP is
        configured manually (or by a technician on-site), so "activation"
        is just enforcing the plan's speed via a Simple Queue targeting
        that fixed address.
        """
        if not customer.static_ip_address:
            raise ValueError(f"{customer.username} has service_type='static' but no static_ip_address set")

        if fup_applied is None:
            fup_applied = self._customer_has_fup(customer, plan)
        upload_speed = plan.fup_upload_speed if fup_applied else plan.upload_speed
        download_speed = plan.fup_download_speed if fup_applied else plan.download_speed
        rate_limit = f"{upload_speed}M/{download_speed}M"
        res = mikrotik.add_simple_queue(
            name=customer.username,
            target=f"{customer.static_ip_address}/32",
            max_limit=rate_limit,
            comment=f"ISP Billing - {plan.name}",
        )
        if not res['success']:
            raise Exception(res.get('error'))

        binding = mikrotik.add_ip_binding_bypass(
            customer.static_ip_address, comment=f"static-{customer.username}"
        )
        if not binding['success']:
            raise Exception(f"IP binding failed: {binding.get('error')}")

    def sync_static_plan(self, plan, router, mikrotik):
        """Push a static plan's current speed to each active static customer's queue."""
        from apps.billing.models import Subscription
        synced, failed = [], []
        subscriptions = Subscription.objects.filter(
            plan=plan, status='active', expiry_date__gt=timezone.now(), customer__service_type='static',
        ).select_related('customer')
        for subscription in subscriptions:
            customer = subscription.customer
            try:
                self._activate_static(customer, plan, router, mikrotik)
                synced.append(customer.username)
            except Exception as e:
                failed.append(f"{customer.username}: {e}")
        return {'success': synced, 'failed': failed}

    def sync_all_profiles(self, router=None):
        from apps.billing.models import BillingPlan
        results = {'success': [], 'failed': []}
        plans = BillingPlan.objects.filter(is_active=True)
        router = router or Router.objects.filter(is_active=True).first()
        if not router: return {'error': 'No active router configured'}
        mikrotik = MikroTikService(
            host=router.ip_address, username=router.username,
            password=router.password, port=router.port, use_ssl=router.use_ssl
        )
        pppoe_gateway = None
        try:
            pppoe_gateway = str(ipaddress.ip_network(router.pppoe_subnet, strict=False)[1])
        except ValueError:
            logger.error(f"{router.name}: invalid pppoe_subnet {router.pppoe_subnet!r}, leaving PPPoE profiles' local-address unset")
        for plan in plans:
            rate_limit = f"{plan.upload_speed}M/{plan.download_speed}M"
            if plan.service_type in ['pppoe', 'both']:
                res = mikrotik.update_pppoe_profile(plan.mikrotik_profile, rate_limit, remote_address='pppoe_pool', local_address=pppoe_gateway)
                if not res['success'] and 'not found' in res.get('error', ''):
                    res = mikrotik.add_pppoe_profile(plan.mikrotik_profile, rate_limit, remote_address='pppoe_pool', local_address=pppoe_gateway)
                if res['success']: results['success'].append(f"PPPoE: {plan.name}")
                else: results['failed'].append(f"PPPoE: {plan.name} - {res.get('error')}")
                if plan.fup_limit_gb is not None:
                    fup_profile = plan.get_fup_mikrotik_profile()
                    fup_rate = f"{plan.fup_upload_speed}M/{plan.fup_download_speed}M"
                    fup_res = mikrotik.update_pppoe_profile(fup_profile, fup_rate, remote_address='pppoe_pool', local_address=pppoe_gateway)
                    if not fup_res['success'] and 'not found' in fup_res.get('error', ''):
                        fup_res = mikrotik.add_pppoe_profile(fup_profile, fup_rate, remote_address='pppoe_pool', local_address=pppoe_gateway)
                    if fup_res['success']: results['success'].append(f"PPPoE FUP: {plan.name}")
                    else: results['failed'].append(f"PPPoE FUP: {plan.name} - {fup_res.get('error')}")
                if plan.has_daily_fup:
                    dfup_profile = plan.get_daily_fup_mikrotik_profile()
                    dfup_rate = f"{plan.daily_fup_upload_speed}M/{plan.daily_fup_download_speed}M"
                    dfup_res = mikrotik.update_pppoe_profile(dfup_profile, dfup_rate, remote_address='pppoe_pool', local_address=pppoe_gateway)
                    if not dfup_res['success'] and 'not found' in dfup_res.get('error', ''):
                        dfup_res = mikrotik.add_pppoe_profile(dfup_profile, dfup_rate, remote_address='pppoe_pool', local_address=pppoe_gateway)
                    if dfup_res['success']: results['success'].append(f"PPPoE daily FUP: {plan.name}")
                    else: results['failed'].append(f"PPPoE daily FUP: {plan.name} - {dfup_res.get('error')}")
            if plan.service_type in ['hotspot', 'both']:
                res = mikrotik.update_hotspot_profile(plan.mikrotik_profile, rate_limit)
                if not res['success'] and 'not found' in res.get('error', ''):
                    res = mikrotik.add_hotspot_profile(plan.mikrotik_profile, rate_limit)
                if res['success']: results['success'].append(f"Hotspot: {plan.name}")
                else: results['failed'].append(f"Hotspot: {plan.name} - {res.get('error')}")
                if plan.fup_limit_gb is not None:
                    fup_profile = plan.get_fup_mikrotik_profile()
                    fup_rate = f"{plan.fup_upload_speed}M/{plan.fup_download_speed}M"
                    fup_res = mikrotik.update_hotspot_profile(fup_profile, fup_rate)
                    if not fup_res['success'] and 'not found' in fup_res.get('error', ''):
                        fup_res = mikrotik.add_hotspot_profile(fup_profile, fup_rate)
                    if fup_res['success']: results['success'].append(f"Hotspot FUP: {plan.name}")
                    else: results['failed'].append(f"Hotspot FUP: {plan.name} - {fup_res.get('error')}")
            if plan.service_type == 'static':
                plan_routers = plan.routers.filter(is_active=True)
                if not plan_routers.exists() or plan_routers.filter(pk=router.pk).exists():
                    static = self.sync_static_plan(plan, router, mikrotik)
                    results['success'].extend(f"Static: {name}" for name in static['success'])
                    results['failed'].extend(f"Static: {err}" for err in static['failed'])
        refreshed = mikrotik.refresh_hotspot_sessions()
        if refreshed.get('refreshed'):
            results['success'].append(f"Reconnected {len(refreshed['refreshed'])} session(s) to apply new speeds")
        return results

    def sync_all_users(self, router=None):
        if router is None:
            routers = list(Router.objects.filter(is_active=True))
            if not routers:
                return {'error': 'No active router configured'}
            merged = {'success': [], 'failed': []}
            for r in routers:
                res = self.sync_all_users(router=r)
                merged['success'] += [f"{r.name}: {s}" for s in res.get('success', [])]
                merged['failed'] += [f"{r.name}: {s}" for s in res.get('failed', [])]
            return merged

        from apps.billing.models import Subscription
        results = {'success': [], 'failed': []}
        active_subs = Subscription.objects.filter(status='active', expiry_date__gt=timezone.now())
        plan_scoped = lambda plan: (not plan.routers.filter(is_active=True).exists()
                                    or plan.routers.filter(pk=router.pk).exists())
        mikrotik = MikroTikService(
            host=router.ip_address, username=router.username, 
            password=router.password, port=router.port, use_ssl=router.use_ssl
        )
        for sub in active_subs:
            customer = sub.customer
            plan = sub.plan
            try:
                # Both customer AND plan must support the service -- a
                # customer.service_type='both' on a hotspot-ONLY plan must
                # not attempt PPPoE activation using that plan's (hotspot)
                # mikrotik_profile, same requirement activate_customer
                # already enforces.
                if customer.service_type in ['pppoe', 'both'] and plan.service_type in ['pppoe', 'both'] and plan_scoped(plan):
                    self._activate_pppoe(customer, plan, router, mikrotik)
                    results['success'].append(f"PPPoE: {customer.username}")
                if customer.service_type in ['hotspot', 'both'] and plan.service_type in ['hotspot', 'both']:
                    self._activate_hotspot(customer, plan, router, mikrotik)
                    results['success'].append(f"Hotspot: {customer.username}")
                if customer.service_type == 'static' and plan.service_type == 'static' and plan_scoped(plan):
                    self._activate_static(customer, plan, router, mikrotik)
                    results['success'].append(f"Static: {customer.username}")
            except Exception as e:
                results['failed'].append(f"{customer.username}: {str(e)}")
        return results

    def snapshot_router(self, router, username=None, password=None):
        """
        Read-only capture of whatever currently occupies the resources
        `provision_router` is about to write to, so there's a record to
        manually roll back to if a provisioning run needs undoing.

        username/password, if given, override the router's stored
        credentials for this call only (they are not persisted here).
        """
        interface = settings.MIKROTIK_PROVISION_INTERFACE
        mikrotik = MikroTikService(
            host=router.ip_address, username=username or router.username,
            password=password or router.password, port=router.port, use_ssl=router.use_ssl
        )
        listed = mikrotik.list_interfaces()
        res = mikrotik.get_provisioning_snapshot(
            interface=interface,
            pool_names=['hotspot_pool', 'pppoe_pool'],
            profile_names=['default', 'hotspot_profile'],
            bridge_ports=self.provision_bridge_ports(listed.get('interfaces') or []),
        )
        if res.get('success'):
            router.pre_provision_snapshot = res['snapshot']
            router.pre_provision_snapshot_at = timezone.now()
            router.save(update_fields=['pre_provision_snapshot', 'pre_provision_snapshot_at'])
        return res

    # Interface types that are a real port a customer can be on (RouterOS
    # reports SFP cages as "ether"; "wlan" is the old wireless package,
    # "wifi" the new one).
    PHYSICAL_PORT_TYPES = ('ether', 'wlan', 'wifi', 'wifiwave2')

    @staticmethod
    def _port_sort_key(name):
        import re as _re
        m = _re.match(r'^([a-z-]*?)(\d+)', name or '')
        kind = {'ether': 0, 'sfp': 1, 'sfp-sfpplus': 1, 'combo': 1, 'wlan': 2, 'wifi': 2}.get(m.group(1) if m else '', 3)
        return (kind, m.group(1) if m else name, int(m.group(2)) if m else 0)

    def provision_bridge_ports(self, interfaces):
        """
        The ports provisioning puts on the hotspot bridge, from the
        router's own interface list: every physical port except the
        internet one (ether1) and the management one(s) (ether2) --
        ether3 up to however many the model has, SFP and Wi-Fi included.
        A fixed MIKROTIK_PROVISION_BRIDGE_PORTS overrides this (only the
        listed ports that exist).
        """
        names = {i.get('name') for i in interfaces}
        if settings.MIKROTIK_PROVISION_BRIDGE_PORTS:
            return [p for p in settings.MIKROTIK_PROVISION_BRIDGE_PORTS if not names or p in names]
        keep = {settings.MIKROTIK_WAN_INTERFACE, *settings.MIKROTIK_MANAGEMENT_PORTS}
        ports = [i['name'] for i in interfaces
                 if i.get('type') in self.PHYSICAL_PORT_TYPES and i.get('name') and i['name'] not in keep]
        return sorted(ports, key=self._port_sort_key)

    def provision_router(self, router, username=None, password=None, portal_url=None):
        """
        Bootstrap a freshly-added router so it's ready to serve Hotspot and
        PPPoE connections: creates settings.MIKROTIK_PROVISION_INTERFACE as a
        bridge (if missing), puts every hotspot port on it
        (provision_bridge_ports: all physical ports but ether1 and ether2),
        then sets up IP pools, DHCP, NAT, Hotspot server + profile, PPPoE
        server, walled garden, the Hotspot login.html redirect to the
        external captive portal, and existing billing-plan profiles -- all
        bound to that one bridge. The internet port (ether1) and the
        management port (ether2) are never touched.

        username/password, if given, override the router's stored
        credentials for this run, and are persisted to the router once a
        connection with them succeeds (so stored credentials can't silently
        go stale without being noticed). portal_url, if given, likewise
        overrides and persists router.portal_url.
        """
        results = {'success': [], 'failed': []}
        interface = settings.MIKROTIK_PROVISION_INTERFACE

        effective_portal_url = portal_url or router.portal_url
        portal_url_error = validate_portal_url(effective_portal_url)
        if portal_url_error:
            return {'error': portal_url_error}

        try:
            hotspot_net = ipaddress.ip_network(router.hotspot_subnet, strict=False)
            pppoe_net = ipaddress.ip_network(router.pppoe_subnet, strict=False)
        except ValueError as e:
            return {'error': f'Invalid subnet configured on router: {e}'}

        hotspot_gateway = str(hotspot_net[1])
        hotspot_pool_range = f"{hotspot_net[2]}-{hotspot_net[-2]}"
        pppoe_gateway = str(pppoe_net[1])
        pppoe_pool_range = f"{pppoe_net[2]}-{pppoe_net[-2]}"

        # Safety net: record what's on the router before we change anything.
        # This also verifies the credentials work before any write happens.
        snapshot_res = self.snapshot_router(router, username=username, password=password)
        if not snapshot_res.get('success'):
            return {'error': f"Could not connect to router before provisioning: {snapshot_res.get('error')}"}

        if username and password:
            router.username = username
            router.password = password
            router.save(update_fields=['username', 'password'])

        if portal_url:
            router.portal_url = portal_url
            router.save(update_fields=['portal_url'])

        mikrotik = MikroTikService(
            host=router.ip_address, username=username or router.username,
            password=password or router.password, port=router.port, use_ssl=router.use_ssl
        )

        def step(label, fn, *args, **kwargs):
            res = fn(*args, **kwargs)
            if res.get('success'):
                results['success'].append(label)
            else:
                results['failed'].append(f"{label}: {res.get('error')}")
            return res

        # --- Bridge: create it, and enslave the configured LAN ports to it.
        # Ports not listed (WAN, and anything reserved e.g. for management
        # access) are left exactly as they are. Configured ports that don't
        # actually exist on this router (e.g. wlan1 on a wired-only model)
        # are skipped rather than attempted-and-failed, since
        # MIKROTIK_PROVISION_BRIDGE_PORTS is one fixed list shared across
        # every router regardless of hardware. ---
        step(f'Create {interface} bridge', mikrotik.add_bridge, interface)

        # RouterOS's own quick-setup wizard adds a `forward
        # fasttrack-connection` firewall rule by default on virtually every
        # router. Combined with bridge fast-forward (just handled by
        # add_bridge above), this is enough on its own to let a customer's
        # traffic bypass Simple Queue rate-limiting entirely after the
        # first few packets of each connection -- silently defeating every
        # plan's speed cap regardless of how correctly it's configured.
        step('Disable fasttrack (bypasses queue rate-limits)', mikrotik.disable_fasttrack)

        interfaces_res = mikrotik.list_interfaces()
        if not interfaces_res.get('success'):
            results['failed'].append(f"List the router's ports: {interfaces_res.get('error')}")
        ports = self.provision_bridge_ports(interfaces_res.get('interfaces') or [])
        if not ports:
            results['failed'].append(f'No hotspot ports found to put on {interface}')
        for port in ports:
            step(f'Add {port} to {interface}', mikrotik.set_bridge_port, port, interface,
                 comment='ISP Billing - Hotspot (port)')
        if not settings.MIKROTIK_PROVISION_BRIDGE_PORTS:
            results['success'].append(
                f"Ports: {settings.MIKROTIK_WAN_INTERFACE} internet, "
                f"{', '.join(settings.MIKROTIK_MANAGEMENT_PORTS) or 'none'} management (left as is), "
                f"{', '.join(ports) or 'none'} hotspot")

        # --- Hotspot: interface IP, pool, DHCP, server profile, server ---
        step('Hotspot interface address', mikrotik.add_interface_address,
             f"{hotspot_gateway}/{hotspot_net.prefixlen}", interface, comment='ISP Billing - Hotspot gateway')
        step('Hotspot IP pool', mikrotik.add_ip_pool, 'hotspot_pool', hotspot_pool_range)
        step('Hotspot DHCP server', mikrotik.add_dhcp_server, 'hotspot_dhcp', interface, 'hotspot_pool')
        step('Hotspot DHCP network', mikrotik.add_dhcp_network,
             str(hotspot_net), hotspot_gateway, dns_servers=router.dns_servers)
        step('Hotspot default user profile', mikrotik.add_hotspot_profile, 'default', settings.MIKROTIK_DEFAULT_PROFILE_RATE_LIMIT)
        step('Hotspot server profile', mikrotik.add_hotspot_server_profile,
             'hotspot_profile', hotspot_gateway)
        step('Hotspot server', mikrotik.add_hotspot_server,
             'hotspot1', interface, 'hotspot_pool', 'hotspot_profile')
        login_page_res = mikrotik.configure_hotspot_login_page(
            'hotspot_profile', build_hotspot_login_html(router.portal_url)
        )
        if login_page_res.get('success'):
            results['success'].append(
                f"Hotspot login page ({login_page_res['path']}; profile directory: {login_page_res['html_directory']})"
            )
        else:
            results['failed'].append(f"Hotspot login page: {login_page_res.get('error')}")

        # --- PPPoE: pool, default profile, server ---
        step('PPPoE IP pool', mikrotik.add_ip_pool, 'pppoe_pool', pppoe_pool_range)
        step('PPPoE default profile', mikrotik.add_pppoe_profile, 'default',
             rate_limit=settings.MIKROTIK_DEFAULT_PROFILE_RATE_LIMIT, remote_address='pppoe_pool',
             local_address=pppoe_gateway)
        step('PPPoE server', mikrotik.add_pppoe_server, 'pppoe-service', interface, default_profile='default')

        # --- NAT so both subnets can reach the internet ---
        step('NAT masquerade (Hotspot)', mikrotik.add_nat_masquerade,
             str(hotspot_net), comment='ISP Billing - Hotspot NAT')
        step('NAT masquerade (PPPoE)', mikrotik.add_nat_masquerade,
             str(pppoe_net), comment='ISP Billing - PPPoE NAT')

        # --- Walled garden: let unauthenticated Hotspot clients reach the portal.
        # The login page redirects to router.portal_url, so that host must be
        # walled-gardened too, on top of whatever's configured globally.
        #
        # dst-host walled-garden entries only match DNS lookups -- a bare IP
        # (no DNS involved) needs a dst-address entry instead, or it's simply
        # never matched and the portal stays unreachable to new clients.
        for label, res in self._ensure_portal_walled_garden(mikrotik, router):
            step(label, lambda r=res: r)

        # --- Push existing billing-plan profiles so plans are sellable immediately ---
        plan_sync = self.sync_all_profiles(router=router)
        if isinstance(plan_sync, dict) and plan_sync.get('error'):
            results['failed'].append(f"Plan profiles: {plan_sync['error']}")
        else:
            results['success'].extend(plan_sync.get('success', []))
            results['failed'].extend(plan_sync.get('failed', []))

        router.provisioned = not results['failed']
        router.provisioned_at = timezone.now()
        router.last_sync = timezone.now()
        router.save(update_fields=['provisioned', 'provisioned_at', 'last_sync'])

        return results

    def sync_hotspot_login_page(self, router):
        """Refresh only the custom login page and the profile's HTML folder."""
        portal_url_error = validate_portal_url(router.portal_url)
        if portal_url_error:
            return {'error': portal_url_error}

        mikrotik = MikroTikService(
            host=router.ip_address, username=router.username,
            password=router.password, port=router.port, use_ssl=router.use_ssl
        )
        result = mikrotik.configure_hotspot_login_page(
            'hotspot_profile', build_hotspot_login_html(router.portal_url)
        )
        if not result.get('success'):
            return {'error': result.get('error')}
        # The page only redirects to the portal; without the portal's host in
        # the walled garden an unpaid phone can't follow that redirect and
        # sees "site can't be reached". Re-asserted here too (not only on a
        # full Provision) because this button is what people press after
        # changing the portal URL.
        failed = [f"{label}: {res.get('error')}"
                  for label, res in self._ensure_portal_walled_garden(mikrotik, router)
                  if not res.get('success')]
        if failed:
            result['walled_garden_errors'] = failed
        return result

    WALLED_GARDEN_COMMENT = 'ISP Billing - Portal'

    @staticmethod
    def walled_garden_host(value):
        """'https://portal.example.net/portal' or 'portal.example.net/portal'
        -> 'portal.example.net'. RouterOS matches dst-host against the host
        name only (the path is a separate field), so an entry with a path or
        scheme in it is accepted but never matches -- 0 hits, portal blocked."""
        value = (value or '').strip()
        if '://' in value:
            return urlparse(value).hostname or ''
        return value.split('/')[0].rsplit(':', 1)[0] if value.count(':') <= 1 else value

    def _ensure_portal_walled_garden(self, mikrotik, router):
        """Walled-garden the portal's host plus MIKROTIK_WALLED_GARDEN_HOSTS.
        Returns [(label, result), ...]."""
        hosts = {self.walled_garden_host(h) for h in settings.MIKROTIK_WALLED_GARDEN_HOSTS}
        hosts.add(urlparse(router.portal_url or '').hostname or '')
        out = []
        for host in sorted(h for h in hosts if h):
            # dst-host entries only match DNS lookups -- a bare IP (no DNS
            # involved) needs a dst-address entry instead, or it's never
            # matched and the portal stays unreachable to new clients.
            try:
                ipaddress.ip_address(host)
                res = mikrotik.add_walled_garden_ip(host, comment=self.WALLED_GARDEN_COMMENT)
            except ValueError:
                res = mikrotik.add_walled_garden_host(host, comment=self.WALLED_GARDEN_COMMENT)
            out.append((f'Walled garden ({host})', res))
        return out

    # Shared comment prefix so enable/disable find and remove exactly the
    # rules this feature added, never anything an admin configured by hand.
    WAN_MGMT_COMMENT_PREFIX = 'ISP Billing - WAN Mgmt Access'

    def enable_wan_management_access(self, router, username=None, password=None):
        """
        Opens Winbox + SSH on this router's WAN interface
        (settings.MIKROTIK_WAN_INTERFACE), scoped to whatever subnet that
        interface's own current address is on -- RouterOS blocks
        management access from WAN by default, so this is needed to reach
        the router from the upstream network that gives it internet.
        Derives the subnet live from the router's own WAN address rather
        than a stored/entered value, so it can't go stale if the upstream
        network's addressing ever changes.
        """
        snapshot_res = self.snapshot_router(router, username=username, password=password)
        if not snapshot_res.get('success'):
            return {'error': f"Could not connect to router: {snapshot_res.get('error')}"}

        mikrotik = MikroTikService(
            host=router.ip_address, username=username or router.username,
            password=password or router.password, port=router.port, use_ssl=router.use_ssl
        )

        wan_interface = settings.MIKROTIK_WAN_INTERFACE
        addr_res = mikrotik.get_interface_address(wan_interface)
        if not addr_res.get('success'):
            return {'error': f"Could not read {wan_interface}'s address: {addr_res.get('error')}"}
        if not addr_res.get('address'):
            return {'error': f"{wan_interface} has no IP address right now (DHCP not bound yet?) -- nothing to scope the rule to."}

        try:
            subnet = ipaddress.ip_interface(addr_res['address']).network
        except ValueError as e:
            return {'error': f"Could not parse {wan_interface}'s address {addr_res['address']!r}: {e}"}

        result = mikrotik.allow_management_access(wan_interface, str(subnet), self.WAN_MGMT_COMMENT_PREFIX)
        if not result.get('success'):
            return {'error': result.get('error')}

        # LAN/VPN subnets reach the router from any interface, so no in-interface match.
        extra_subnets = []
        for raw in settings.MIKROTIK_MGMT_ALLOWED_SUBNETS:
            try:
                net = str(ipaddress.ip_network(raw, strict=False))
            except ValueError as e:
                return {'error': f'Invalid MIKROTIK_MGMT_ALLOWED_SUBNETS entry {raw!r}: {e}'}
            res = mikrotik.allow_management_access(None, net, self.WAN_MGMT_COMMENT_PREFIX, tag=f' [{net}]')
            if not res.get('success'):
                return {'error': res.get('error')}
            extra_subnets.append(net)

        # Checks + provisioning beyond the input rules: Winbox/SSH services must be
        # enabled and allow-listed, and LAN/VPN hosts must be able to forward to
        # devices behind the router (radios etc.).
        allowed = [str(subnet)] + extra_subnets
        svc_res = mikrotik.ensure_service_access(['winbox', 'ssh'], allowed)
        if not svc_res.get('success'):
            return {'error': f"Service check failed: {svc_res.get('error')}"}
        checks = svc_res['report']
        for net in extra_subnets:
            fwd = mikrotik.ensure_forward_accept(
                net, wan_interface, f'{self.WAN_MGMT_COMMENT_PREFIX} [{net}] (Forward)'
            )
            if not fwd.get('success'):
                return {'error': f"Forward rule for {net} failed: {fwd.get('error')}"}
        if extra_subnets:
            checks.append(f"forward: {', '.join(extra_subnets)} may reach networks behind the router (not WAN)")
        return {'success': True, 'subnet': str(subnet), 'extra_subnets': extra_subnets, 'checks': checks}

    # Shared by every object enable_management_vlan creates, so a re-run
    # updates them and disable removes exactly those, nothing hand-made.
    MGMT_VLAN_COMMENT_PREFIX = 'ISP Billing - Radio Mgmt'

    def enable_management_vlan(self, router, username=None, password=None):
        """
        Set up a separate management network for radios/APs: a VLAN on the
        customer bridge with its own subnet, DHCP and NAT, outside the
        Hotspot (so radios need no login or bypass), reachable from the
        WAN-side LAN and blocked from customers. VLAN ID and subnet are
        chosen from what's free on the router -- see plan_management_vlan.
        Safe to re-run: it updates the existing setup in place.
        """
        snapshot_res = self.snapshot_router(router, username=username, password=password)
        if not snapshot_res.get('success'):
            return {'error': f"Could not connect to router: {snapshot_res.get('error')}"}

        mikrotik = MikroTikService(
            host=router.ip_address, username=username or router.username,
            password=password or router.password, port=router.port, use_ssl=router.use_ssl
        )
        layout_res = mikrotik.read_network_layout()
        if not layout_res.get('success'):
            return {'error': f"Could not read router configuration: {layout_res.get('error')}"}
        try:
            plan = plan_management_vlan(
                layout_res['layout'], settings.MIKROTIK_WAN_INTERFACE, settings.MIKROTIK_PROVISION_INTERFACE,
                self.MGMT_VLAN_COMMENT_PREFIX, settings.MIKROTIK_MGMT_VLAN_ID,
                extra_allowed=settings.MIKROTIK_MGMT_VLAN_ALLOWED_SUBNETS,
                taken_elsewhere=list(Router.objects.exclude(pk=router.pk).exclude(mgmt_vlan_subnet='')
                                     .values_list('mgmt_vlan_subnet', flat=True)),
            )
        except ValueError as e:
            return {'error': str(e)}

        result = mikrotik.apply_management_vlan(plan, self.MGMT_VLAN_COMMENT_PREFIX, dns_servers=router.dns_servers)
        if not result.get('success'):
            return {'error': f"Applying management VLAN failed: {result.get('error')}"}
        router.mgmt_vlan_subnet = plan['subnet']
        router.save(update_fields=['mgmt_vlan_subnet'])
        report = list(result['report'])
        if plan.get('moved_from'):
            report.insert(0, f"moved from {plan['moved_from']} (another router uses it) to {plan['subnet']}: "
                             f"radios get new addresses when they renew DHCP, or reboot them")
        return {'success': True, 'plan': plan, 'report': report}

    def disable_management_vlan(self, router, username=None, password=None):
        """Removes exactly what enable_management_vlan created."""
        snapshot_res = self.snapshot_router(router, username=username, password=password)
        if not snapshot_res.get('success'):
            return {'error': f"Could not connect to router: {snapshot_res.get('error')}"}

        mikrotik = MikroTikService(
            host=router.ip_address, username=username or router.username,
            password=password or router.password, port=router.port, use_ssl=router.use_ssl
        )
        result = mikrotik.remove_management_vlan(self.MGMT_VLAN_COMMENT_PREFIX)
        if not result.get('success'):
            return {'error': result.get('error')}
        router.mgmt_vlan_subnet = ''
        router.save(update_fields=['mgmt_vlan_subnet'])
        return {'success': True, 'removed_count': result.get('removed_count', 0)}

    def disable_wan_management_access(self, router, username=None, password=None):
        """Removes exactly the rules enable_wan_management_access added."""
        snapshot_res = self.snapshot_router(router, username=username, password=password)
        if not snapshot_res.get('success'):
            return {'error': f"Could not connect to router: {snapshot_res.get('error')}"}

        mikrotik = MikroTikService(
            host=router.ip_address, username=username or router.username,
            password=password or router.password, port=router.port, use_ssl=router.use_ssl
        )
        result = mikrotik.revoke_management_access(self.WAN_MGMT_COMMENT_PREFIX)
        if not result.get('success'):
            return {'error': result.get('error')}
        return {'success': True, 'removed_count': result.get('removed_count', 0)}

network_automation = NetworkAutomation()
