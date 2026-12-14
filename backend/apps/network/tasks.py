
import ipaddress
from celery import shared_task
from django.conf import settings
from django.db.models import F, Q, Sum
from django.utils import timezone
from apps.network.services.network_automation import network_automation
from apps.network.services.mikrotik_service import MikroTikService, parse_duration_seconds as parse_uptime_seconds
from apps.network.services import router_status
from apps.network.services.access_points import current_access_points, normalize_mac
from apps.billing.models import UsageRecord, Subscription
import logging

logger = logging.getLogger('apps.network')


@shared_task
def collect_usage_statistics():
    """
    Poll usage, then enforce data caps and FUP immediately on the fresh
    totals. Overlapping runs are skipped so a slow router can't double-count.
    """
    lock = None
    try:
        import redis
        lock = redis.from_url(settings.CELERY_BROKER_URL).lock('collect-usage-statistics', timeout=120)
        if not lock.acquire(blocking=False):
            logger.info("Usage collection already running; skipping this tick.")
            return
    except Exception as e:
        logger.warning(f"Usage collection lock unavailable ({e}); running unlocked.")
        lock = None

    try:
        _collect_usage_once()
        enforce_subscription_data_limits()
        enforce_subscription_fup()
        enforce_daily_fup()
        send_data_usage_alerts()
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass


def _collect_usage_once():
    """
    Collect live usage statistics (bytes in/out) from every active router's
    connected Hotspot + PPPoE sessions, and refresh the ActiveSession table
    (used for online-user counts on the admin dashboard).
    """
    from apps.customers.models import Customer
    from apps.network.models import Router, ActiveSession

    logger.info("Starting usage statistics collection...")
    total_updated = 0

    for router in Router.objects.filter(is_active=True):
        mikrotik = MikroTikService(
            host=router.ip_address, username=router.username,
            password=router.password, port=router.port, use_ssl=router.use_ssl
        )
        res = mikrotik.get_active_sessions()
        if not res.get('success'):
            logger.error(f"Usage collection failed for router {router.name}: {res.get('error')}")
            # This poll is also the router's heartbeat: pages read
            # is_online instead of trying an offline router themselves, and
            # the next successful poll flips it back.
            router_status.mark_offline(router, res.get('error'))
            continue
        router_status.mark_online(router)

        sessions = res['sessions']
        static_targets = _static_targets_for_router(router)
        if static_targets:
            static_res = mikrotik.get_static_sessions(static_targets)
            if static_res.get('success'):
                sessions = sessions + static_res['sessions']
            else:
                logger.error(f"Static session read failed for router {router.name}: {static_res.get('error')}")

        # Which access point each hotspot device is on right now, if its
        # spot's access points are polled; one query per router.
        ap_by_mac = current_access_points(
            [s['mac_address'] for s in sessions if s['service_type'] == 'hotspot' and s.get('mac_address')])

        seen_session_ids = []
        for session in sessions:
            session_id = session.get('session_id')
            upload_raw = session['upload_bytes']
            download_raw = session['download_bytes']

            if session['service_type'] == 'static':
                delta_up, delta_down = _static_queue_delta(router, session['username'], upload_raw, download_raw)
            else:
                # Delta since the last poll of *this* session_id. RouterOS
                # resets byte counters to 0 on reconnect, which mints a new
                # session_id -- so a missing/reset previous row means the raw
                # counter itself is all-new usage, not that nothing happened.
                delta_up, delta_down = upload_raw, download_raw
                if session_id:
                    prev = ActiveSession.objects.filter(router=router, session_id=session_id).first()
                    if prev:
                        delta_up = upload_raw - prev.upload_bytes if upload_raw >= prev.upload_bytes else upload_raw
                        delta_down = download_raw - prev.download_bytes if download_raw >= prev.download_bytes else download_raw

            if update_usage_record(
                session['username'], delta_up, delta_down,
                session['mac_address'], session['address'], router.ip_address,
                hotspot_server=session.get('hotspot_server', ''),
                access_point_id=ap_by_mac.get(normalize_mac(session['mac_address']))
                if session['service_type'] == 'hotspot' else None,
            ):
                total_updated += 1

            if not session_id:
                continue
            # Static usage is recorded above regardless, but the customer is
            # only listed online on live evidence (see get_static_sessions)
            # or traffic since the last poll.
            if session['service_type'] == 'static' and not (
                session.get('online') or delta_up > 0 or delta_down > 0
            ):
                continue
            seen_session_ids.append(session_id)
            customer = _find_customer(session['username'], session['mac_address'])
            if not customer:
                continue
            ActiveSession.objects.update_or_create(
                router=router, session_id=session_id,
                defaults={
                    'customer': customer,
                    'session_type': session['service_type'],
                    'username': session['username'],
                    'ip_address': session['address'] or '0.0.0.0',
                    'mac_address': session['mac_address'] or None,
                    'hotspot_server': session.get('hotspot_server', ''),
                    'upload_bytes': upload_raw,
                    'download_bytes': download_raw,
                    'uptime_seconds': parse_uptime_seconds(session.get('uptime')),
                    'start_time': timezone.now() - timezone.timedelta(seconds=parse_uptime_seconds(session.get('uptime'))),
                }
            )

        # Sessions that ended since the last run are no longer in the live
        # list -- drop them so online-user counts stay accurate.
        ActiveSession.objects.filter(router=router).exclude(session_id__in=seen_session_ids).delete()

    # A roaming device can still hold a stale session on the router it left.
    # Keep the most recent one (lowest uptime) and drop the rest.
    newest = {}
    for sess in ActiveSession.objects.select_related('router').filter(session_type='hotspot'):
        key = (sess.customer_id, (sess.mac_address or '').upper())
        cur = newest.get(key)
        if cur is None or sess.uptime_seconds < cur.uptime_seconds:
            newest[key] = sess
    keep_ids = {v.id for v in newest.values()}
    for sess in ActiveSession.objects.select_related('router').filter(session_type='hotspot').exclude(id__in=keep_ids):
        try:
            r = sess.router
            ms = MikroTikService(host=r.ip_address, username=r.username,
                                 password=r.password, port=r.port, use_ssl=r.use_ssl)
            ms.disconnect_hotspot_session(sess.username)
        except Exception as e:
            logger.warning(f"Could not drop stale session {sess.username} on {sess.router.name}: {e}")
        sess.delete()

    logger.info(f"Usage statistics collection completed. {total_updated} sessions updated.")


