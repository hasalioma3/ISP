"""
Load testing a router with simulated customers.

The customers are played by the load-test agent (loadtest-agent/agent.py)
on a Linux machine cabled to one of the router's hotspot ports: each one
gets its own network namespace and MAC address, dials PPPoE or takes a
hotspot DHCP lease and logs in, and (optionally) pulls traffic through the
router and/or keeps disconnecting and reconnecting.

Their accounts go through billing the normal way, so activation, router
sync and usage polling are under load too: a test PPPoE plan and a test
hotspot plan (inactive, so nobody can buy them) tied to the router under
test, and `loadtest-p001...`/`loadtest-h001...` customers subscribed to them
-- the subscription signal puts each one on the router. Everything named
with settings.LOADTEST_PREFIX is removed again when the test ends, however
it ends (finished, stopped, failed), and is_load_test_customer keeps the
hotspot accounts off every other router.

run() is the Celery task's body: it blocks for the whole test, sampling
the router (CPU, memory, sessions) and the agent (logins, failures,
throughput) every SAMPLE_SECONDS into LoadTest.timeline.
"""
import logging
import secrets
import time
from datetime import timedelta

import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

SAMPLE_SECONDS = 5
MAX_ACCOUNTS = 500  # per kind; the agent refuses more too
MAX_MINUTES = 60
AGENT_TIMEOUT = 10


# --- The agent's API -------------------------------------------------------

class AgentError(Exception):
    pass


def agent_config():
    """(url, token): as set on the Load Test page, else the environment's
    LOADTEST_AGENT_URL/TOKEN (how it was configured before)."""
    from apps.network.models import LoadTestAgentSettings
    row = LoadTestAgentSettings.objects.filter(pk=1).first()
    if row and row.url:
        return row.url, row.token or ''
    return settings.LOADTEST_AGENT_URL, settings.LOADTEST_AGENT_TOKEN


def _agent(method, path, **kwargs):
    url, token = agent_config()
    if not url:
        raise AgentError("The agent's address isn't set yet: enter it under Load-test agent -> Settings.")
    try:
        response = requests.request(method, url.rstrip('/') + path, headers={'X-Agent-Token': token},
                                    timeout=kwargs.pop('timeout', AGENT_TIMEOUT), **kwargs)
    except requests.exceptions.RequestException as e:
        raise AgentError(f'cannot reach the load-test agent at {url}: {type(e).__name__}')
    if response.status_code == 401:
        raise AgentError("the agent refused the token: it must match AGENT_TOKEN in the agent's "
                         "/etc/isp-loadtest.env")
    try:
        data = response.json()
    except ValueError:
        raise AgentError(f'unexpected answer from the agent (HTTP {response.status_code})')
    if not response.ok:
        raise AgentError(data.get('error') or f'HTTP {response.status_code}')
    return data


def agent_health():
    try:
        return {'reachable': True, **_agent('GET', '/health')}
    except AgentError as e:
        return {'reachable': False, 'error': str(e)}


# --- Parameters ------------------------------------------------------------

def clean_params(data):
    """The test's parameters from the request, bounded. Returns (params, error)."""
    def number(name, default, low, high, cast=int):
        try:
            value = cast(data.get(name, default))
        except (TypeError, ValueError):
            raise ValueError(f'{name} must be a number')
        if not low <= value <= high:
            raise ValueError(f'{name} must be between {low} and {high}')
        return value

    try:
        params = {
            'pppoe': number('pppoe', 10, 0, MAX_ACCOUNTS),
            'hotspot': number('hotspot', 10, 0, MAX_ACCOUNTS),
            'minutes': number('minutes', 5, 1, MAX_MINUTES),
            'ramp_per_second': number('ramp_per_second', 5, 1, 50),
            'speed_mbps': number('speed_mbps', 5, 1, 1000),
            'traffic': bool(data.get('traffic')),
            'traffic_mbps': number('traffic_mbps', 1, 0.1, 100, float),
            'churn': bool(data.get('churn')),
            'hold_min': number('hold_min', 30, 5, 3600),
            'hold_max': number('hold_max', 120, 5, 3600),
        }
    except ValueError as e:
        return None, str(e)
    if not params['pppoe'] and not params['hotspot']:
        return None, 'Ask for at least one PPPoE or hotspot account.'
    if params['hold_max'] < params['hold_min']:
        return None, 'hold_max must be at least hold_min.'
    return params, None


