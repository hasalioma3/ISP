"""
Hotspot free trial (FreeTrialSettings): a guest on the captive portal taps
"Try free" and gets a few minutes of internet, once per device and phone
number every N days.

The guest account is the same one a paid hotspot purchase from that phone
on that device uses ("<phone>_<last 4 of MAC>", payments/views.py
initiate_payment), so if they then buy a plan the trial row simply becomes
the paid plan (billing.services.apply_subscription) -- no second account,
no credit for the free minutes.

The limit is enforced on BOTH the MAC and the phone: changing either one
alone doesn't earn another trial. Neither is proof of identity (a phone
number isn't verified here, and some phones randomise their MAC per
network), so keep the trial short; it is a taster, not a free plan.
"""
import logging
import re
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import BillingPlan, FreeTrialSettings, FreeTrialUse, Subscription
from apps.customers.permissions import RoleAllowed

logger = logging.getLogger(__name__)
MAC_RE = re.compile(r'^([0-9A-F]{2}:){5}[0-9A-F]{2}$')


def _normalise_mac(raw):
    hexits = re.sub(r'[^0-9A-Fa-f]', '', raw or '').upper()
    return ':'.join(hexits[i:i + 2] for i in range(0, 12, 2)) if len(hexits) == 12 else ''


def _next_allowed(cfg, mac, phone):
    """When this device/phone may take a trial again, or None if it may now."""
    prior = FreeTrialUse.objects.filter(Q(mac_address=mac) | Q(phone_number=phone))
    if cfg.every_days:
        prior = prior.filter(created_at__gt=timezone.now() - timedelta(days=cfg.every_days))
    last = prior.order_by('-created_at').first()
    if not last:
        return None
    return last.created_at + timedelta(days=cfg.every_days) if cfg.every_days else 'never'