@shared_task
def enforce_subscription_data_limits():
    """Expire capped subscriptions once combined upload and download reach the limit."""
    capped_subscriptions = Subscription.objects.filter(
        status='active',
        expiry_date__gt=timezone.now(),
        plan__data_limit_gb__isnull=False,
    ).select_related('customer', 'plan')

    expired_count = 0
    for subscription in capped_subscriptions:
        usage = UsageRecord.objects.filter(subscription=subscription).current_period().aggregate(
            upload=Sum('upload_bytes'),
            download=Sum('download_bytes'),
        )
        used_bytes = (usage['upload'] or 0) + (usage['download'] or 0)
        limit_bytes = int(subscription.plan.data_limit_gb * (1024 ** 3))

        if used_bytes >= limit_bytes:
            subscription.status = 'expired'
            subscription.save(update_fields=['status', 'updated_at'])
            expired_count += 1
            logger.info(
                "Expired subscription %s for %s after reaching its %s GB data limit",
                subscription.id,
                subscription.customer.username,
                subscription.plan.data_limit_gb,
            )

    return expired_count


@shared_task
def enforce_subscription_fup():
    """Apply reduced speeds after an active subscription reaches its FUP threshold."""
    subscriptions = Subscription.objects.filter(
        status='active',
        expiry_date__gt=timezone.now(),
        fup_applied=False,
        plan__fup_limit_gb__isnull=False,
    ).select_related('customer', 'plan')

    # A new FUP period for long PPPoE/static subscriptions whose current
    # one has run its course (gives speed back to anyone throttled).
    roll_fup_periods()

    # Lift first: anyone marked throttled who is under their plan's current
    # limit. Catches every way the flag can go stale -- a limit raised
    # while no reconcile ran (or its retries ran out), an older plan
    # switch that carried the flag over -- so a wrong "on FUP" fixes
    # itself within a minute instead of lasting until the plan runs out.
    lifted = _lift_fups_no_longer_due(_throttled_subscriptions())
    if lifted['lifted']:
        logger.info("FUP lifted from %s subscription(s) now under their plan's limit", lifted['lifted'])

    applied_count = 0
    for subscription in subscriptions:
        usage = UsageRecord.objects.filter(subscription=subscription).current_period().aggregate(
            upload=Sum('upload_bytes'),
            download=Sum('download_bytes'),
        )
        used_bytes = (usage['upload'] or 0) + (usage['download'] or 0)
        limit_bytes = subscription.plan.fup_limit_gb * (1024 ** 3)
        if used_bytes < limit_bytes:
            continue

        result = network_automation.apply_customer_fup(subscription.customer, subscription.plan)
        if not result.get('success'):
            logger.error(
                "Failed to apply FUP for subscription %s: %s",
                subscription.id,
                result.get('error'),
            )
            continue

        updated = Subscription.objects.filter(
            pk=subscription.pk,
            status='active',
            fup_applied=False,
        ).update(fup_applied=True, updated_at=timezone.now())
        applied_count += updated
        if updated:
            logger.info(
                "Applied FUP to subscription %s for %s at %s GB",
                subscription.id,
                subscription.customer.username,
                subscription.plan.fup_limit_gb,
            )

    return applied_count

def _usage_by_subscription(subscription_ids, day=None):
    """{subscription_id: bytes} in one grouped query (optionally one local day)."""
    qs = UsageRecord.objects.filter(subscription_id__in=list(subscription_ids)).current_period()
    if day is not None:
        qs = qs.filter(created_at__date=day)
    rows = qs.values('subscription_id').annotate(up=Sum('upload_bytes'), down=Sum('download_bytes'))
    return {r['subscription_id']: (r['up'] or 0) + (r['down'] or 0) for r in rows}