# --- Accounts through billing ---------------------------------------------

def _plan(test, router, kind, params):
    from apps.billing.models import BillingPlan
    from apps.network.tasks import sync_plan_to_routers

    profile = f'{settings.LOADTEST_PREFIX}{kind}-{test.pk}'
    plan = BillingPlan.objects.create(
        name=f'{settings.LOADTEST_PREFIX}{kind} (test {test.pk})', service_type=kind,
        download_speed=params['speed_mbps'], upload_speed=params['speed_mbps'], price=0,
        mikrotik_profile=profile, duration_value=1, duration_unit='days', is_active=False,
    )
    plan.routers.set([router])
    sync_plan_to_routers(plan.pk)  # now, not queued: the accounts need the profile
    return plan


def _create_accounts(test, router, plan, kind, count, step):
    """
    `count` customers subscribed to `plan`; the subscription signal puts
    each on the router -- the real activation path, not a shortcut.
    LOADTEST_ACTIVATION_WORKERS of them at a time, each worker on its own
    database and router connection: one after another, every activation
    waited for the last (50 accounts took minutes). Returns
    [{'username', 'password'}] of those that made it onto the router.
    """
    from concurrent.futures import ThreadPoolExecutor
    from django.db import connection

    from apps.billing.models import Subscription
    from apps.customers.models import Customer

    letter = 'p' if kind == 'pppoe' else 'h'
    expiry = timezone.now() + timedelta(minutes=test.params['minutes'] + 120)

    def one(i):
        username = f'{settings.LOADTEST_PREFIX}{letter}{i:03d}'
        password = secrets.token_hex(6)
        fields = {'pppoe_username': username, 'pppoe_password': password} if kind == 'pppoe' else \
            {'hotspot_username': username, 'hotspot_password': password}
        try:
            customer = Customer(username=username, service_type=kind, first_name='Load test', status='active',
                                **fields)
            customer.set_unusable_password()
            customer.save()
            Subscription.objects.create(customer=customer, plan=plan, expiry_date=expiry, status='active')
            return {'username': username, 'password': password}, None
        except Exception as e:
            return None, f'{username}: {e}'
        finally:
            if workers > 1:
                connection.close()  # this thread's own connection

    workers = max(1, settings.LOADTEST_ACTIVATION_WORKERS)
    began = time.monotonic()
    if workers == 1:
        results = [one(i) for i in range(1, count + 1)]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(one, range(1, count + 1)))
    made = [r for r, _ in results if r]
    failed = [e for _, e in results if e]
    step(f'{len(made)} {kind} account(s) on {router.name} in {time.monotonic() - began:.0f}s'
         + (f', {len(failed)} failed' if failed else ''))
    for f in failed[:5]:
        step(f'  failed: {f}')
    return made


def cleanup(router=None, step=lambda m: None):
    """Remove every load-test customer, plan and router object. Safe to run
    any time (no test running) -- also clears what a crashed test left."""
    from apps.billing.models import BillingPlan, Subscription
    from apps.customers.models import Customer
    from apps.network.models import Router
    from apps.network.services.mikrotik_service import MikroTikService

    prefix = settings.LOADTEST_PREFIX
    routers = [router] if router else list(Router.objects.filter(is_active=True))
    for r in routers:
        res = MikroTikService(host=r.ip_address, username=r.username, password=r.password, port=r.port,
                              use_ssl=r.use_ssl).remove_by_prefix(prefix)
        step(f"Removed {res.get('removed', 0)} test object(s) from {r.name}"
             + ('' if res.get('success') else f" (error: {res.get('error')})"))
    customers = Customer.objects.filter(username__startswith=prefix)
    n = customers.count()
    # The router side is already swept above, so the records of what's on
    # it go first: then deleting a subscription (which suspends its
    # customer, see is_load_test_customer) finds no router to contact,
    # instead of one round trip per account.
    from apps.network.models import HotspotUser, PPPoESecret
    PPPoESecret.objects.filter(customer__in=customers).delete()
    HotspotUser.objects.filter(customer__in=customers).delete()
    Subscription.objects.filter(customer__in=customers).delete()
    customers.delete()
    plans = BillingPlan.objects.filter(name__startswith=prefix)
    p = plans.count()
    for plan in plans:
        plan.routers.clear()
        plan.delete()
    step(f'Removed {n} test customer(s) and {p} test plan(s)')