class FreeTrialView(APIView):
    """
    GET  -- {enabled, minutes} for the captive portal (public).
    POST {mac, phone_number} -- start a trial; returns the hotspot login the
    portal submits to the router, like after a purchase.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        cfg = FreeTrialSettings.load()
        available = bool(cfg.enabled and cfg.plan_id and cfg.plan.is_active)
        return Response({'enabled': available, 'minutes': cfg.minutes if available else 0})

    def post(self, request):
        from apps.customers.models import Customer
        from apps.network.models import HotspotUser
        from apps.payments.services.phone_hash import local_phone, normalize_phone

        cfg = FreeTrialSettings.load()
        if not (cfg.enabled and cfg.plan_id and cfg.plan.is_active):
            return Response({'error': 'The free trial is not available right now.'}, status=status.HTTP_400_BAD_REQUEST)

        mac = _normalise_mac(request.data.get('mac'))
        if not mac:
            return Response({'error': 'Your device could not be identified. Reconnect to the WiFi and try again.'},
                            status=status.HTTP_400_BAD_REQUEST)
        raw_phone = (request.data.get('phone_number') or '').strip()
        full = normalize_phone(raw_phone)
        if not (full.isdigit() and len(full) == 12):
            return Response({'error': 'Enter your phone number, e.g. 0712345678.'}, status=status.HTTP_400_BAD_REQUEST)
        phone = local_phone(raw_phone)

        nxt = _next_allowed(cfg, mac, phone)
        if nxt == 'never':
            return Response({'error': "You've already used your free trial. Choose a package to continue."},
                            status=status.HTTP_400_BAD_REQUEST)
        if nxt:
            when = timezone.localtime(nxt).strftime('%d %b at %H:%M')
            return Response({'error': f"You've used your free trial. The next one is available on {when}. "
                                      f"Choose a package to continue now."}, status=status.HTTP_400_BAD_REQUEST)

        username = f"{phone}_{mac.replace(':', '')[-4:]}"
        customer = Customer.objects.filter(username=username).first()
        if customer is None:
            customer = Customer.objects.create_user(
                username=username, password=phone, phone_number=phone, service_type='hotspot',
                status='active', is_verified=True, hotspot_mac_address=mac,
            )
        elif customer.hotspot_mac_address != mac:
            customer.hotspot_mac_address = mac
            customer.save()

        if Subscription.objects.filter(customer=customer, status='active', expiry_date__gt=timezone.now(),
                                       plan__service_type='hotspot').exists():
            return Response({'error': 'You already have an active package on this device.'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                now = timezone.now()
                # Not deferrable: nothing was paid, so if the router can't take
                # the login the trial simply isn't started (and isn't used up).
                sub = Subscription.objects.create(customer=customer, plan=cfg.plan, status='active', is_trial=True,
                                                  expiry_date=now + timedelta(minutes=cfg.minutes))
                FreeTrialUse.objects.create(mac_address=mac, phone_number=phone, customer=customer,
                                            subscription=sub, minutes=cfg.minutes)
        except Exception as e:
            logger.error(f"Free trial for {username} failed: {e}")
            return Response({'error': "We couldn't start your free trial just now. Please try again in a minute."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)

        login = HotspotUser.objects.filter(customer=customer).first()
        return Response({
            'success': True,
            'message': f'Enjoy {cfg.minutes} free minutes!',
            'minutes': cfg.minutes,
            'username': login.username if login else None,
            'password': login.password if login else None,
        })


class FreeTrialSettingsView(APIView):
    """GET/PATCH the trial settings (admin), with recent use."""
    permission_classes = [RoleAllowed('admin')]

    def _payload(self, cfg):
        now = timezone.now()
        uses = FreeTrialUse.objects.all()
        recent = list(uses.select_related('customer')[:10])
        return {
            'enabled': cfg.enabled, 'minutes': cfg.minutes, 'every_days': cfg.every_days,
            'plan': cfg.plan_id, 'plan_name': cfg.plan.name if cfg.plan_id else None,
            'used_today': uses.filter(created_at__date=timezone.localdate()).count(),
            'used_last_7_days': uses.filter(created_at__gt=now - timedelta(days=7)).count(),
            'recent': [{'when': u.created_at, 'phone_number': u.phone_number, 'mac_address': u.mac_address,
                        'minutes': u.minutes, 'customer': u.customer.username if u.customer_id else None}
                       for u in recent],
        }

    def get(self, request):
        return Response(self._payload(FreeTrialSettings.load()))

    def patch(self, request):
        cfg = FreeTrialSettings.load()
        data = request.data
        try:
            if 'minutes' in data:
                minutes = int(data['minutes'])
                if not 1 <= minutes <= 1440:
                    raise ValueError
                cfg.minutes = minutes
            if 'every_days' in data:
                every = int(data['every_days'])
                if not 0 <= every <= 365:
                    raise ValueError
                cfg.every_days = every
        except (TypeError, ValueError):
            return Response({'error': 'Minutes must be 1-1440 and "every" 0-365 days (0 = only once).'},
                            status=status.HTTP_400_BAD_REQUEST)
        if 'plan' in data:
            if data['plan'] in (None, ''):
                cfg.plan = None
            else:
                plan = BillingPlan.objects.filter(pk=data['plan'], service_type='hotspot').first()
                if not plan:
                    return Response({'error': 'Choose a hotspot plan for the trial speed.'},
                                    status=status.HTTP_400_BAD_REQUEST)
                cfg.plan = plan
        if 'enabled' in data:
            cfg.enabled = str(data['enabled']).lower() in ('true', '1', 'yes')
        if cfg.enabled and not cfg.plan_id:
            return Response({'error': 'Choose the hotspot plan whose speed the trial uses before turning it on.'},
                            status=status.HTTP_400_BAD_REQUEST)
        cfg.save()
        return Response(self._payload(cfg))


class FreeTrialUsesView(APIView):
    """
    GET ?page=&search=&start_date=&end_date= -- everyone who took a free
    trial, newest first, 20 per page (admin). `bought_after` says whether
    that account paid for a package (STK/till/cash, not balance re-use) at
    or after the trial -- i.e. whether the trial turned into a sale.
    Dates are Nairobi calendar days, both ends inclusive.
    """
    permission_classes = [RoleAllowed('admin')]
    PAGE_SIZE = 20

    def get(self, request):
        from datetime import date
        from django.db.models import Exists, OuterRef
        from apps.billing.models import Transaction

        params = request.query_params
        uses = FreeTrialUse.objects.select_related('customer').annotate(
            bought_after=Exists(Transaction.objects.filter(
                customer=OuterRef('customer'), status='completed', created_at__gte=OuterRef('created_at'),
            ).exclude(payment_method='balance')),
        )
        search = (params.get('search') or '').strip()
        if search:
            uses = uses.filter(Q(phone_number__icontains=search) | Q(mac_address__icontains=search)
                               | Q(customer__username__icontains=search))
        for key, lookup in (('start_date', 'created_at__date__gte'), ('end_date', 'created_at__date__lte')):
            try:
                if params.get(key):
                    uses = uses.filter(**{lookup: date.fromisoformat(params[key])})
            except ValueError:
                return Response({'error': f'{key} must be a date like 2026-12-01.'}, status=status.HTTP_400_BAD_REQUEST)

        total = uses.count()
        bought = uses.filter(bought_after=True).count()
        try:
            page = max(1, int(params.get('page') or 1))
        except ValueError:
            page = 1
        rows = uses.order_by('-created_at')[(page - 1) * self.PAGE_SIZE: page * self.PAGE_SIZE]
        return Response({
            'count': total,
            'bought_after': bought,
            'page': page,
            'pages': max(1, -(-total // self.PAGE_SIZE)),
            'results': [{
                'id': u.pk, 'when': u.created_at, 'phone_number': u.phone_number, 'mac_address': u.mac_address,
                'minutes': u.minutes, 'customer_id': u.customer_id,
                'customer': u.customer.username if u.customer_id else None,
                'bought_after': u.bought_after,
            } for u in rows],
        })