@shared_task
def enforce_daily_fup():
    """
    Daily FUP for PPPoE plans that set one: when today's usage on the
    current subscription reaches plan.daily_fup_limit_gb, move the secret to
    the plan's "-dfup" profile until midnight. After midnight the profile is
    put back (the plan's own, or its plan-period FUP profile if that has
    kicked in meanwhile). Runs after every usage poll; both halves are a
    cheap indexed query when nobody is near their limit.
    """
    today = timezone.localdate()
    applied = lifted = 0

    # 1. Lift yesterday's throttles (and any left on a lapsed subscription).
    for sub in Subscription.objects.filter(daily_fup_date__isnull=False).exclude(daily_fup_date=today) \
            .select_related('customer', 'plan'):
        if sub.status == 'active' and sub.expiry_date > timezone.now():
            profile = sub.plan.get_fup_mikrotik_profile() if sub.fup_applied else sub.plan.mikrotik_profile
            result = network_automation.apply_customer_fup(sub.customer, sub.plan, profile_name=profile)
            if not result.get('success'):
                logger.error("Could not lift daily FUP for %s: %s", sub.customer.username, result.get('error'))
                continue
        Subscription.objects.filter(pk=sub.pk).update(daily_fup_date=None, updated_at=timezone.now())
        lifted += 1

    # 2. Throttle whoever crossed today's limit.
    candidates = list(Subscription.objects.filter(
        status='active', expiry_date__gt=timezone.now(), daily_fup_date__isnull=True,
        plan__service_type='pppoe', plan__daily_fup_limit_gb__isnull=False,
        plan__daily_fup_download_speed__isnull=False, plan__daily_fup_upload_speed__isnull=False,
    ).select_related('customer', 'plan'))
    if not candidates:
        return {'applied': 0, 'lifted': lifted}
    used = _usage_by_subscription([s.pk for s in candidates], day=today)
    for sub in candidates:
        used_bytes = used.get(sub.pk, 0)
        if used_bytes < int(sub.plan.daily_fup_limit_gb * (1024 ** 3)):
            continue
        if sub.fup_applied:
            # Already on the (stricter, longer) plan-period FUP: just record
            # that the daily limit was hit so we don't re-check all day.
            Subscription.objects.filter(pk=sub.pk).update(daily_fup_date=today)
            continue
        result = network_automation.apply_customer_fup(
            sub.customer, sub.plan, profile_name=sub.plan.get_daily_fup_mikrotik_profile())
        if not result.get('success'):
            logger.error("Failed to apply daily FUP for %s: %s", sub.customer.username, result.get('error'))
            continue
        if Subscription.objects.filter(pk=sub.pk, daily_fup_date__isnull=True).update(
                daily_fup_date=today, updated_at=timezone.now()):
            applied += 1
            logger.info("Daily FUP applied to %s after %.2f GB today", sub.customer.username, used_bytes / 1024 ** 3)
            from apps.notifications.tasks import send_daily_fup_notice
            send_daily_fup_notice.delay(sub.pk, round(used_bytes / 1024 ** 3, 2))
    return {'applied': applied, 'lifted': lifted}


def _lift_fups_no_longer_due(subs):
    """
    Give full speed back to each of `subs` (active subscriptions marked as
    throttled) whose throttle is no longer due under its plan as it is
    NOW: the FUP / daily FUP was removed, or its limit is above what they
    have used. Returns {'lifted', 'failed'}.

    Flags are cleared first and then activate_customer re-pushes the
    account; it picks the profile/queue from those flags
    (_pppoe_profile_for, _customer_has_fup) and reconnects the session when
    the profile changes, so the new speed applies straight away. If the
    router push fails the flags are put back -- the DB must not claim full
    speed while the router still throttles -- and the next run retries.
    """
    if not subs:
        return {'lifted': 0, 'failed': []}
    today = timezone.localdate()
    period_used = _usage_by_subscription([s.pk for s in subs])
    today_used = _usage_by_subscription([s.pk for s in subs if s.daily_fup_date == today], day=today)
    gb = 1024 ** 3
    lifted, failed = 0, []
    for sub in subs:
        plan = sub.plan
        keep_period = bool(sub.fup_applied and plan.fup_limit_gb and plan.fup_download_speed
                           and plan.fup_upload_speed and period_used.get(sub.pk, 0) >= plan.fup_limit_gb * gb)
        keep_daily = bool(sub.daily_fup_date == today and plan.has_daily_fup
                          and today_used.get(sub.pk, 0) >= int(plan.daily_fup_limit_gb * gb))
        old = {'fup_applied': sub.fup_applied, 'daily_fup_date': sub.daily_fup_date}
        new = {'fup_applied': sub.fup_applied and keep_period,
               'daily_fup_date': sub.daily_fup_date if keep_daily else None}
        if new == old:
            continue
        # .update(), not save(): a Subscription save fires the activation
        # signal on its own, and the push below must happen exactly once,
        # after the flags change.
        Subscription.objects.filter(pk=sub.pk).update(**new, updated_at=timezone.now())
        try:
            network_automation.activate_customer(sub.customer, plan)
        except Exception as e:
            Subscription.objects.filter(pk=sub.pk).update(**old)
            failed.append(f'{sub.customer.username}: {e}')
            logger.error("Could not lift FUP for %s (plan %s): %s", sub.customer.username, plan.name, e)
            continue
        lifted += 1
        logger.info("FUP lifted for %s: under plan %s's limit", sub.customer.username, plan.name)
    return {'lifted': lifted, 'failed': failed}