# --- Running a test --------------------------------------------------------

def run(test_id):
    from apps.network.models import LoadTest
    from apps.network.services import router_status
    from apps.network.services.mikrotik_service import MikroTikService

    test = LoadTest.objects.select_related('router').get(pk=test_id)
    router = test.router
    params = test.params

    def step(message):
        logger.info('Load test %s: %s', test.pk, message)
        test.log = [*test.log, {'t': timezone.now().isoformat(), 'm': message}]
        test.save(update_fields=['log'])

    def set_status(status, **fields):
        test.status = status
        for k, v in fields.items():
            setattr(test, k, v)
        test.save(update_fields=['status', *fields])

    def stop_requested():
        return LoadTest.objects.filter(pk=test.pk, status='stopping').exists()

    agent_started = False
    try:
        set_status('preparing', started_at=timezone.now())
        if router is None or router_status.known_offline(router):
            raise RuntimeError('The router is offline.')
        health = agent_health()
        if not health['reachable']:
            raise RuntimeError(f"Load-test agent: {health['error']}")
        if health.get('problems'):
            raise RuntimeError('Load-test agent not ready: ' + '; '.join(health['problems']))
        step(f"Agent ready on {health.get('parent_iface')} (traffic server "
             f"{health.get('traffic_url') or 'not configured'})")
        if params['traffic'] and not health.get('traffic_url'):
            raise RuntimeError('Traffic was asked for but the agent has no TRAFFIC_HOST set.')
        _check_cabled_to(router, step)

        cleanup(router, step)  # leftovers of an earlier test
        if params['hotspot']:
            _check_hotspot_room(router, params['hotspot'], step)
        accounts = {'pppoe': [], 'hotspot': []}
        for kind in ('pppoe', 'hotspot'):
            if params[kind]:
                plan = _plan(test, router, kind, params)
                step(f'Test {kind} plan synced to {router.name} ({params["speed_mbps"]} Mbps)')
                accounts[kind] = _create_accounts(test, router, plan, kind, params[kind], step)
        if not accounts['pppoe'] and not accounts['hotspot']:
            raise RuntimeError('No test account could be put on the router.')
        if stop_requested():
            raise InterruptedError

        import ipaddress
        gateway = str(ipaddress.ip_network(router.hotspot_subnet, strict=False)[1])
        _agent('POST', '/start', json={
            'pppoe': accounts['pppoe'], 'hotspot': accounts['hotspot'], 'hotspot_gateway': gateway,
            'seconds': params['minutes'] * 60, 'ramp_per_second': params['ramp_per_second'],
            'traffic': {'enabled': params['traffic'], 'mbps_per_client': params['traffic_mbps']},
            'churn': {'enabled': params['churn'], 'hold_min': params['hold_min'], 'hold_max': params['hold_max']},
        })
        agent_started = True
        set_status('running')
        step(f"Started: {len(accounts['pppoe'])} PPPoE + {len(accounts['hotspot'])} hotspot customers for "
             f"{params['minutes']} min")

        mikrotik = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                                   port=router.port, use_ssl=router.use_ssl)
        started = time.monotonic()
        while True:
            time.sleep(SAMPLE_SECONDS)
            point = {'t': round(time.monotonic() - started)}
            metrics = mikrotik.get_load_metrics()
            if metrics.get('success'):
                point.update({k: metrics[k] for k in ('cpu', 'memory_pct', 'ppp_active', 'ppp_test',
                                                      'hotspot_active', 'hotspot_test')})
            else:
                point['router_error'] = metrics.get('error')
            try:
                status = _agent('GET', '/status')
            except AgentError as e:
                status = {'state': 'unknown', 'error': str(e)}
            point.update({
                'pppoe_up': (status.get('pppoe') or {}).get('up'),
                'hotspot_up': (status.get('hotspot') or {}).get('up'),
                'mbps': (status.get('traffic') or {}).get('mbps_now'),
                'failures': (status.get('logins') or {}).get('failed'),
            })
            test.timeline = [*test.timeline, point]
            test.summary = _summary(test.timeline, status)
            test.save(update_fields=['timeline', 'summary'])
            if stop_requested():
                step('Stop requested')
                break
            if status.get('state') in ('done', 'idle'):
                step('Agent finished')
                break
            if point['t'] > params['minutes'] * 60 + 120:
                step('Agent overran the test time; stopping it')
                break
        final = 'finished'
    except InterruptedError:
        final = 'stopped'
    except Exception as e:
        logger.exception('Load test %s failed', test.pk)
        test.error = str(e)
        test.save(update_fields=['error'])
        final = 'failed'
    finally:
        if agent_started:
            try:
                status = _agent('POST', '/stop', timeout=60)
                test.summary = _summary(test.timeline, status)
                test.save(update_fields=['summary'])
            except AgentError as e:
                step(f'Could not stop the agent cleanly: {e}')
        was_stopped = LoadTest.objects.filter(pk=test.pk, status='stopping').exists()
        set_status('cleaning')
        try:
            cleanup(router, step)
        except Exception as e:
            logger.exception('Load test %s cleanup failed', test.pk)
            step(f'Cleanup error: {e} -- run "Clean up test accounts" on the load-test page')
        set_status('stopped' if was_stopped and final == 'finished' else final, finished_at=timezone.now())


