from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import permissions, status
from django.db.models import Sum, Count, F, Q
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone
from datetime import timedelta
import datetime as dt
import csv
from django.http import HttpResponse

from apps.billing.models import Transaction, Subscription, UsageRecord, BillingPlan, Voucher
from apps.customers.models import Customer
from apps.network.models import Router, ActiveSession, PPPoESecret, HotspotUser
from apps.customers.permissions import RoleAllowed
from apps.payments.models import C2BPayment
from apps.payments.services.payer_name import payer_display_name
from apps.analytics.utils import report_window
from apps.analytics.exports import Section, export_format, export_response


def mask_msisdn(value):
    """
    '254722618418' / '0722618418' -> '0722 ••• 418' for admin lists. A C2B
    payer may only have Safaricom's SHA-256 hash, which isn't a number at
    all -- that (or anything else unparseable) masks to ''.
    """
    raw = (value or '').strip().replace(' ', '').replace('-', '').lstrip('+')
    if not raw.isdigit():
        return ''  # e.g. a hex hash -- picking its digits out would invent a number
    digits = raw
    if len(digits) == 12 and digits.startswith('254'):
        digits = '0' + digits[3:]
    if len(digits) != 10:
        return ''
    return f'{digits[:4]} ••• {digits[-3:]}'


def _last_transactions(limit=6):
    """
    Latest completed payments for the dashboard's live Payments feed.
    Phone numbers are masked here, not in the browser, so the admin list
    never receives the full number.
    """
    return [
        {
            'username': t.customer.username,
            'name': t.customer.get_full_name() or t.customer.username,
            'amount': float(t.amount),
            'date': t.created_at,
            'method': t.payment_method,
            'receipt': t.mpesa_receipt_number or '',
            'phone': mask_msisdn(t.mpesa_phone_number or t.customer.phone_number),
            'service_type': t.customer.service_type,
            'plan': t.subscription.plan.name if t.subscription_id and t.subscription.plan_id else '',
        }
        for t in Transaction.objects.filter(status='completed').select_related(
            'customer', 'subscription__plan'
        ).order_by('-created_at')[:limit]
    ]


GATEWAY_FAILED_KEY = 'dashboard:mpesa_gateway_failed'
GATEWAY_CHECKING_KEY = 'dashboard:mpesa_gateway_checking'


def _check_gateway():
    from django.core.cache import cache
    from apps.payments.services.mpesa_service import mpesa_service
    try:
        if not mpesa_service.get_access_token():
            # Remember the failure for a while so every dashboard load
            # doesn't start another 30s attempt against an unreachable API.
            cache.set(GATEWAY_FAILED_KEY, True, 120)
    finally:
        cache.delete(GATEWAY_CHECKING_KEY)


def _gateway_status():
    """True/False when known, None while a background check is running."""
    import threading
    from django.core.cache import cache
    if cache.get('mpesa_access_token'):
        return True
    if cache.get(GATEWAY_FAILED_KEY):
        return False
    # add() only succeeds for the first caller, so concurrent loads start
    # one check between them; the 60s expiry covers a thread that dies.
    if cache.add(GATEWAY_CHECKING_KEY, True, 60):
        threading.Thread(target=_check_gateway, daemon=True).start()
    return None


def can_see_income(user):
    """Technicians manage the network, not the books -- keep revenue
    figures out of their API responses entirely, not just hidden in the UI."""
    return user.is_superuser or user.role != 'technician'


class DashboardStatsView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        now = timezone.now()
        # Nairobi days and months, not UTC ones (for the first three hours
        # of a day/month the UTC one is still the previous).
        local_now = timezone.localtime(now)
        start_of_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_month = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # Active Subscribers
        active_subs = Subscription.objects.filter(status='active', expiry_date__gt=now).count()
        expired_subs = Subscription.objects.filter(status='expired').count()

        # Revenue today / this month
        revenue_today = Transaction.objects.filter(
            status='completed', created_at__gte=start_of_today
        ).aggregate(total=Sum('amount'))['total'] or 0
        revenue_month = Transaction.objects.filter(
            status='completed',
            created_at__gte=start_of_month
        ).aggregate(total=Sum('amount'))['total'] or 0

        # Usage this Month (GB)
        usage_bytes = UsageRecord.objects.filter(
            start_time__gte=start_of_month
        ).aggregate(
            total_up=Sum('upload_bytes'),
            total_down=Sum('download_bytes')
        )
        total_bytes = (usage_bytes['total_up'] or 0) + (usage_bytes['total_down'] or 0)
        usage_gb = round(total_bytes / (1024**3), 2)

        # New Customers
        new_customers = Customer.objects.filter(created_at__gte=start_of_month).count()
        new_this_week = Customer.objects.filter(created_at__gte=now - timedelta(days=7)).count()
        total_customers = Customer.objects.count()

        # Rolling 30-day collections vs the 30 days before, for the
        # dashboard's revenue KPI and its % change.
        completed = Transaction.objects.filter(status='completed')
        revenue_30d = completed.filter(created_at__gte=now - timedelta(days=30)).aggregate(
            total=Sum('amount'), n=Count('id'))
        revenue_prev_30d = completed.filter(
            created_at__gte=now - timedelta(days=60), created_at__lt=now - timedelta(days=30)
        ).aggregate(total=Sum('amount'))['total'] or 0
        avg_ticket_30d = (
            float(revenue_30d['total']) / revenue_30d['n'] if revenue_30d['n'] else 0
        )
        # This calendar month so far vs the same stretch of last month (1st
        # up to the same day and time), for the dashboard's revenue KPI --
        # a month is what gets compared, and a fair % change needs equal
        # lengths, not a whole last month against a half-done one.
        month_so_far = completed.filter(created_at__gte=start_of_month).aggregate(total=Sum('amount'), n=Count('id'))
        start_of_last_month = (start_of_month - timedelta(days=1)).replace(day=1)
        last_month_cutoff = min(start_of_last_month + (local_now - start_of_month), start_of_month)
        revenue_prev_month_to_date = completed.filter(
            created_at__gte=start_of_last_month, created_at__lt=last_month_cutoff,
        ).aggregate(total=Sum('amount'))['total'] or 0
        avg_ticket_month = float(month_so_far['total']) / month_so_far['n'] if month_so_far['n'] else 0

        # STK push success rate this month: of the prompts that reached a
        # final state, how many were paid. Still-open prompts are left out so
        # a burst of in-flight requests doesn't read as failures.
        from apps.payments.models import PaymentRequest
        stk = PaymentRequest.objects.filter(created_at__gte=start_of_month).aggregate(
            done=Count('id', filter=Q(status='completed')),
            final=Count('id', filter=Q(status__in=['completed', 'failed', 'timeout', 'cancelled'])),
        )
        stk_success_rate = round(stk['done'] / stk['final'] * 100, 1) if stk['final'] else None

        # Live online counts (kept fresh by the collect_usage_statistics
        # celery task, not queried live from routers on every page load)
        hotspot_online = ActiveSession.objects.filter(session_type='hotspot').count()
        pppoe_online = ActiveSession.objects.filter(session_type='pppoe').count()
        static_online = ActiveSession.objects.filter(session_type='static').count()

        # Per-router summary for the Router View panel
        routers = []
        for router in Router.objects.filter(is_active=True):
            routers.append({
                'id': router.id,
                'name': router.name,
                'online': ActiveSession.objects.filter(router=router).count(),
                'valid': (
                    PPPoESecret.objects.filter(router=router, status='enabled').count() +
                    HotspotUser.objects.filter(router=router, status='enabled').count()
                ),
                'invalid': (
                    PPPoESecret.objects.filter(router=router, status='disabled').count() +
                    HotspotUser.objects.filter(router=router, status='disabled').count()
                ),
                # Last known state (see apps.network.services.router_status),
                # so the Sites card renders before the live health poll lands.
                'is_online': router.is_online,
                'last_seen_at': router.last_seen_at,
                'board_name': (router.last_health or {}).get('board_name'),
            })

        show_income = can_see_income(request.user)

        return Response({
            'active_subscribers': active_subs,
            'expired_subscribers': expired_subs,
            'income_today': revenue_today if show_income else None,
            'monthly_revenue': revenue_month if show_income else None,
            'monthly_usage_gb': usage_gb,
            'new_customers': new_customers,
            'new_this_week': new_this_week,
            'total_customers': total_customers,
            'revenue_30d': float(revenue_30d['total'] or 0) if show_income else None,
            'revenue_prev_30d': float(revenue_prev_30d) if show_income else None,
            'avg_ticket_30d': round(avg_ticket_30d, 2) if show_income else None,
            'revenue_prev_month_to_date': float(revenue_prev_month_to_date) if show_income else None,
            'avg_ticket_month': round(avg_ticket_month, 2) if show_income else None,
            'stk_success_rate': stk_success_rate if show_income else None,
            'hotspot_online': hotspot_online,
            'pppoe_online': pppoe_online,
            'static_online': static_online,
            'total_online': hotspot_online + pppoe_online + static_online,
            'routers': routers,
        })