def roll_fup_periods():
    """
    Monthly FUP on long PPPoE/static subscriptions: a 3-month plan isn't
    one FUP allowance for 90 days but a fresh one every FUP_PERIOD_DAYS.
    When a subscription's usage count (Subscription.usage_since) is a
    period old, it moves on by whole periods -- counted from the purchase,
    not from when this ran, so the reset days stay put -- and any FUP
    throttle goes with the old period. Runs with the per-minute FUP
    enforcement, so a reset is at most a minute late.

    The speed is pushed back to full by activate_customer (which reads the
    cleared flags); if the router can't be reached the flags are restored,
    and _lift_fups_no_longer_due retries every minute after -- by then
    they're under the limit of the new, empty period.
    """
    from datetime import timedelta
    period = timedelta(days=settings.FUP_PERIOD_DAYS)
    now = timezone.now()
    cut = now - period
    due = Subscription.objects.filter(
        status='active', expiry_date__gt=now, plan__service_type__in=('pppoe', 'static'),
    ).filter(Q(usage_since__lte=cut) | Q(usage_since__isnull=True, start_date__lte=cut)).select_related(
        'customer', 'plan')
    rolled = 0
    for sub in due:
        anchor = sub.usage_period_start()
        new_start = anchor + period * ((now - anchor) // period)
        throttled = sub.fup_applied or sub.daily_fup_date is not None
        old = {'fup_applied': sub.fup_applied, 'daily_fup_date': sub.daily_fup_date}
        # Compare-and-set on usage_since so two overlapping runs can't both roll.
        if not Subscription.objects.filter(pk=sub.pk, usage_since=sub.usage_since).update(
                usage_since=new_start, fup_applied=False, daily_fup_date=None, usage_alerts_sent=[],
                updated_at=now):
            continue
        rolled += 1
        logger.info("New FUP period for %s (%s) from %s", sub.customer.username, sub.plan.name, new_start)
        if throttled:
            try:
                network_automation.activate_customer(sub.customer, sub.plan)
            except Exception as e:
                Subscription.objects.filter(pk=sub.pk).update(**old)
                logger.error("New FUP period for %s, but full speed couldn't be pushed yet: %s",
                             sub.customer.username, e)
    return rolled


def _throttled_subscriptions(**filters):
    return list(Subscription.objects.filter(status='active', expiry_date__gt=timezone.now(), **filters).filter(
        Q(fup_applied=True) | Q(daily_fup_date=timezone.localdate())).select_related('customer', 'plan'))


@shared_task(bind=True, max_retries=5, default_retry_delay=60)
def reconcile_plan_fup(self, plan_id):
    """
    Straight after a plan's FUP settings change: lift it from whoever on
    that plan is now under the limit, without waiting for the per-minute
    sweep in enforce_subscription_fup. The opposite direction (limit
    lowered, FUP added) needs nothing here: the enforce_* tasks pick those
    up within a minute.
    """
    result = _lift_fups_no_longer_due(_throttled_subscriptions(plan_id=plan_id))
    if result['failed'] and not self.request.called_directly:
        raise self.retry()
    return result


@shared_task
def send_data_usage_alerts():
    """
    Tell customers on capped data plans when they pass each threshold in
    Settings -> Notifications (default 50/75/95% of the plan's data, hotspot
    plans). Each threshold is announced once per subscription; a jump past
    several in one poll sends only the highest. The 100% case needs no
    alert: enforce_subscription_data_limits ends the plan then.
    """
    from apps.notifications.models import NotificationSettings
    cfg = NotificationSettings.load()
    thresholds = cfg.usage_alert_threshold_list()
    types = cfg.usage_alert_service_type_list()
    if not (cfg.usage_alerts_enabled and thresholds and types):
        return 0
    subs = list(Subscription.objects.filter(
        status='active', expiry_date__gt=timezone.now(),
        plan__data_limit_gb__isnull=False, plan__data_limit_gb__gt=0, plan__service_type__in=types,
    ).select_related('plan'))
    if not subs:
        return 0
    used = _usage_by_subscription([s.pk for s in subs])
    queued = 0
    for sub in subs:
        limit = int(sub.plan.data_limit_gb * (1024 ** 3))
        percent = used.get(sub.pk, 0) * 100 / limit if limit else 0
        already = set(sub.usage_alerts_sent or [])
        crossed = [t for t in thresholds if percent >= t and t not in already]
        if not crossed or percent >= 100:
            continue
        sent = sorted(already | set(t for t in thresholds if percent >= t))
        # Claim the thresholds first (compare-and-set on the old list) so two
        # overlapping polls can't both send.
        if not Subscription.objects.filter(pk=sub.pk, usage_alerts_sent=sub.usage_alerts_sent).update(usage_alerts_sent=sent):
            continue
        from apps.notifications.tasks import send_data_usage_alert
        send_data_usage_alert.delay(sub.pk, max(crossed), used.get(sub.pk, 0))
        queued += 1
    return queued


def _static_targets_for_router(router):
    """Active static customers whose plan is served by this router."""
    targets = []
    subscriptions = Subscription.objects.filter(
        status='active', expiry_date__gt=timezone.now(),
        plan__service_type='static', customer__service_type='static',
        customer__static_ip_address__isnull=False,
    ).select_related('customer', 'plan')
    for subscription in subscriptions:
        plan_routers = subscription.plan.routers.filter(is_active=True)
        if plan_routers.exists() and not plan_routers.filter(pk=router.pk).exists():
            continue
        targets.append({
            'username': subscription.customer.username,
            'ip': str(subscription.customer.static_ip_address),
        })
    return targets


def _static_queue_delta(router, username, upload_raw, download_raw):
    """
    Bytes a static customer's simple queue moved since the last poll. Queue
    counters are cumulative and survive the device going offline, so the
    baseline is kept in StaticQueueCounter rather than ActiveSession. A
    counter that went backwards (router reboot, queue re-created) restarted
    from 0, so its raw value is all new. With no baseline yet, the current
    value becomes one -- falling back to the ActiveSession left from before
    StaticQueueCounter existed, so the upgrade doesn't re-count lifetime
    totals already recorded.
    """
    from apps.network.models import ActiveSession, StaticQueueCounter

    counter = StaticQueueCounter.objects.filter(router=router, username=username).first()
    if counter is None:
        legacy = ActiveSession.objects.filter(router=router, session_id=f"static-{username}").first()
        prev_up = legacy.upload_bytes if legacy else upload_raw
        prev_down = legacy.download_bytes if legacy else download_raw
    else:
        prev_up, prev_down = counter.upload_bytes, counter.download_bytes

    delta_up = upload_raw - prev_up if upload_raw >= prev_up else upload_raw
    delta_down = download_raw - prev_down if download_raw >= prev_down else download_raw
    StaticQueueCounter.objects.update_or_create(
        router=router, username=username,
        defaults={'upload_bytes': upload_raw, 'download_bytes': download_raw},
    )
    return delta_up, delta_down


def _find_customer(username, mac=None):
    """Roaming MAC-login sessions use the MAC as username, so fall back to it."""
    from apps.customers.models import Customer
    customer = Customer.objects.filter(username=username).first()
    if customer:
        return customer

    # Several customers can share one MAC (old voucher/guest accounts); the one
    # with a live subscription must win or its usage is never recorded.
    macs = [m for m in (mac, username if username and ':' in username else None) if m]
    for candidate_mac in macs:
        matches = Customer.objects.filter(hotspot_mac_address__iexact=candidate_mac)
        active = matches.filter(
            subscriptions__status='active', subscriptions__expiry_date__gt=timezone.now()
        ).order_by('-subscriptions__created_at').first()
        customer = active or matches.first()
        if customer:
            return customer
    return None

@shared_task
def poll_access_points():
    """Read the connected devices off every active access point (see
    services/access_points.py)."""
    from apps.network.services import access_points
    return access_points.poll_all()


def update_usage_record(username, delta_upload, delta_download, mac, ip, router_ip='', hotspot_server='',
                        access_point_id=None):
    """
    Add this poll's byte delta onto today's UsageRecord for a customer, so
    usage persists across disconnect/reconnect instead of being overwritten
    by the new session's reset-to-zero counters. Returns True if a record
    was created/updated, False otherwise.
    """
    if delta_upload <= 0 and delta_download <= 0:
        return False

    try:
        from apps.customers.models import Customer
        customer = _find_customer(username, mac)

        if not customer:
            logger.warning(f"Usage collection: Customer not found for {username}")
            return False

        # Newest first (Meta ordering is -created_at), so a just-lapsed row
        # still awaiting check_expired_subscriptions can't steal the usage.
        subscription = Subscription.objects.filter(
            customer=customer,
            status='active'
        ).first()

        if not subscription:
            return False

        # One accumulating record per customer per day per source IP. The
        # local (Africa/Nairobi) date, so a "day" of usage -- which the daily
        # FUP counts -- runs midnight to midnight here, not 03:00 to 03:00.
        today = timezone.localdate()

        # current_period(): after a renewal today's bytes go to a NEW
        # record, so the fresh count (Subscription.usage_since) doesn't
        # inherit the part of today used before it.
        # Per hotspot server too, so a customer roaming between spots that
        # share a router has each spot's data on its own record.
        usage_record = UsageRecord.objects.filter(
            customer=customer,
            subscription=subscription,
            created_at__date=today,
            framed_ip_address=ip,
            hotspot_server=hotspot_server or '',
            access_point_id=access_point_id,
        ).current_period().first()

        if usage_record:
            UsageRecord.objects.filter(pk=usage_record.pk).update(
                upload_bytes=F('upload_bytes') + delta_upload,
                download_bytes=F('download_bytes') + delta_download,
            )
        else:
            UsageRecord.objects.create(
                customer=customer,
                subscription=subscription,
                upload_bytes=delta_upload,
                download_bytes=delta_download,
                session_time_seconds=0,
                start_time=timezone.now(),
                nas_ip_address=router_ip or None,
                framed_ip_address=ip or None,
                hotspot_server=hotspot_server or '',
                access_point_id=access_point_id,
            )
        return True

    except Exception as e:
        logger.error(f"Error updating usage for {username}: {e}")
        return False

@shared_task
def sync_router_users(router_id):
    """
    Background "Sync Users" (see RouterViewSet.sync_users): push every
    active subscription to one router and record the outcome on
    Router.last_user_sync for the MikroTik page to poll. Any crash is
    recorded too, so it shows up on the page instead of being lost.
    """
    from apps.network.models import Router

    router = Router.objects.filter(pk=router_id).first()
    if not router:
        return
    state = dict(router.last_user_sync or {})
    try:
        result = network_automation.sync_all_users(router=router)
        state.update(
            status='error' if result.get('error') else 'done',
            success=result.get('success', []), failed=result.get('failed', []), error=result.get('error'),
        )
        if not result.get('error'):
            Router.objects.filter(pk=router_id).update(last_sync=timezone.now())
    except Exception as e:
        logger.exception("Sync users crashed for router %s", router_id)
        state.update(status='error', error=f'{type(e).__name__}: {e}')
    state['finished_at'] = timezone.now().isoformat()
    Router.objects.filter(pk=router_id).update(last_user_sync=state)


@shared_task
def sync_plan_to_routers(plan_id):
    """
    Sync a billing plan to its associated routers
    """
    try:
        from apps.billing.models import BillingPlan
        from apps.network.models import Router
        plan = BillingPlan.objects.get(id=plan_id)

        # Same fallback as network_automation.activate_customer: a plan with
        # no routers explicitly assigned applies to every active router, not
        # zero. Without this, a plan created/left with routers blank (the
        # UI's own "blank = all active routers" default) never got its
        # profile pushed anywhere -- so any customer activated on it failed,
        # since activate_customer WAS using this same "all active routers"
        # fallback for activation, just not for this sync.
        target_routers = plan.routers.filter(is_active=True)
        # Hotspot plans must exist on every router so a customer can roam.
        if plan.service_type in ['hotspot', 'both'] or not target_routers.exists():
            target_routers = Router.objects.filter(is_active=True)

        logger.info(f"Syncing plan {plan.name} to {target_routers.count()} routers...")

        for router in target_routers:
            try:
                mikrotik = MikroTikService(
                    host=router.ip_address,
                    username=router.username,
                    password=router.password,
                    port=router.port,
                    use_ssl=router.use_ssl
                )

                # Same gateway this router was provisioned with (see
                # provision_router) -- without it, a plan-specific PPPoE
                # profile has no local-address/remote-address of its own, so
                # a customer on it never actually draws an IP from the
                # PPPoE pool.
                pppoe_gateway = None
                try:
                    pppoe_net = ipaddress.ip_network(router.pppoe_subnet, strict=False)
                    pppoe_gateway = str(pppoe_net[1])
                except ValueError:
                    logger.error(f"{router.name}: invalid pppoe_subnet {router.pppoe_subnet!r}, leaving PPPoE profile's local-address unset")
                
                # Create/Update Hotspot Profile
                if plan.service_type in ['hotspot', 'both']:
                    # Rate limit format: rx/tx (upload/download from client view?)
                    # MikroTik rate-limit: rx-rate/tx-rate [rx-burst-rate/tx-burst-rate] [rx-burst-threshold/tx-burst-threshold] [rx-burst-time/tx-burst-time] [priority] [min-rx-rate/min-tx-rate]
                    # Usually "upload/download" or "rx/tx"
                    # Let's assume upload/download 
                    rate_limit = f"{plan.upload_speed}M/{plan.download_speed}M"
                    res_hotspot = mikrotik.add_hotspot_profile(plan.mikrotik_profile, rate_limit)
                    if not res_hotspot['success']:
                         res_hotspot = mikrotik.update_hotspot_profile(plan.mikrotik_profile, rate_limit)
                    if plan.fup_limit_gb is not None:
                        fup_rate_limit = f"{plan.fup_upload_speed}M/{plan.fup_download_speed}M"
                        fup_profile = plan.get_fup_mikrotik_profile()
                        fup_hotspot = mikrotik.add_hotspot_profile(fup_profile, fup_rate_limit)
                        if not fup_hotspot['success']:
                            fup_hotspot = mikrotik.update_hotspot_profile(fup_profile, fup_rate_limit)
                        if not fup_hotspot['success']:
                            logger.error(f"{router.name}: Hotspot FUP profile sync failed: {fup_hotspot.get('error')}")
                    refreshed = mikrotik.refresh_hotspot_sessions()
                    if refreshed.get('refreshed'):
                        logger.info(f"{router.name}: reconnected sessions to apply new speed: {refreshed['refreshed']}")
                else:
                    res_hotspot = {'success': True} # Skip if not hotspot plan
                
                # Create/Update PPPoE Profile
                if plan.service_type in ['pppoe', 'both']:
                    rate_limit = f"{plan.upload_speed}M/{plan.download_speed}M"
                    # PPPoE auto-bypass logic: when a PPPoE user connects, add
                    # them to the Hotspot IP binding as bypassed (so they
                    # don't also get hit by the hotspot walled garden/login),
                    # and remove that binding again when they disconnect.
                    on_up = (
                        f'/ip hotspot ip-binding add mac-address=$"caller-id" '
                        f'type=bypassed server=all comment="pppoe-$user";'
                    )
                    on_down = (
                        f'/ip hotspot ip-binding remove [find comment="pppoe-$user"];'
                    )

                    res_pppoe = mikrotik.add_pppoe_profile(
                        name=plan.mikrotik_profile,
                        rate_limit=rate_limit,
                        remote_address='pppoe_pool',
                        local_address=pppoe_gateway,
                        on_up=on_up,
                        on_down=on_down
                    )

                    logger.info(f"Add PPPoE Profile Response: {res_pppoe}")

                    if not res_pppoe['success']:
                        # Try update if add failed (likely exists)
                        res_pppoe = mikrotik.update_pppoe_profile(
                            name=plan.mikrotik_profile,
                            rate_limit=rate_limit,
                            remote_address='pppoe_pool',
                            local_address=pppoe_gateway,
                            on_up=on_up,
                            on_down=on_down
                        )

                    if res_pppoe['success']:
                        logger.info(f"{router.name}: PPPoE Profile {plan.mikrotik_profile} synced.")
                    else:
                        logger.error(f"{router.name}: PPPoE Sync Failed: {res_pppoe.get('error')}")
                    if plan.fup_limit_gb is not None:
                        fup_profile = plan.get_fup_mikrotik_profile()
                        fup_rate_limit = f"{plan.fup_upload_speed}M/{plan.fup_download_speed}M"
                        fup_pppoe = mikrotik.add_pppoe_profile(
                            name=fup_profile,
                            rate_limit=fup_rate_limit,
                            remote_address='pppoe_pool',
                            local_address=pppoe_gateway,
                            on_up=on_up,
                            on_down=on_down,
                        )
                        if not fup_pppoe['success']:
                            fup_pppoe = mikrotik.update_pppoe_profile(
                                name=fup_profile,
                                rate_limit=fup_rate_limit,
                                remote_address='pppoe_pool',
                                local_address=pppoe_gateway,
                                on_up=on_up,
                                on_down=on_down,
                            )
                        if not fup_pppoe['success']:
                            logger.error(f"{router.name}: PPPoE FUP profile sync failed: {fup_pppoe.get('error')}")
                    if plan.has_daily_fup:
                        # Same profile shape as the plan's, at the daily-FUP
                        # rate; enforce_daily_fup moves secrets onto it.
                        dfup_profile = plan.get_daily_fup_mikrotik_profile()
                        dfup_rate = f"{plan.daily_fup_upload_speed}M/{plan.daily_fup_download_speed}M"
                        dfup_kwargs = dict(name=dfup_profile, rate_limit=dfup_rate, remote_address='pppoe_pool',
                                           local_address=pppoe_gateway, on_up=on_up, on_down=on_down)
                        dfup = mikrotik.add_pppoe_profile(**dfup_kwargs)
                        if not dfup['success']:
                            dfup = mikrotik.update_pppoe_profile(**dfup_kwargs)
                        if not dfup['success']:
                            logger.error(f"{router.name}: PPPoE daily FUP profile sync failed: {dfup.get('error')}")
                    # New speeds (plan, FUP or daily FUP) reach customers
                    # already connected -- otherwise only after a redial.
                    plan_profiles = [plan.mikrotik_profile]
                    if plan.fup_limit_gb is not None:
                        plan_profiles.append(plan.get_fup_mikrotik_profile())
                    if plan.has_daily_fup:
                        plan_profiles.append(plan.get_daily_fup_mikrotik_profile())
                    refreshed = mikrotik.refresh_pppoe_sessions(plan_profiles)
                    if refreshed.get('refreshed'):
                        logger.info(f"{router.name}: reconnected PPPoE sessions to apply new speed: "
                                    f"{refreshed['refreshed']}")
                else:
                    res_pppoe = {'success': True}  # Skip if not a PPPoE plan

                # Static plans have no router profile; each customer has their own queue.
                if plan.service_type == 'static':
                    static = network_automation.sync_static_plan(plan, router, mikrotik)
                    for err in static['failed']:
                        logger.error(f"{router.name}: Static sync failed: {err}")
                    logger.info(f"{router.name}: Static plan {plan.name} queues synced: {static['success']}")

                if res_hotspot['success']:
                     logger.info(f"{router.name}: Hotspot Profile {plan.mikrotik_profile} synced.")
                else:
                     logger.error(f"{router.name}: Hotspot Sync Failed: {res_hotspot.get('error')}")

                logger.info(f"Synced plan {plan.name} to router {router.name}")
                
            except Exception as e:
                logger.error(f"Failed to sync plan {plan.name} to router {router.name}: {e}")
                
    except Exception as e:
         logger.error(f"Error in sync_plan_to_routers: {e}")

@shared_task
def sync_pppoe_secrets():
    """
    Periodically sync all active PPPoE/Hotspot users to the router.
    Useful for consistency checks or restoring state after router reboot.
    """
    logger.info("Starting periodic customer sync...")
    try:
        results = network_automation.sync_all_users()
        logger.info(f"Sync completed. Success: {len(results['success'])}, Failed: {len(results['failed'])}")
        return results
    except Exception as e:
        logger.error(f"Error in sync_pppoe_secrets: {e}")

@shared_task
def check_expired_subscriptions():
    """
    Check for expired subscriptions and suspend them
    """
    logger.info("Checking for expired subscriptions...")
    try:
        expired_subs = Subscription.objects.filter(
            status='active',
            expiry_date__lte=timezone.now()
        )
        
        from apps.billing.services import auto_renew_from_balance

        count = 0
        renewed_count = 0
        for sub in expired_subs:
            # Money on account renews the current plan instead (see
            # auto_renew_from_balance); a failure there must not stop the
            # expiry -- they're then expired as usual.
            try:
                if auto_renew_from_balance(sub):
                    logger.info(f"Renewed {sub.plan.name} for {sub.customer.username} from their balance")
                    renewed_count += 1
                    continue
            except Exception:
                logger.exception(f"Auto-renewal from balance failed for {sub.customer.username}")
            logger.info(f"Suspending expired subscription for {sub.customer.username}")
            
            # 1. Update DB Status
            sub.status = 'expired'
            sub.save()

            # No "you've been suspended" message when they've already renewed.
            renewed = Subscription.objects.filter(
                customer_id=sub.customer_id, status='active', expiry_date__gt=timezone.now()
            ).exists()
            if not renewed:
                from apps.notifications.tasks import send_suspension_notice
                send_suspension_notice.delay(sub.customer_id, sub.id)

            # 2. Trigger Network Suspension
            # Handled by the Subscription signal we just added? 
            # SIGNAL CHECK: We added a signal that calls suspend_customer if status is 'expired'.
            # So sub.save() above should trigger the signal.
            
            # Use manual trigger just in case signal fails or to be explicit?
            # Signal is cleaner, but let's trust the signal for now since we just verified/added it.
            # Wait, signals run synchronously in save(). So it will run.
            
            count += 1
            
        from apps.billing.services import reconcile_customer_statuses
        fixed = reconcile_customer_statuses()
        if fixed:
            logger.warning(f"Marked {fixed} customer(s) with a live subscription back to active")

        logger.info(f"Expiration check completed. Suspended {count}, renewed {renewed_count} from balance.")
        return count
        
    except Exception as e:
        logger.error(f"Error checking expired subscriptions: {e}")


@shared_task(time_limit=60 * 60 * 2, soft_time_limit=60 * 60 * 2 - 60)
def run_load_test(test_id):
    """Run one load test end to end (services/loadtest.py)."""
    from apps.network.services import loadtest
    loadtest.run(test_id)


UNPAID_SWEEP_GRACE_MINUTES = 10


def _has_live_hotspot_plan(session, now):
    """Does any account behind this session -- its matched customer, an
    account with its username, or one holding its MAC -- have a live plan?"""
    from apps.customers.models import Customer
    macs = {m.upper() for m in (session.mac_address, session.username if ':' in (session.username or '') else None) if m}
    accounts = Customer.objects.filter(
        Q(pk=session.customer_id) | Q(username=session.username) | Q(hotspot_mac_address__in=macs)
    )
    return Subscription.objects.filter(customer__in=accounts, status='active', expiry_date__gt=now).exists()


@shared_task
def cut_off_unpaid_hotspot_sessions():
    """
    Safety net: log off hotspot devices that are online with no paid plan.

    Expiry suspends a customer on the routers once (billing/signals.py), and
    a failure there -- the router unreachable at that moment, e.g. a remote
    site whose WireGuard tunnel had dropped -- is only logged. The device's
    roaming MAC login (a hotspot user named after the MAC) then stayed
    enabled, and it kept reconnecting for free: the "no plan" rows on the
    Online Users page, people whose plan had ended days before. Suspension
    also only covered the customer's *current* MAC and their username's
    cookies, so a device whose MAC had since moved to another account was
    missed the same way.

    Every 5 minutes, for each hotspot session (ActiveSession, refreshed by
    the usage poll) on a router that is reachable: if no account behind it
    has a live plan (_has_live_hotspot_plan) and the last plan ended more
    than UNPAID_SWEEP_GRACE_MINUTES ago (leaves the normal expiry run and a
    payment in flight alone), disable its login -- the username's user, the
    MAC user and their cookies -- and disconnect it on that router. A device
    that pays again is re-enabled by the normal activation. Load-test
    customers are skipped. Returns how many sessions were cut off.
    """
    from datetime import timedelta
    from apps.network.models import ActiveSession
    from apps.network.services.network_automation import is_load_test_customer

    now = timezone.now()
    grace = now - timedelta(minutes=UNPAID_SWEEP_GRACE_MINUTES)
    cut = 0
    sessions = ActiveSession.objects.filter(session_type='hotspot').select_related('customer', 'router')
    for session in sessions:
        router, customer = session.router, session.customer
        if not router or not router.is_active or router_status.known_offline(router):
            continue
        if customer is None or is_load_test_customer(customer) or _has_live_hotspot_plan(session, now):
            continue
        last = Subscription.objects.filter(customer=customer).order_by('-expiry_date').first()
        if last and last.expiry_date > grace:
            continue

        mikrotik = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                                   port=router.port, use_ssl=router.use_ssl)
        mac = (session.mac_address or (session.username if ':' in (session.username or '') else '') or '').upper()
        results = [mikrotik.disable_hotspot_user(session.username)]
        if mac:
            results.append(mikrotik.set_hotspot_mac_user(mac, 'default', disabled=True))
            mikrotik.remove_hotspot_cookie(mac)
        mikrotik.remove_hotspot_cookie(session.username)
        results.append(mikrotik.disconnect_hotspot_session(session.username))
        if mac:
            mikrotik.disconnect_hotspot_by_mac(mac)
        ended = timezone.localtime(last.expiry_date).strftime('%d %b %H:%M') if last else 'never had one'
        if all(r.get('success') for r in results):
            session.delete()
            cut += 1
            logger.warning(f"Cut off unpaid hotspot session {session.username} ({customer.username}) on "
                           f"{router.name}: no live plan (last plan ended {ended})")
        else:
            errors = '; '.join(str(r.get('error')) for r in results if not r.get('success'))
            logger.error(f"Could not cut off unpaid hotspot session {session.username} on {router.name}: {errors}")
    return cut