def _check_cabled_to(router, step):
    """
    The agent's cable must be on THIS router. Every router the portal
    provisions uses the same hotspot network, so an agent plugged into
    another one gets leases and login pages that look right -- and every
    login fails, because the test accounts only exist on the router under
    test (it happened: the agent was on another MikroTik). The agent sends
    a few frames from its port; the router must have seen them.
    """
    from apps.network.services.mikrotik_service import MikroTikService

    mac = _agent('POST', '/announce').get('mac', '')
    time.sleep(1)
    seen = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                           port=router.port, use_ssl=router.use_ssl).find_bridge_host(mac)
    if isinstance(seen, dict) and seen.get('error'):
        raise RuntimeError(f"Could not read {router.name}'s bridge table: {seen['error']}")
    if not seen:
        raise RuntimeError(
            f"The agent's cable isn't on {router.name}: the router never saw its adapter ({mac}). "
            f"Plug it into a hotspot port (ether3 and up) of {router.name}.")
    step(f"Agent cabled to {router.name} {seen['interface']} ({seen['bridge']})")


def _check_hotspot_room(router, wanted, step):
    """Each hotspot customer needs an address from the router's hotspot
    pool; more than it has free and the rest fail with "pool is empty".
    Checked after the cleanup has given back earlier tests' leases."""
    from apps.network.services.mikrotik_service import MikroTikService

    room = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                           port=router.port, use_ssl=router.use_ssl).hotspot_pool_room()
    if not room.get('success'):
        step(f"Could not check the hotspot pool ({room.get('error')}); going ahead")
        return
    free = room['size'] - room['used']
    if wanted > free:
        raise RuntimeError(
            f"{router.name}'s hotspot pool has {free} free address(es) ({room['used']} of {room['size']} in "
            f"use), not enough for {wanted} hotspot customers. Ask for at most {free}, or give the router a "
            f"bigger hotspot network.")
    step(f'Hotspot pool: {free} of {room["size"]} addresses free')


def _summary(timeline, agent_status):
    def peak(key):
        values = [p[key] for p in timeline if isinstance(p.get(key), (int, float))]
        return max(values) if values else None

    def mean(key):
        values = [p[key] for p in timeline if isinstance(p.get(key), (int, float))]
        return round(sum(values) / len(values), 1) if values else None

    logins = agent_status.get('logins') or {}
    return {
        'cpu_peak': peak('cpu'), 'cpu_avg': mean('cpu'), 'memory_peak': peak('memory_pct'),
        'pppoe_up_peak': peak('pppoe_up'), 'hotspot_up_peak': peak('hotspot_up'),
        'ppp_on_router_peak': peak('ppp_test'), 'hotspot_on_router_peak': peak('hotspot_test'),
        'mbps_peak': peak('mbps'), 'mbps_avg': (agent_status.get('traffic') or {}).get('mbps_avg'),
        'logins_ok': logins.get('ok'), 'logins_failed': logins.get('failed'),
        'login_p50_ms': logins.get('p50_ms'), 'login_p95_ms': logins.get('p95_ms'),
        'failure_reasons': agent_status.get('failures') or {},
        'churn_cycles': agent_status.get('churn_cycles'),
        'pppoe_target': (agent_status.get('pppoe') or {}).get('target'),
        'hotspot_target': (agent_status.get('hotspot') or {}).get('target'),
    }