class IncomeReportView(APIView):
    permission_classes = [RoleAllowed('admin', 'sales')]

    def get(self, request):
        export = export_format(request)
        start_date_str = request.query_params.get('start_date')
        end_date_str = request.query_params.get('end_date')
        
        now = timezone.now()
        end_date = now
        start_date = now - timedelta(days=30)
        
        if start_date_str:
            try:
                parsed = timezone.datetime.fromisoformat(start_date_str)
                start_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
            except: pass
        if end_date_str:
            try:
                parsed = timezone.datetime.fromisoformat(end_date_str)
                end_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                # A date-only string parses to midnight -- as a range's upper
                # bound that excludes the entire day it names, since almost
                # every transaction happens after 00:00. Push it to the last
                # instant of that day instead.
                end_date = end_date.replace(hour=23, minute=59, second=59, microsecond=999999)
            except: pass
            
        # Daily Revenue Aggregation
        daily_revenue = Transaction.objects.filter(
            status='completed',
            created_at__range=(start_date, end_date)
        ).annotate(
            date=TruncDate('created_at')
        ).values('date').annotate(
            total=Sum('amount'),
            count=Count('id')
        ).order_by('date')
        
        if export:
            rows = [[e['date'], e['count'], float(e['total'] or 0)] for e in daily_revenue]
            first, last = timezone.localtime(start_date).date(), timezone.localtime(end_date).date()
            return export_response(
                export,
                filename=f'revenue_{first}_{last}',
                title='Revenue report',
                subtitle=f"Completed payments, {first:%d %b %Y} to {last:%d %b %Y}",
                summary=[
                    ('Total revenue', f"KES {sum(r[2] for r in rows):,.2f}"),
                    ('Payments', sum(r[1] for r in rows)),
                    ('Days with payments', len(rows)),
                ],
                sections=Section(['Date', 'Transactions', 'Revenue (KES)'], rows, numeric=(1, 2)),
            )
            
        return Response(daily_revenue)

class UsageReportView(APIView):
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        # Top users by usage (past 30 days)
        limit = int(request.query_params.get('limit', 10))
        start_date = timezone.now() - timedelta(days=30)
        
        top_users = UsageRecord.objects.filter(
            start_time__gte=start_date
        ).values(
            'customer__username', 'customer__first_name', 'customer__last_name'
        ).annotate(
            total_up=Sum('upload_bytes'),
            total_down=Sum('download_bytes')
        ).annotate(
            total_bytes=F('total_up') + F('total_down')
        ).order_by('-total_bytes')[:limit]
        
        data = []
        for user in top_users:
            full_name = f"{user['customer__first_name']} {user['customer__last_name']}".strip() or user['customer__username']
            data.append({
                'username': user['customer__username'],
                'name': full_name,
                'upload_gb': round((user['total_up'] or 0) / (1024**3), 2),
                'download_gb': round((user['total_down'] or 0) / (1024**3), 2),
                'total_gb': round((user['total_bytes'] or 0) / (1024**3), 2)
            })

        return Response(data)


class VoucherUsageReportView(APIView):
    permission_classes = [RoleAllowed('admin', 'sales')]

    def get(self, request):
        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')
        search = request.query_params.get('search', '').strip()
        export = export_format(request)

        try:
            page = max(int(request.query_params.get('page', 1)), 1)
            page_size = min(max(int(request.query_params.get('page_size', 25)), 1), 200)
            if start_date:
                start_date = dt.date.fromisoformat(start_date)
            if end_date:
                end_date = dt.date.fromisoformat(end_date)
        except (TypeError, ValueError):
            return Response(
                {'error': 'page, page_size, start_date, or end_date is invalid'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        vouchers = Voucher.objects.filter(
            status='used', used_at__isnull=False
        ).select_related('used_by', 'plan', 'batch')
        if start_date:
            vouchers = vouchers.filter(used_at__date__gte=start_date)
        if end_date:
            vouchers = vouchers.filter(used_at__date__lte=end_date)
        if search:
            vouchers = vouchers.filter(
                Q(code__icontains=search)
                | Q(used_mac__icontains=search)
                | Q(used_by__username__icontains=search)
                | Q(used_by__first_name__icontains=search)
                | Q(used_by__last_name__icontains=search)
                | Q(plan__name__icontains=search)
            )
        vouchers = vouchers.order_by('-used_at', '-id')

        def serialize_voucher(voucher):
            customer = voucher.used_by
            customer_name = ''
            if customer:
                customer_name = customer.full_name
            return {
                'id': voucher.id,
                'voucher_code': voucher.code,
                'mac_address': voucher.used_mac or '',
                'customer_username': customer.username if customer else '',
                'customer_name': customer_name,
                'plan_name': voucher.plan.name if voucher.plan else '',
                'amount': str(voucher.amount) if voucher.amount is not None else '',
                'used_at': voucher.used_at,
            }

        if export:
            rows = []
            for voucher in vouchers.iterator():
                row = serialize_voucher(voucher)
                rows.append([
                    row['voucher_code'], row['mac_address'], row['customer_username'],
                    row['customer_name'], row['plan_name'], row['amount'], row['used_at'],
                ])
            period = ' to '.join(str(d) for d in (start_date, end_date) if d) or 'All time'
            return export_response(
                export,
                filename='voucher_usage_report',
                title='Voucher usage',
                subtitle=f"Redeemed vouchers · {period}" + (f" · search '{search}'" if search else ''),
                summary=[('Vouchers redeemed', len(rows))],
                sections=Section(
                    ['Voucher Code', 'MAC Address', 'Customer Username', 'Customer Name', 'Plan', 'Amount', 'Redeemed At'],
                    rows, numeric=(5,),
                ),
            )

        total = vouchers.count()
        offset = (page - 1) * page_size
        results = [serialize_voucher(voucher) for voucher in vouchers[offset:offset + page_size]]
        return Response({
            'results': results,
            'count': total,
            'page': page,
            'page_size': page_size,
            'total_pages': max((total + page_size - 1) // page_size, 1),
        })


class UsageChartView(APIView):
    """
    Network-wide today / this-week / this-year-by-month data usage, for the
    "General Data Usage" panel on the admin dashboard.
    """
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        from apps.billing.usage_stats import build_usage_chart
        return Response(build_usage_chart(UsageRecord.objects.all()))


class DashboardExtraView(APIView):
    """
    Secondary dashboard panels: monthly registration/sales trends, best
    selling packages, user composition, payment gateway status, per-router
    transaction breakdown, recent transactions, and voucher stock. Split
    from DashboardStatsView so the fast core stats aren't held up by these
    heavier aggregations (this view hits the M-Pesa API for a live gateway
    check, and does a per-customer router lookup).
    """
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        # The dashboard polls just the payments feed every 15s; skip the
        # heavy aggregations below (the per-router loop walks every
        # transaction) for that.
        if request.query_params.get('section') == 'payments':
            return Response({
                'last_transactions': _last_transactions() if can_see_income(request.user) else [],
            })

        today = timezone.now().date()
        year_start = today.replace(month=1, day=1)
        start_of_month = today.replace(day=1)
        show_income = can_see_income(request.user)

        # Monthly registered customers (Jan-Dec this year)
        reg_rows = Customer.objects.filter(created_at__date__gte=year_start).annotate(
            month=TruncMonth('created_at')
        ).values('month').annotate(count=Count('id'))
        reg_map = {r['month'].month: r['count'] for r in reg_rows}
        monthly_registrations = [
            {'month': dt.date(today.year, m, 1).strftime('%b'), 'count': reg_map.get(m, 0)}
            for m in range(1, 13)
        ]

        # Monthly sales, best-selling packages, per-router and recent
        # transaction amounts are all revenue figures -- skip computing them
        # entirely (not just hiding in the UI) for roles that shouldn't see
        # income.
        monthly_sales = []
        best_selling = []
        if show_income:
            sales_rows = Transaction.objects.filter(
                status='completed', created_at__date__gte=year_start
            ).annotate(month=TruncMonth('created_at')).values('month').annotate(total=Sum('amount'))
            sales_map = {r['month'].month: float(r['total'] or 0) for r in sales_rows}
            monthly_sales = [
                {'month': dt.date(today.year, m, 1).strftime('%b'), 'total': sales_map.get(m, 0)}
                for m in range(1, 13)
            ]

            plan_sales = Subscription.objects.filter(
                created_at__date__gte=start_of_month, plan__isnull=False
            ).values('plan__id', 'plan__name', 'plan__price').annotate(sales=Count('id')).order_by('-sales')[:10]
            best_selling = [
                {
                    'name': p['plan__name'],
                    'price': float(p['plan__price'] or 0),
                    'sales': p['sales'],
                    'revenue': float((p['plan__price'] or 0) * p['sales']),
                }
                for p in plan_sales
            ]

        # All users insights (active / expired / everything else)
        active_count = Customer.objects.filter(status='active').count()
        expired_count = Customer.objects.filter(status='expired').count()
        inactive_count = Customer.objects.exclude(status__in=['active', 'expired']).count()

        # Users by service type
        service_counts = Customer.objects.values('service_type').annotate(count=Count('id'))
        total_customers = Customer.objects.count() or 1
        users_by_service = [
            {
                'service_type': s['service_type'],
                'count': s['count'],
                'percentage': round(s['count'] / total_customers * 100, 1),
            }
            for s in service_counts
        ]

        # Payment gateway status -- a real connectivity check (can we get a
        # Daraja token?), but never made inside this request: a token fetch
        # can take up to 30s (after every restart, hourly on expiry, and on
        # every load while Safaricom is unreachable), and the dashboard sat
        # on "Loading..." meanwhile. A cached token means connected; else
        # the check runs in a background thread and this load reports
        # connected=None ("checking") -- the next load has the answer.
        from django.conf import settings as dj_settings
        payment_gateway = {
            'name': 'M-Pesa STK Push',
            'environment': dj_settings.MPESA_ENVIRONMENT,
            'shortcode': dj_settings.MPESA_SHORTCODE,
            'connected': _gateway_status(),
        }

        # Transactions per router, via each customer's PPPoE/Hotspot router
        transactions_per_router = []
        last_transactions = []
        if show_income:
            router_customer_map = {}
            for row in PPPoESecret.objects.values('customer_id', 'router__name'):
                router_customer_map[row['customer_id']] = row['router__name']
            for row in HotspotUser.objects.values('customer_id', 'router__name'):
                router_customer_map.setdefault(row['customer_id'], row['router__name'])

            router_totals = {}
            total_txn_count = 0
            for t in Transaction.objects.filter(status='completed').values('customer_id', 'amount'):
                router_name = router_customer_map.get(t['customer_id'], 'Unassigned')
                bucket = router_totals.setdefault(router_name, {'transactions': 0, 'amount': 0.0})
                bucket['transactions'] += 1
                bucket['amount'] += float(t['amount'])
                total_txn_count += 1
            transactions_per_router = [
                {
                    'router': name,
                    'transactions': data['transactions'],
                    'percentage': round(data['transactions'] / total_txn_count * 100, 2) if total_txn_count else 0,
                    'amount': round(data['amount'], 2),
                }
                for name, data in sorted(router_totals.items(), key=lambda kv: -kv[1]['transactions'])
            ]

            last_transactions = _last_transactions()

        # Voucher stock per plan
        voucher_rows = Voucher.objects.values('plan__name').annotate(
            unused=Count('id', filter=Q(status='active')),
            used=Count('id', filter=Q(status='used')),
        )
        voucher_stock = [
            {'plan_name': v['plan__name'] or 'Unassigned', 'unused': v['unused'], 'used': v['used']}
            for v in voucher_rows
        ]

        return Response({
            'monthly_registrations': monthly_registrations,
            'monthly_sales': monthly_sales,
            'best_selling_packages': best_selling,
            'user_insights': {'active': active_count, 'expired': expired_count, 'inactive': inactive_count},
            'users_by_service_type': users_by_service,
            'payment_gateway': payment_gateway,
            'transactions_per_router': transactions_per_router,
            'last_transactions': last_transactions,
            'voucher_stock': voucher_stock,
        })


class ExpiringTodayView(APIView):
    """Paginated list of subscriptions expiring today, for the admin dashboard."""
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        today = timezone.now().date()
        page = max(int(request.query_params.get('page', 1) or 1), 1)
        page_size = min(int(request.query_params.get('page_size', 10) or 10), 100)

        qs = Subscription.objects.filter(
            expiry_date__date=today
        ).select_related('customer').order_by('expiry_date')

        total = qs.count()
        start = (page - 1) * page_size
        rows = qs[start:start + page_size]

        return Response({
            'results': [
                {'username': s.customer.username, 'created_on': s.start_date, 'expires_on': s.expiry_date}
                for s in rows
            ],
            'count': total,
            'page': page,
            'page_size': page_size,
            'total_pages': max((total + page_size - 1) // page_size, 1),
        })


class RecentActivityView(APIView):
    """Recent successful logins, for the admin dashboard's activity feed."""
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        from apps.customers.models import LoginActivity
        limit = min(int(request.query_params.get('limit', 15) or 15), 50)
        activities = LoginActivity.objects.select_related('customer').order_by('-created_at')[:limit]
        return Response([
            {
                'username': a.customer.username,
                'message': f"{a.customer.username} Login Successful",
                'created_at': a.created_at,
            }
            for a in activities
        ])


class DataUsageView(APIView):
    """
    Per-user data usage for a Daily/Weekly/Monthly window, with search,
    router, and service-type filters, several sort orders, and CSV export.
    Backs the admin Data Usage page.
    """
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        period = request.query_params.get('period', 'daily')
        date_str = request.query_params.get('date')
        search = request.query_params.get('search', '').strip()
        router_id = request.query_params.get('router')
        service_type = request.query_params.get('type')
        sort = request.query_params.get('sort', 'highest')
        limit = min(int(request.query_params.get('limit', 50) or 50), 200)
        export = export_format(request)

        try:
            ref_date = dt.date.fromisoformat(date_str) if date_str else timezone.now().date()
        except ValueError:
            ref_date = timezone.now().date()

        start, end, prev_start, prev_end = report_window(period, ref_date)

        qs = UsageRecord.objects.filter(created_at__date__gte=start, created_at__date__lte=end)
        if search:
            qs = qs.filter(customer__username__icontains=search)
        if service_type:
            qs = qs.filter(customer__service_type=service_type)
        if router_id:
            customer_ids = set(PPPoESecret.objects.filter(router_id=router_id).values_list('customer_id', flat=True))
            customer_ids |= set(HotspotUser.objects.filter(router_id=router_id).values_list('customer_id', flat=True))
            qs = qs.filter(customer_id__in=customer_ids)

        per_user = qs.values(
            'customer__username', 'customer__first_name', 'customer__last_name'
        ).annotate(upload=Sum('upload_bytes'), download=Sum('download_bytes'))

        results = []
        for u in per_user:
            upload_gb = round((u['upload'] or 0) / (1024 ** 3), 2)
            download_gb = round((u['download'] or 0) / (1024 ** 3), 2)
            name = f"{u['customer__first_name']} {u['customer__last_name']}".strip() or u['customer__username']
            results.append({
                'username': u['customer__username'],
                'name': name,
                'upload_gb': upload_gb,
                'download_gb': download_gb,
                'total_gb': round(upload_gb + download_gb, 2),
            })

        sort_keys = {
            'highest': lambda r: -r['total_gb'],
            'lowest': lambda r: r['total_gb'],
            'downloaders': lambda r: -r['download_gb'],
            'uploaders': lambda r: -r['upload_gb'],
            'username': lambda r: r['username'].lower(),
        }
        results.sort(key=sort_keys.get(sort, sort_keys['highest']))
        results = results[:limit]

        if export:
            return export_response(
                export,
                filename=f'data_usage_{period}_{start}',
                title='Data usage by subscriber',
                subtitle=f"{period.title()} · {start:%d %b %Y} to {end:%d %b %Y}",
                summary=[
                    ('Subscribers', len(results)),
                    ('Total', f"{sum(r['total_gb'] for r in results):,.2f} GB"),
                ],
                sections=Section(
                    ['Username', 'Name', 'Upload (GB)', 'Download (GB)', 'Total (GB)'],
                    [[r['username'], r['name'], r['upload_gb'], r['download_gb'], r['total_gb']] for r in results],
                    numeric=(2, 3, 4),
                ),
            )

        totals_agg = qs.aggregate(up=Sum('upload_bytes'), down=Sum('download_bytes'))
        total_up = round((totals_agg['up'] or 0) / (1024 ** 3), 2)
        total_down = round((totals_agg['down'] or 0) / (1024 ** 3), 2)
        active_users = qs.values('customer_id').distinct().count()

        prev_agg = UsageRecord.objects.filter(
            created_at__date__gte=prev_start, created_at__date__lte=prev_end
        ).aggregate(up=Sum('upload_bytes'), down=Sum('download_bytes'))
        prev_total_bytes = (prev_agg['up'] or 0) + (prev_agg['down'] or 0)
        current_total_bytes = (totals_agg['up'] or 0) + (totals_agg['down'] or 0)
        vs_previous_pct = (
            round((current_total_bytes - prev_total_bytes) / prev_total_bytes * 100, 1)
            if prev_total_bytes else None
        )

        return Response({
            'period': period,
            'start': start,
            'end': end,
            'totals': {
                'upload_gb': total_up,
                'download_gb': total_down,
                'total_gb': round(total_up + total_down, 2),
                'active_users': active_users,
                'avg_per_user_gb': round((total_up + total_down) / active_users, 2) if active_users else 0,
                'vs_previous_pct': vs_previous_pct,
                'previous_total_gb': round(prev_total_bytes / (1024 ** 3), 2),
            },
            'top_users': results[:10],
            'users': results,
        })


class RecentPaymentsView(APIView):
    """
    Unified feed of M-Pesa payments -- STK push (Transaction) and direct
    C2B till payments (C2BPayment) -- for the admin Payments page. Admin
    only, not the usual admin/sales income split: this exposes raw payer
    data (including unmatched payers' phone hashes), not just totals.
    """
    permission_classes = [RoleAllowed('admin')]

    def get(self, request):
        page = max(int(request.query_params.get('page', 1) or 1), 1)
        page_size = min(int(request.query_params.get('page_size', 20) or 20), 100)

        # Transaction and C2BPayment are separate tables, so they can't be
        # ordered together in one query -- pull enough of each (already
        # ordered, most recent first) to cover every row up to this page,
        # merge, then paginate in Python. `count` below is a real DB count
        # so page numbers stay accurate; only the row *content* on very deep
        # pages beyond fetch_limit could be incomplete. Fine at this
        # project's payment volume -- would need a real DB-side UNION if
        # that ever changes.
        export = export_format(request)
        fetch_limit = 5000 if export else min(page * page_size, 1000)
        # Optional period (Nairobi days, inclusive), for the page's date
        # picker and its exports.
        start_day = _parse_day(request.query_params.get('start_date'))
        end_day = _parse_day(request.query_params.get('end_date'))

        # A matched C2B payment also produces a Transaction carrying the same
        # M-Pesa code (payment_processor / assign_c2b_payment), so listing
        # both tables showed every Paybill/Till payment twice. Keep the C2B
        # row (it carries matched/assign state) and drop its Transaction twin.
        c2b_codes = C2BPayment.objects.values('transaction_id')
        stk_transactions = Transaction.objects.filter(payment_method='mpesa').exclude(
            transaction_id__in=c2b_codes
        ).exclude(mpesa_receipt_number__in=c2b_codes)
        c2b_all = C2BPayment.objects.all()
        if start_day:
            stk_transactions = stk_transactions.filter(created_at__date__gte=start_day)
            c2b_all = c2b_all.filter(created_at__date__gte=start_day)
        if end_day:
            stk_transactions = stk_transactions.filter(created_at__date__lte=end_day)
            c2b_all = c2b_all.filter(created_at__date__lte=end_day)
        transactions = stk_transactions.select_related(
            'customer', 'subscription__plan'
        ).order_by('-created_at')[:fetch_limit]

        c2b_payments = c2b_all.select_related(
            'matched_customer', 'subscription__plan', 'linked_transaction__subscription__plan'
        ).order_by('-created_at')[:fetch_limit]

        # The Transaction carrying the same M-Pesa code is the source of truth
        # for what a Buy Goods/Paybill payment paid for -- it's what the
        # subscriber's own history shows. The C2BPayment row's status/links
        # can be stale: e.g. a post-commit SMS hiccup used to stamp a fully
        # activated payment 'error' after the fact.
        c2b_payments = list(c2b_payments)
        twins = {
            t.transaction_id: t
            for t in Transaction.objects.filter(
                transaction_id__in=[c.transaction_id for c in c2b_payments],
            ).select_related('subscription__plan')
        }
        # Same rules as the assign endpoint (apps.payments.services.c2b_state),
        # so Assign is only offered where it will be accepted.
        from apps.payments.services import c2b_state
        resolved = {c.id: c2b_state.resolve(c, twins.get(c.transaction_id)) for c in c2b_payments}

        def c2b_used_for(c):
            state, _, sub = resolved[c.id]
            return c2b_state.used_for(c, state, sub)

        def c2b_state_of(c):
            return resolved[c.id][0]

        rows = []
        for t in transactions:
            rows.append({
                'c2b_payment_id': None,
                'transaction_id': t.transaction_id,
                'customer': t.customer.username,
                'matched': True,
                'payer_name': t.customer.get_full_name(),
                'used_for': t.subscription.plan.name if t.subscription_id and t.subscription.plan_id else 'Account balance',
                'amount': float(t.amount),
                'method': 'stk',
                'status': 'utilized' if t.status == 'completed' else 'open',
                'paid_at': t.mpesa_transaction_date or t.created_at,
            })
        for c in c2b_payments:
            rows.append({
                'c2b_payment_id': c.id,
                'transaction_id': c.transaction_id,
                # Unmatched/non-customer payers only ever get the hashed
                # MSISDN Safaricom sent -- see apps.payments.services.phone_hash
                # for why we never attempt to reverse it back to a real number.
                'customer': c.matched_customer.username if c.matched_customer else c.msisdn,
                'matched': c.matched_customer_id is not None,
                # Name Safaricom sent with a Buy Goods/Paybill payment, so an
                # unmatched payer is recognisable without their phone number.
                'payer_name': payer_display_name(c),
                'used_for': c2b_used_for(c),
                'needs_assignment': c.status == 'review',
                'amount': float(c.amount),
                'method': 'c2b',
                'status': c2b_state_of(c),
                'paid_at': c.transaction_time or c.created_at,
            })

        rows.sort(key=lambda r: r['paid_at'], reverse=True)
        if export:
            period = (
                f"{start_day or '…'} to {end_day or timezone.localdate()}" if (start_day or end_day) else 'All time'
            )
            return export_response(
                export,
                filename=f"payments_{start_day or 'all'}_{end_day or timezone.localdate()}",
                title='M-Pesa payments',
                subtitle=f'STK push and Buy Goods / Paybill payments · {period}',
                summary=[
                    ('Payments', len(rows)),
                    ('Total', f"KES {sum(r['amount'] for r in rows):,.2f}"),
                    ('Unassigned', sum(1 for r in rows if not r['matched'])),
                ],
                sections=Section(
                    ['Paid at', 'M-Pesa code', 'Payer', 'Account', 'Method', 'Used for', 'Amount (KES)', 'Status'],
                    [[r['paid_at'], r['transaction_id'], r.get('payer_name') or '', r['customer'],
                      'STK push' if r['method'] == 'stk' else 'Buy Goods / Paybill', r['used_for'] or 'Not assigned',
                      r['amount'],
                      {'utilized': 'Used', 'assigned': 'Assigned (balance)', 'review': 'Needs assignment'}.get(
                          r['status'], 'Unmatched' if not r['matched'] else 'Open')]
                     for r in rows],
                    numeric=(6,),
                ),
            )
        start = (page - 1) * page_size
        page_rows = rows[start:start + page_size]

        total = stk_transactions.count() + c2b_all.count()
        amount_total = float(
            (stk_transactions.aggregate(t=Sum('amount'))['t'] or 0) + (c2b_all.aggregate(t=Sum('amount'))['t'] or 0)
        )

        return Response({
            'results': page_rows,
            'amount_total': amount_total,
            'unassigned': c2b_all.filter(Q(matched_customer__isnull=True) | Q(status='review')).count(),
            'count': total,
            'page': page,
            'page_size': page_size,
            'total_pages': max((total + page_size - 1) // page_size, 1),
        })


class RouterBandwidthTrendView(APIView):
    """
    Per-router bandwidth usage trend, for the admin Network Ops page.

    CAVEAT (also returned in the response so the frontend renders it
    visibly, not just here as a code comment): UsageRecord has no direct
    Router FK -- only via the customer's CURRENT PPPoESecret/HotspotUser.router
    (both apps.network.models). A customer who has since switched routers
    will have their historical usage attributed to their new router, not
    the one actually carrying that traffic at the time. Fine for the common
    case (customers rarely change routers), but not exact.
    """
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        router_id = request.query_params.get('router')
        if not router_id:
            return Response({'error': 'router is required'}, status=status.HTTP_400_BAD_REQUEST)

        router = Router.objects.filter(id=router_id).first()
        if not router:
            return Response({'error': 'Router not found'}, status=status.HTTP_404_NOT_FOUND)

        period = request.query_params.get('period', 'daily')
        date_str = request.query_params.get('date')
        try:
            ref_date = dt.date.fromisoformat(date_str) if date_str else timezone.now().date()
        except ValueError:
            ref_date = timezone.now().date()

        start, end, _, _ = report_window(period, ref_date)

        customer_ids = set(PPPoESecret.objects.filter(router=router).values_list('customer_id', flat=True))
        customer_ids |= set(HotspotUser.objects.filter(router=router).values_list('customer_id', flat=True))

        daily = UsageRecord.objects.filter(
            customer_id__in=customer_ids, created_at__date__gte=start, created_at__date__lte=end
        ).annotate(date=TruncDate('created_at')).values('date').annotate(
            up=Sum('upload_bytes'), down=Sum('download_bytes')
        ).order_by('date')

        series = []
        peak_mbps = 0
        for row in daily:
            day_bytes = (row['up'] or 0) + (row['down'] or 0)
            # bits/day -> Mbps (decimal, matching how BillingPlan.download_speed is stated)
            avg_mbps = round(day_bytes * 8 / 1_000_000 / 86400, 2)
            peak_mbps = max(peak_mbps, avg_mbps)

            entry = {'date': row['date'].isoformat(), 'avg_mbps': avg_mbps}
            if router.uplink_mbps:
                if avg_mbps >= router.uplink_mbps:
                    entry['headroom_pct'] = 0
                    entry['over_capacity'] = True
                else:
                    entry['headroom_pct'] = round((1 - avg_mbps / router.uplink_mbps) * 100, 1)
            series.append(entry)

        return Response({
            'router': {'id': router.id, 'name': router.name, 'uplink_mbps': router.uplink_mbps},
            'period': period,
            'start': start,
            'end': end,
            'series': series,
            'peak_mbps': peak_mbps,
            'caveat': (
                "Attribution is based on each customer's CURRENT router assignment, applied "
                "retroactively -- historical usage for a customer who has since switched "
                "routers will show under their new router, not the one they actually used "
                "at the time."
            ),
        })


class ChurnForecastView(APIView):
    """
    Subscriptions expiring soon + a renewal-rate metric, for the admin
    Network Ops page. Admin/sales only, like IncomeReportView -- this is a
    revenue-retention metric, not operational capacity data.
    """
    permission_classes = [RoleAllowed('admin', 'sales')]

    def get(self, request):
        days = min(max(int(request.query_params.get('days', 30) or 30), 1), 90)
        today = timezone.now().date()
        end_date = today + timedelta(days=days)

        expiring_qs = Subscription.objects.filter(
            status='active', expiry_date__date__gte=today, expiry_date__date__lte=end_date
        ).select_related('customer', 'plan').order_by('expiry_date')

        expiring = [
            {
                'username': s.customer.username,
                'plan': s.plan.name,
                'expires_on': s.expiry_date,
                'days_left': (s.expiry_date.date() - today).days,
            }
            for s in expiring_qs
        ]

        # Of subscriptions that lapsed more than `days` ago (long enough to
        # have had a real chance to renew by now), what fraction of those
        # customers have a newer Subscription since. O(N) .exists() calls --
        # fine at this WISP's data volume (hundreds-low thousands of
        # subscriptions); rewrite with Exists/OuterRef as a single query if
        # this ever needs to run over 10k+ lapsed subscriptions.
        cutoff = timezone.now() - timedelta(days=days)
        lapsed = list(Subscription.objects.filter(expiry_date__lt=cutoff).select_related('customer'))
        renewed_count = sum(
            1 for sub in lapsed
            if Subscription.objects.filter(customer=sub.customer, created_at__gt=sub.expiry_date).exists()
        )
        lapsed_count = len(lapsed)

        return Response({
            'days': days,
            'expiring': expiring,
            'expiring_count': len(expiring),
            'renewal_rate': {
                'lapsed_count': lapsed_count,
                'renewed_count': renewed_count,
                'renewal_rate_pct': round(renewed_count / lapsed_count * 100, 1) if lapsed_count else None,
            },
        })


def _parse_day(value):
    """'YYYY-MM-DD' -> date, or None."""
    try:
        return dt.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


class DailyUsageView(APIView):
    """
    Whole-network data usage per day (GB) between start_date and end_date
    (default: last 30 days), for the Reports "Data usage overview" chart.
    Days are Nairobi days (TruncDate uses the active TIME_ZONE).
    """
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        today = timezone.localdate()
        end = _parse_day(request.query_params.get('end_date')) or today
        start = _parse_day(request.query_params.get('start_date')) or end - timedelta(days=29)
        if (end - start).days > 366:
            return Response({'error': 'Pick a range of at most a year.'}, status=status.HTTP_400_BAD_REQUEST)
        rows = UsageRecord.objects.filter(
            start_time__date__gte=start, start_time__date__lte=end,
        ).annotate(date=TruncDate('start_time')).values('date').annotate(
            up=Sum('upload_bytes'), down=Sum('download_bytes'), users=Count('customer', distinct=True),
        )
        gb = 1024 ** 3
        by_day = {r['date']: r for r in rows}
        out = []
        day = start
        while day <= end:
            r = by_day.get(day)
            up, down = (r['up'] or 0, r['down'] or 0) if r else (0, 0)
            out.append({
                'date': day.isoformat(),
                'upload_gb': round(up / gb, 2),
                'download_gb': round(down / gb, 2),
                'total_gb': round((up + down) / gb, 2),
                'users': r['users'] if r else 0,
            })
            day += timedelta(days=1)
        fmt = export_format(request)
        if fmt:
            return export_response(
                fmt,
                filename=f'data_usage_daily_{start}_{end}',
                title='Data usage overview',
                subtitle=f"Whole network per day, {start:%d %b %Y} to {end:%d %b %Y}",
                summary=[
                    ('Total', f"{sum(d['total_gb'] for d in out):,.2f} GB"),
                    ('Upload', f"{sum(d['upload_gb'] for d in out):,.2f} GB"),
                    ('Download', f"{sum(d['download_gb'] for d in out):,.2f} GB"),
                ],
                sections=Section(
                    ['Date', 'Upload (GB)', 'Download (GB)', 'Total (GB)', 'Active subscribers'],
                    [[d['date'], d['upload_gb'], d['download_gb'], d['total_gb'], d['users']] for d in out],
                    numeric=(1, 2, 3, 4),
                ),
            )
        return Response(out)


class DayBreakdownView(APIView):
    """
    Drill-down for one bar on the Reports charts.
    ?kind=revenue&date=YYYY-MM-DD -> totals by plan and payment method, plus
      that day's completed payments (admin/sales, like the income report).
    ?kind=usage&date=YYYY-MM-DD -> usage by service type and the top
      subscribers that day.
    """
    permission_classes = [permissions.IsAdminUser]

    def get(self, request):
        kind = request.query_params.get('kind')
        day = _parse_day(request.query_params.get('date'))
        if not day or kind not in ('revenue', 'usage'):
            return Response({'error': 'kind (revenue|usage) and date (YYYY-MM-DD) are required.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if kind == 'revenue':
            if not can_see_income(request.user):
                return Response({'error': 'Not allowed.'}, status=status.HTTP_403_FORBIDDEN)
            data = self._revenue(day)
        else:
            data = self._usage(day)
        fmt = export_format(request)
        if fmt:
            return self._export(fmt, data, day)
        return Response(data)

    @staticmethod
    def _export(fmt, data, day):
        if data['kind'] == 'revenue':
            return export_response(
                fmt,
                filename=f'revenue_{day}',
                title=f"Revenue on {day:%d %b %Y}",
                summary=[('Total', f"KES {data['total']:,.2f}"), ('Payments', data['count'])],
                sections=[
                    Section(['Plan', 'Payments', 'Amount (KES)'],
                            [[r['name'], r['count'], r['amount']] for r in data['by_plan']],
                            heading='By plan', numeric=(1, 2)),
                    Section(['Method', 'Payments', 'Amount (KES)'],
                            [[r['name'], r['count'], r['amount']] for r in data['by_method']],
                            heading='By payment method', numeric=(1, 2)),
                    Section(['Time', 'Subscriber', 'Plan', 'Method', 'Reference', 'Amount (KES)'],
                            [[t['time'], t['customer'], t['plan'], t['method'], t['reference'], t['amount']] for t in data['items']],
                            heading='Payments', numeric=(5,)),
                ],
            )
        return export_response(
            fmt,
            filename=f'data_usage_{day}',
            title=f"Data usage on {day:%d %b %Y}",
            summary=[('Total', f"{data['total_gb']:,.2f} GB"), ('Subscribers', data['users'])],
            sections=[
                Section(['Service', 'Total (GB)', 'Subscribers'],
                        [[r['name'], r['total_gb'], r['users']] for r in data['by_type']],
                        heading='By service type', numeric=(1, 2)),
                Section(['Subscriber', 'Username', 'Upload (GB)', 'Download (GB)', 'Total (GB)'],
                        [[u['customer'], u['username'], u['upload_gb'], u['download_gb'], u['total_gb']] for u in data['items']],
                        heading='Top subscribers', numeric=(2, 3, 4)),
            ],
        )

    @staticmethod
    def _revenue(day):
        qs = Transaction.objects.filter(status='completed', created_at__date=day)
        total = qs.aggregate(total=Sum('amount'), n=Count('id'))
        by_plan = [
            {'name': r['subscription__plan__name'] or 'Balance / no plan', 'count': r['n'], 'amount': float(r['amount'] or 0)}
            for r in qs.values('subscription__plan__name').annotate(n=Count('id'), amount=Sum('amount')).order_by('-amount')
        ]
        method_labels = dict(Transaction.PAYMENT_METHOD_CHOICES)
        by_method = [
            {'name': method_labels.get(r['payment_method'], r['payment_method']), 'count': r['n'], 'amount': float(r['amount'] or 0)}
            for r in qs.values('payment_method').annotate(n=Count('id'), amount=Sum('amount')).order_by('-amount')
        ]
        items = [
            {
                'time': t.created_at,
                'customer': t.customer.get_full_name() or t.customer.username,
                'username': t.customer.username,
                'plan': t.subscription.plan.name if t.subscription_id and t.subscription.plan_id else '',
                'method': method_labels.get(t.payment_method, t.payment_method),
                'reference': t.mpesa_receipt_number or t.transaction_id,
                'amount': float(t.amount),
            }
            for t in qs.select_related('customer', 'subscription__plan').order_by('-created_at')[:200]
        ]
        return {
            'kind': 'revenue', 'date': day.isoformat(),
            'total': float(total['total'] or 0), 'count': total['n'],
            'by_plan': by_plan, 'by_method': by_method, 'items': items,
        }

    @staticmethod
    def _usage(day):
        gb = 1024 ** 3
        qs = UsageRecord.objects.filter(start_time__date=day)
        agg = qs.aggregate(up=Sum('upload_bytes'), down=Sum('download_bytes'), users=Count('customer', distinct=True))
        by_type = [
            {'name': (r['customer__service_type'] or 'unknown').upper(),
             'total_gb': round(((r['up'] or 0) + (r['down'] or 0)) / gb, 2), 'users': r['users']}
            for r in qs.values('customer__service_type').annotate(
                up=Sum('upload_bytes'), down=Sum('download_bytes'), users=Count('customer', distinct=True))
        ]
        by_type.sort(key=lambda r: -r['total_gb'])
        users = qs.values('customer__username', 'customer__first_name', 'customer__last_name').annotate(
            up=Sum('upload_bytes'), down=Sum('download_bytes'),
        ).annotate(total=F('up') + F('down')).order_by('-total')[:50]
        items = [
            {
                'customer': f"{u['customer__first_name']} {u['customer__last_name']}".strip() or u['customer__username'],
                'username': u['customer__username'],
                'upload_gb': round((u['up'] or 0) / gb, 2),
                'download_gb': round((u['down'] or 0) / gb, 2),
                'total_gb': round((u['total'] or 0) / gb, 2),
            }
            for u in users
        ]
        up, down = agg['up'] or 0, agg['down'] or 0
        return {
            'kind': 'usage', 'date': day.isoformat(),
            'total_gb': round((up + down) / gb, 2), 'users': agg['users'],
            'upload_gb': round(up / gb, 2), 'download_gb': round(down / gb, 2),
            'by_type': by_type, 'items': items,
        }


class FupClientsView(APIView):
    """
    PPPoE subscribers whose speed is currently cut by a FUP, for the
    dashboard: this billing period's data against the plan's FUP limit.

    "Period" is the subscription itself (start_date to expiry), because
    that is what enforce_subscription_fup counts when it throttles someone
    -- a calendar-month total would disagree with the reason they were
    throttled for anyone whose plan didn't start on the 1st. Daily-FUP
    throttles (today only) are listed too, flagged, with today's usage
    against the daily limit, since to the customer it is the same "my
    speed dropped" call.

    Open to technicians and sales as well as admins: it's the list support
    staff need when a customer rings about slow speeds, and it carries no
    money figures.
    """
    permission_classes = [RoleAllowed('admin', 'sales', 'technician')]

    def get(self, request):
        from apps.network.tasks import _usage_by_subscription

        now = timezone.now()
        today = timezone.localdate()
        subs = list(Subscription.objects.filter(
            status='active', expiry_date__gt=now, plan__service_type='pppoe',
        ).filter(Q(fup_applied=True) | Q(daily_fup_date=today)).select_related('customer', 'plan'))
        ids = [s.pk for s in subs]
        period = _usage_by_subscription(ids)
        daily = _usage_by_subscription([s.pk for s in subs if s.daily_fup_date == today], day=today)
        routers = dict(PPPoESecret.objects.filter(customer_id__in=[s.customer_id for s in subs])
                       .values_list('customer_id', 'router__name'))

        gb = 1024 ** 3
        rows = []
        for s in subs:
            plan = s.plan
            used = period.get(s.pk, 0)
            limit = plan.fup_limit_gb
            daily_on = s.daily_fup_date == today
            if s.fup_applied:
                speed = (plan.fup_download_speed, plan.fup_upload_speed)
            else:
                speed = (plan.daily_fup_download_speed, plan.daily_fup_upload_speed)
            rows.append({
                'subscription_id': s.pk,
                'customer_id': s.customer_id,
                'username': s.customer.username,
                'name': s.customer.get_full_name() or s.customer.username,
                'phone': mask_msisdn(s.customer.phone_number),
                'plan': plan.name,
                'router': routers.get(s.customer_id) or '',
                'period_start': s.usage_since or s.start_date,
                'expires': s.expiry_date,
                'resets_at': s.usage_period_end(),
                'used_gb': round(used / gb, 2),
                'fup_limit_gb': limit,
                'percent': round(used * 100 / (limit * gb), 1) if limit else None,
                'monthly_fup': s.fup_applied,
                'daily_fup': daily_on,
                'today_gb': round(daily.get(s.pk, 0) / gb, 2) if daily_on else None,
                'daily_limit_gb': float(plan.daily_fup_limit_gb) if daily_on and plan.daily_fup_limit_gb else None,
                'throttled_to': f'{speed[0]}M/{speed[1]}M' if speed[0] and speed[1] else '',
                'normal_speed': f'{plan.download_speed}M/{plan.upload_speed}M',
            })
        rows.sort(key=lambda r: (-(r['percent'] or 0), r['username']))
        return Response({'count': len(rows), 'results': rows})


def spot_key_str(key):
    """('loc', 7) -> 'loc-7'; ('raw', 2, 'hotspot1') -> 'raw-2-hotspot1'."""
    if key[0] == 'loc':
        return f'loc-{key[1]}'
    return f'raw-{key[1] if key[1] is not None else "none"}-{key[2]}'


def parse_spot_key(value):
    parts = (value or '').split('-', 2)
    if len(parts) >= 2 and parts[0] == 'loc' and parts[1].isdigit():
        return ('loc', int(parts[1]))
    if len(parts) == 3 and parts[0] == 'raw':
        return ('raw', int(parts[1]) if parts[1].isdigit() else None, parts[2])
    return None


class HotspotLocationReportView(APIView):
    """
    Per hotspot spot (network.HotspotLocation) for a date range: who used
    it, how much data, what it sold, and how many are on it now.

    A spot is recognised from the access point a device was on (when its
    access points are polled -- the only way to tell apart spots that share
    a router port and hotspot server), else from the router's hotspot
    server. Hotspot usage that has neither shows under its router as
    "server not recorded".

    A SALE is placed at the spot the buyer's device was on when they paid
    (portal payments and vouchers record the device; the access point
    sightings say where it was). When that isn't known -- no polled access
    point, or a cash/paybill sale for a device never seen -- it falls back
    to where what was bought was first used; one never used shows under
    "Not used yet". `sales_at_purchase` says how many were placed the
    first, exact way.

    Admin and sales: it carries money figures.
    """
    permission_classes = [RoleAllowed('admin', 'sales')]
    HOTSPOT = ('hotspot', 'both')
    SLACK = timedelta(minutes=10)

    def get(self, request):
        import bisect
        from apps.network.models import AccessPoint, HotspotLocation
        from apps.network.services.access_points import SightingIndex, current_access_points

        today = timezone.localdate()
        try:
            start = dt.date.fromisoformat(request.query_params.get('start_date') or '')
        except ValueError:
            start = today - timedelta(days=29)
        try:
            end = dt.date.fromisoformat(request.query_params.get('end_date') or '')
        except ValueError:
            end = today
        if end < start:
            start, end = end, start

        routers = {r.ip_address: r for r in Router.objects.all()}
        by_id = {r.pk: r for r in routers.values()}
        locations = {l.pk: l for l in HotspotLocation.objects.select_related('router')}
        loc_by_server = {(l.router_id, l.hotspot_server): l.pk for l in locations.values() if l.hotspot_server}
        ap_names = {}
        loc_by_ap = {}
        for ap in AccessPoint.objects.all():
            loc_by_ap[ap.pk] = ap.location_id
            ap_names.setdefault(ap.location_id, []).append(ap.name)

        rows = {}

        def key_for(router_id, server, ap_id=None):
            if ap_id in loc_by_ap:
                return ('loc', loc_by_ap[ap_id])
            if server and (router_id, server) in loc_by_server:
                return ('loc', loc_by_server[(router_id, server)])
            return ('raw', router_id, server or '')

        def row(key):
            if key not in rows:
                if key[0] == 'loc':
                    loc = locations[key[1]]
                    info = {'location': loc.pk, 'router': loc.router_id, 'router_name': loc.router.name,
                            'hotspot_server': loc.hotspot_server, 'name': loc.name, 'named': True,
                            'access_points': sorted(ap_names.get(loc.pk, []))}
                else:
                    router = by_id.get(key[1])
                    rname = router.name if router else 'Unknown router'
                    info = {'location': None, 'router': key[1], 'router_name': rname, 'hotspot_server': key[2],
                            'name': f"{rname} · {key[2] or 'server not recorded'}", 'named': False,
                            'access_points': []}
                rows[key] = {**info, 'key': spot_key_str(key), 'online_now': 0, 'on_wifi': 0, 'users': set(),
                             'data_bytes': 0,
                             'last_used': None,
                             'sales_count': 0, 'sales_amount': 0.0, 'sales_at_purchase': 0,
                             'voucher_count': 0, 'voucher_value': 0.0}
            return rows[key]

        def record_key(r):
            router = routers.get(r['nas_ip_address'])
            return key_for(router.pk if router else None, r['hotspot_server'], r['access_point_id'])

        hotspot_usage = UsageRecord.objects.filter(
            Q(hotspot_server__gt='') | Q(access_point__isnull=False)
            | Q(subscription__plan__service_type__in=self.HOTSPOT))

        # Usage in the range.
        for r in hotspot_usage.filter(created_at__date__gte=start, created_at__date__lte=end).values(
                'nas_ip_address', 'hotspot_server', 'access_point_id', 'customer_id', 'upload_bytes',
                'download_bytes', 'created_at'):
            entry = row(record_key(r))
            entry['users'].add(r['customer_id'])
            entry['data_bytes'] += (r['upload_bytes'] or 0) + (r['download_bytes'] or 0)
            if entry['last_used'] is None or r['created_at'] > entry['last_used']:
                entry['last_used'] = r['created_at']

        # On it right now.
        live = list(ActiveSession.objects.filter(session_type='hotspot').values(
            'router_id', 'hotspot_server', 'mac_address'))
        ap_now = current_access_points([s['mac_address'] for s in live if s['mac_address']])
        from apps.network.services.access_points import normalize_mac
        for s in live:
            row(key_for(s['router_id'], s['hotspot_server'], ap_now.get(normalize_mac(s['mac_address']))))[
                'online_now'] += 1

        # Devices on each spot's access points right now, signed in or not;
        # and every named spot listed, even before its first sale.
        for ap_id in current_access_points().values():
            if ap_id in loc_by_ap:
                row(('loc', loc_by_ap[ap_id]))['on_wifi'] += 1
        for loc_id in locations:
            row(('loc', loc_id))

        # Sales and voucher redemptions.
        sales = list(Transaction.objects.filter(
            status='completed', created_at__date__gte=start, created_at__date__lte=end,
        ).filter(Q(subscription__plan__service_type__in=self.HOTSPOT)
                 | Q(subscription__isnull=True, customer__service_type__in=self.HOTSPOT))
            .values('customer_id', 'customer__hotspot_mac_address', 'subscription_id', 'amount', 'created_at'))
        vouchers = list(Voucher.objects.filter(
            used_by__isnull=False, used_at__date__gte=start, used_at__date__lte=end,
        ).values('used_by_id', 'used_mac', 'used_by__hotspot_mac_address', 'used_at', 'amount', 'plan__price'))

        # 1. Where the buyer's device was at that moment.
        sightings = SightingIndex(
            [(t['customer__hotspot_mac_address'], t['created_at']) for t in sales]
            + [(v['used_mac'] or v['used_by__hotspot_mac_address'], v['used_at']) for v in vouchers])

        def at_purchase(mac, when):
            ap_id = sightings.access_point_at(mac, when) if mac else None
            return ('loc', loc_by_ap[ap_id]) if ap_id in loc_by_ap else None

        # 2. Fallback: where it was first used.
        uses_by_sub, uses_by_customer = {}, {}
        times = [t['created_at'] for t in sales] + [v['used_at'] for v in vouchers]
        if times:
            for r in hotspot_usage.filter(
                Q(subscription_id__in={t['subscription_id'] for t in sales if t['subscription_id']})
                | Q(customer_id__in={t['customer_id'] for t in sales} | {v['used_by_id'] for v in vouchers}),
                created_at__gte=min(times) - self.SLACK,
            ).order_by('created_at').values('subscription_id', 'customer_id', 'created_at', 'nas_ip_address',
                                            'hotspot_server', 'access_point_id'):
                use = (r['created_at'], record_key(r))
                uses_by_sub.setdefault(r['subscription_id'], []).append(use)
                uses_by_customer.setdefault(r['customer_id'], []).append(use)

        def first_use(uses, when):
            if not uses:
                return None
            i = bisect.bisect_left([u[0] for u in uses], when - self.SLACK)
            return uses[i][1] if i < len(uses) else None

        not_used = {'sales_count': 0, 'sales_amount': 0.0, 'voucher_count': 0, 'voucher_value': 0.0}
        # Income per spot per day (or week, for long ranges) for the chart.
        weekly = (end - start).days > 45
        by_bucket = {}

        def add_income(key, when, amount):
            day = timezone.localtime(when).date()
            bucket = day - timedelta(days=day.weekday()) if weekly else day
            slot = by_bucket.setdefault(bucket, {})
            name = spot_key_str(key) if key else 'not-used'
            slot[name] = slot.get(name, 0.0) + amount

        for t in sales:
            key = at_purchase(t['customer__hotspot_mac_address'], t['created_at'])
            exact = key is not None
            if key is None:
                uses = uses_by_sub.get(t['subscription_id']) if t['subscription_id'] else None
                key = first_use(uses or uses_by_customer.get(t['customer_id']), t['created_at'])
            target = row(key) if key else not_used
            target['sales_count'] += 1
            target['sales_amount'] += float(t['amount'])
            add_income(key, t['created_at'], float(t['amount']))
            if exact:
                target['sales_at_purchase'] += 1
        for v in vouchers:
            key = (at_purchase(v['used_mac'] or v['used_by__hotspot_mac_address'], v['used_at'])
                   or first_use(uses_by_customer.get(v['used_by_id']), v['used_at']))
            target = row(key) if key else not_used
            target['voucher_count'] += 1
            target['voucher_value'] += float(v['amount'] or v['plan__price'] or 0)
            add_income(key, v['used_at'], float(v['amount'] or v['plan__price'] or 0))

        gb = 1024 ** 3
        out = []
        for entry in rows.values():
            out.append({
                **{k: v for k, v in entry.items() if k not in ('users', 'data_bytes')},
                'users': len(entry['users']),
                'data_gb': round(entry['data_bytes'] / gb, 2),
                'sales_amount': round(entry['sales_amount'], 2),
                'voucher_value': round(entry['voucher_value'], 2),
                'total_value': round(entry['sales_amount'] + entry['voucher_value'], 2),
            })
        out.sort(key=lambda r: (-r['total_value'], -r['data_gb'], r['name']))
        totals = {k: round(sum(r[k] for r in out) + not_used.get(k, 0), 2)
                  for k in ('sales_count', 'sales_amount', 'voucher_count', 'voucher_value', 'data_gb',
                            'online_now', 'sales_at_purchase')}
        totals['total_value'] = round(totals['sales_amount'] + totals['voucher_value'], 2)
        # Every bucket in the range, zero-filled, so the chart's x-axis is
        # continuous.
        trend, bucket = [], (start - timedelta(days=start.weekday()) if weekly else start)
        while bucket <= end:
            trend.append({'date': bucket, 'values': {k: round(v, 2) for k, v in by_bucket.get(bucket, {}).items()}})
            bucket += timedelta(days=7 if weekly else 1)
        return Response({
            'start_date': start, 'end_date': end, 'results': out, 'totals': totals,
            'trend': {'bucket': 'week' if weekly else 'day', 'points': trend},
            'not_used_yet': {**not_used, 'sales_amount': round(not_used['sales_amount'], 2),
                             'voucher_value': round(not_used['voucher_value'], 2)},
        })


class HotspotSpotDevicesView(APIView):
    """
    The devices at one spot right now -- on its access points (whether or
    not they've signed in) and in its hotspot sessions -- each matched to
    the customer who bought with it: their plan, the data they've used and
    what they've paid. `spot` is a row key from HotspotLocationReportView.

    A device is matched by MAC: its live hotspot session first, then the
    device a portal purchase recorded (Customer.hotspot_mac_address), then
    the last voucher redeemed on it. Admin and sales (money figures).
    """
    permission_classes = [RoleAllowed('admin', 'sales')]

    def get(self, request):
        from apps.network.models import AccessPoint, HotspotLocation, WifiSighting
        from apps.network.services.access_points import SIGHTING_GAP, normalize_mac
        from apps.network.tasks import _usage_by_subscription

        key = parse_spot_key(request.query_params.get('spot'))
        if key is None:
            return Response({'error': 'spot is required'}, status=400)
        today = timezone.localdate()
        try:
            start = dt.date.fromisoformat(request.query_params.get('start_date') or '')
        except ValueError:
            start = today - timedelta(days=29)
        now = timezone.now()

        devices = {}  # mac -> info

        def device(mac):
            return devices.setdefault(mac, {'mac': mac, 'access_point': None, 'connected_since': None,
                                            'signed_in': False, 'ip_address': None, 'session_data_mb': None})

        # 1. On the spot's access points.
        if key[0] == 'loc':
            location = HotspotLocation.objects.filter(pk=key[1]).first()
            if location is None:
                return Response({'error': 'unknown spot'}, status=404)
            aps = {ap.pk: ap.name for ap in AccessPoint.objects.filter(location=location)}
            for row in WifiSighting.objects.filter(access_point_id__in=aps, last_seen__gte=now - SIGHTING_GAP):
                d = device(row.mac_address)
                d['access_point'] = aps[row.access_point_id]
                d['connected_since'] = row.first_seen
            router_id, server = location.router_id, location.hotspot_server
        else:
            aps, router_id, server = {}, key[1], key[2]

        # 2. Live hotspot sessions at the spot: those of its access-point
        # devices, plus (for a server-defined spot) the server's sessions.
        sessions = ActiveSession.objects.filter(session_type='hotspot')
        if key[0] == 'raw' or server:
            sessions = sessions.filter(Q(router_id=router_id, hotspot_server=server)
                                       | Q(mac_address__in=_mac_variants(devices)))
        else:
            sessions = sessions.filter(mac_address__in=_mac_variants(devices))
        session_customer = {}
        for sess in sessions.select_related('customer'):
            mac = normalize_mac(sess.mac_address)
            if not mac:
                continue
            d = device(mac)
            d['signed_in'] = True
            d['ip_address'] = sess.ip_address
            d['connected_since'] = d['connected_since'] or sess.start_time
            d['session_data_mb'] = round((sess.upload_bytes + sess.download_bytes) / 1024 ** 2, 1)
            session_customer[mac] = sess.customer

        # 3. Who bought with each device.
        variants = _mac_variants(devices)
        by_mac = {normalize_mac(c.hotspot_mac_address): c
                  for c in Customer.objects.filter(hotspot_mac_address__in=variants)}
        voucher_customer = {}
        for v in Voucher.objects.filter(used_mac__in=variants, used_by__isnull=False).select_related(
                'used_by').order_by('used_at'):
            voucher_customer[normalize_mac(v.used_mac)] = v.used_by
        owners = {mac: session_customer.get(mac) or by_mac.get(mac) or voucher_customer.get(mac)
                  for mac in devices}
        customer_ids = {c.pk for c in owners.values() if c}

        subs = {}
        for sub in Subscription.objects.filter(customer_id__in=customer_ids).select_related('plan').order_by(
                'created_at'):
            current = sub.status == 'active' and sub.expiry_date > now
            if current or sub.customer_id not in subs or not subs[sub.customer_id][1]:
                subs[sub.customer_id] = (sub, current)
        period_used = _usage_by_subscription([s.pk for s, _ in subs.values()])
        range_used = {r['customer_id']: (r['up'] or 0) + (r['down'] or 0) for r in UsageRecord.objects.filter(
            customer_id__in=customer_ids, created_at__date__gte=start).values('customer_id').annotate(
            up=Sum('upload_bytes'), down=Sum('download_bytes'))}

        from django.db.models.functions import Coalesce

        def sums(qs, who):
            return {r[who]: float(r['v'] or 0) for r in qs.values(who).annotate(v=Sum('value'))}

        txns = Transaction.objects.filter(customer_id__in=customer_ids, status='completed').annotate(value=F('amount'))
        vouchers = Voucher.objects.filter(used_by_id__in=customer_ids).annotate(
            value=Coalesce('amount', 'plan__price'))
        paid_all, paid_range = sums(txns, 'customer_id'), sums(txns.filter(created_at__date__gte=start), 'customer_id')
        vouch_all = sums(vouchers, 'used_by_id')
        vouch_range = sums(vouchers.filter(used_at__date__gte=start), 'used_by_id')

        gb = 1024 ** 3
        out = []
        for mac, d in devices.items():
            c = owners.get(mac)
            sub, current = subs.get(c.pk, (None, False)) if c else (None, False)
            out.append({
                **d,
                'customer': {'id': c.pk, 'username': c.username, 'name': c.get_full_name() or c.username,
                             'phone': mask_msisdn(c.phone_number)} if c else None,
                'plan': {'name': sub.plan.name, 'price': float(sub.plan.price), 'active': current,
                         'expires': sub.expiry_date,
                         'data_used_gb': round(period_used.get(sub.pk, 0) / gb, 2),
                         'data_limit_gb': float(sub.plan.data_limit_gb) if sub.plan.data_limit_gb else None,
                         } if sub else None,
                'data_in_range_gb': round(range_used.get(c.pk, 0) / gb, 2) if c else 0,
                'paid_in_range': round(paid_range.get(c.pk, 0) + vouch_range.get(c.pk, 0), 2) if c else 0,
                'paid_all_time': round(paid_all.get(c.pk, 0) + vouch_all.get(c.pk, 0), 2) if c else 0,
            })
        out.sort(key=lambda r: (not r['signed_in'], r['customer'] is None, -(r['paid_in_range'] or 0)))
        return Response({'spot': request.query_params.get('spot'), 'start_date': start, 'results': out,
                         'access_points': sorted(aps.values())})


def _mac_variants(macs):
    """A MAC as stored in different places: AA:BB:.. and aa:bb:.. (RouterOS
    and the portal both use colons)."""
    out = set()
    for mac in macs:
        out |= {mac.upper(), mac.lower()}
    return out
