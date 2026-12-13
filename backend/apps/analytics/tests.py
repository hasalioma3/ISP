from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import BillingPlan, Voucher, VoucherBatch
from apps.customers.models import Customer


class VoucherUsageReportTests(TestCase):
    def setUp(self):
        patcher = patch('apps.billing.signals.sync_plan_to_routers.delay')
        self.addCleanup(patcher.stop)
        patcher.start()

        self.admin = Customer.objects.create_user(
            username='voucher-report-admin',
            password='test-password',
            role='admin',
            is_staff=True,
        )
        customer = Customer.objects.create(username='voucher-customer', first_name='Voucher User')
        plan = BillingPlan.objects.create(
            name='Voucher plan',
            service_type='hotspot',
            download_speed=10,
            upload_speed=5,
            price='100.00',
            mikrotik_profile='voucher-profile',
        )
        batch = VoucherBatch.objects.create(quantity=2, value='100.00', plan=plan)
        now = timezone.now()
        Voucher.objects.create(
            batch=batch,
            plan=plan,
            code='RECENT1',
            amount='100.00',
            status='used',
            used_by=customer,
            used_at=now,
            used_mac='AA:BB:CC:DD:EE:FF',
        )
        Voucher.objects.create(
            batch=batch,
            plan=plan,
            code='OLDER01',
            amount='100.00',
            status='used',
            used_by=customer,
            used_at=now - timedelta(days=40),
            used_mac='11:22:33:44:55:66',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def test_report_filters_by_date_and_exports_mac(self):
        today = timezone.localdate().isoformat()
        response = self.client.get(
            '/api/analytics/voucher-usage/',
            {'start_date': today, 'end_date': today},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['voucher_code'], 'RECENT1')
        self.assertEqual(response.data['results'][0]['mac_address'], 'AA:BB:CC:DD:EE:FF')

        csv_response = self.client.get('/api/analytics/voucher-usage/', {'export': 'csv'})
        self.assertEqual(csv_response.status_code, 200)
        self.assertIn(b'AA:BB:CC:DD:EE:FF', csv_response.content)
        self.assertIn(b'RECENT1', csv_response.content)

class GatewayStatusTests(TestCase):
    """The dashboard must never wait on Daraja (it froze the page for up to 30s)."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)

    def test_cached_token_means_connected_without_a_request(self):
        from django.core.cache import cache
        from apps.analytics.views import _gateway_status
        cache.set('mpesa_access_token', 'tok', 60)
        with patch('threading.Thread') as thread:
            self.assertIs(_gateway_status(), True)
        thread.assert_not_called()

    def test_no_token_starts_one_background_check_and_reports_checking(self):
        from apps.analytics.views import _gateway_status
        with patch('threading.Thread') as thread:
            self.assertIsNone(_gateway_status())
            self.assertIsNone(_gateway_status())
        thread.assert_called_once()
        thread.return_value.start.assert_called_once()

    def test_failed_check_is_remembered(self):
        from apps.analytics.views import _check_gateway, _gateway_status
        with patch('apps.payments.services.mpesa_service.mpesa_service.get_access_token', return_value=None):
            _check_gateway()
        with patch('threading.Thread') as thread:
            self.assertIs(_gateway_status(), False)
        thread.assert_not_called()


class SavannaDashboardDataTests(TestCase):
    """Fields added for the redesigned dashboard."""

    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay',
                       'apps.billing.signals.network_automation.activate_customer'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import Transaction
        self.Transaction = Transaction
        self.admin = Customer.objects.create(username='boss', is_staff=True, is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.customer = Customer.objects.create(
            username='grace', first_name='Grace', last_name='Wanjiru', phone_number='254722618418',
        )

    def pay(self, amount, days_ago=0, **extra):
        t = self.Transaction.objects.create(
            customer=self.customer, transaction_id=f'T{self.Transaction.objects.count()}',
            amount=amount, payment_method='mpesa', status='completed', **extra,
        )
        self.Transaction.objects.filter(pk=t.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return t

    def test_mask_msisdn(self):
        from apps.analytics.views import mask_msisdn
        self.assertEqual(mask_msisdn('254722618418'), '0722 ••• 418')
        self.assertEqual(mask_msisdn('0722618418'), '0722 ••• 418')
        self.assertEqual(mask_msisdn('a' * 20 + '1234567890' + 'f' * 34), '')  # a hash, not a number
        self.assertEqual(mask_msisdn(''), '')

    def test_revenue_window_and_stk_rate(self):
        from apps.payments.models import PaymentRequest
        from apps.billing.models import BillingPlan
        plan = BillingPlan.objects.create(
            name='Daily', service_type='hotspot', download_speed=5, upload_speed=5,
            price='50.00', mikrotik_profile='daily',
        )
        self.pay(1000, days_ago=1)
        self.pay(500, days_ago=40)
        for state in ('completed', 'completed', 'failed', 'pending'):
            PaymentRequest.objects.create(
                customer=self.customer, plan=plan, phone_number='254722618418', amount=10,
                account_reference='x', transaction_desc='x', status=state,
            )
        data = self.client.get('/api/analytics/dashboard/').data
        self.assertEqual(data['revenue_30d'], 1000.0)
        self.assertEqual(data['revenue_prev_30d'], 500.0)
        self.assertEqual(data['avg_ticket_30d'], 1000.0)
        # pending is still open, so 2 of 3 finished prompts were paid
        self.assertEqual(data['stk_success_rate'], 66.7)

    def test_month_revenue_is_compared_with_the_same_days_of_last_month(self):
        local = timezone.localtime()
        start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_start = (start - timedelta(days=1)).replace(day=1)
        for amount, when in ((300, local - timedelta(minutes=1)),                 # this month
                             (200, last_start + timedelta(minutes=1)),            # last month, same stretch
                             (999, start - timedelta(minutes=1))):                # last month, after that point
            t = self.pay(amount)
            self.Transaction.objects.filter(pk=t.pk).update(created_at=when)
        data = self.client.get('/api/analytics/dashboard/').data
        self.assertEqual(float(data['monthly_revenue']), 300.0)
        self.assertEqual(data['avg_ticket_month'], 300.0)
        if local - start < start - last_start:  # always, except the last moments of a long month
            self.assertEqual(data['revenue_prev_month_to_date'], 200.0)

    def test_payments_feed_section_is_masked_and_light(self):
        self.pay(2500, mpesa_receipt_number='SKC4H7XQ2P', mpesa_phone_number='254722618418')
        data = self.client.get('/api/analytics/dashboard/extra/', {'section': 'payments'}).data
        self.assertEqual(list(data.keys()), ['last_transactions'])
        row = data['last_transactions'][0]
        self.assertEqual(row['phone'], '0722 ••• 418')
        self.assertEqual(row['receipt'], 'SKC4H7XQ2P')
        self.assertEqual(row['name'], 'Grace Wanjiru')
        self.assertNotIn('254722618418', str(data))


class ReportsDrilldownAndPaymentsTests(TestCase):
    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay',
                       'apps.billing.signals.network_automation.activate_customer'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import BillingPlan, Subscription, Transaction, UsageRecord
        self.client = APIClient()
        self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))
        self.customer = Customer.objects.create(username='grace', first_name='Grace', service_type='pppoe')
        plan = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10,
                                          upload_speed=10, price='2500.00', mikrotik_profile='h10')
        self.sub = Subscription.objects.create(customer=self.customer, plan=plan, expiry_date=timezone.now() + timedelta(days=5))
        Transaction.objects.create(customer=self.customer, subscription=self.sub, transaction_id='SKC1', amount=2500,
                                   payment_method='mpesa', status='completed', mpesa_receipt_number='SKC1')
        Transaction.objects.create(customer=self.customer, transaction_id='BAL-1', amount=500,
                                   payment_method='cash', status='completed')
        UsageRecord.objects.create(customer=self.customer, subscription=self.sub, upload_bytes=1024 ** 3,
                                   download_bytes=2 * 1024 ** 3, start_time=timezone.now())
        self.today = timezone.localdate().isoformat()

    def test_revenue_breakdown(self):
        data = self.client.get('/api/analytics/day-breakdown/', {'kind': 'revenue', 'date': self.today}).data
        self.assertEqual(data['total'], 3000.0)
        self.assertEqual({r['name'] for r in data['by_plan']}, {'Home 10', 'Balance / no plan'})
        self.assertEqual({r['name'] for r in data['by_method']}, {'M-Pesa', 'Cash'})
        self.assertEqual(len(data['items']), 2)

    def test_usage_breakdown_and_daily_series(self):
        data = self.client.get('/api/analytics/day-breakdown/', {'kind': 'usage', 'date': self.today}).data
        self.assertEqual(data['total_gb'], 3.0)
        self.assertEqual(data['items'][0]['username'], 'grace')
        days = self.client.get('/api/analytics/usage-daily/', {'start_date': self.today, 'end_date': self.today}).data
        self.assertEqual(days, [{'date': self.today, 'upload_gb': 1.0, 'download_gb': 2.0, 'total_gb': 3.0, 'users': 1}])

    def test_technician_cannot_see_revenue_breakdown(self):
        self.client.force_authenticate(Customer.objects.create(username='tech', is_staff=True, role='technician'))
        res = self.client.get('/api/analytics/day-breakdown/', {'kind': 'revenue', 'date': self.today})
        self.assertEqual(res.status_code, 403)

    def test_recent_payments_lists_matched_c2b_once(self):
        from apps.billing.models import Transaction
        from apps.payments.models import C2BPayment
        C2BPayment.objects.create(transaction_id='SKC9', amount=1000, msisdn='hash', matched_customer=self.customer, raw_data={},
                                  status='activated')
        # The processor writes a Transaction twin with the same code.
        Transaction.objects.create(customer=self.customer, transaction_id='SKC9', amount=1000,
                                   payment_method='mpesa', status='completed', mpesa_receipt_number='SKC9')
        data = self.client.get('/api/analytics/recent-payments/').data
        codes = [r['transaction_id'] for r in data['results']]
        self.assertEqual(sorted(codes), ['SKC1', 'SKC9'])
        self.assertEqual(data['count'], 2)
        self.assertEqual([r['method'] for r in data['results'] if r['transaction_id'] == 'SKC9'], ['c2b'])


class ReportExportTests(TestCase):
    """Every report downloads as both CSV and PDF."""

    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay',
                       'apps.billing.signals.network_automation.activate_customer'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import Transaction
        self.client = APIClient()
        self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))
        customer = Customer.objects.create(username='grace', first_name='Grace')
        Transaction.objects.create(customer=customer, transaction_id='SKC1', amount=2500,
                                   payment_method='mpesa', status='completed', mpesa_receipt_number='SKC1')
        self.today = timezone.localdate().isoformat()

    def check(self, url, params=None):
        for fmt, ctype, magic in (
            ('csv', 'text/csv', None),
            ('xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', b'PK'),
            ('pdf', 'application/pdf', b'%PDF'),
        ):
            res = self.client.get(url, {**(params or {}), 'export': fmt})
            self.assertEqual(res.status_code, 200, f'{url} {fmt}')
            self.assertTrue(res['Content-Type'].startswith(ctype), f'{url} {fmt}: {res["Content-Type"]}')
            self.assertIn(f'.{fmt}"', res['Content-Disposition'])
            if magic:
                self.assertTrue(res.content.startswith(magic))

    def test_all_reports_export_csv_and_pdf(self):
        day = {'start_date': self.today, 'end_date': self.today}
        self.check('/api/analytics/income/', day)
        self.check('/api/analytics/voucher-usage/', day)
        self.check('/api/analytics/data-usage/', {'period': 'daily', 'date': self.today})
        self.check('/api/analytics/usage-daily/', day)
        self.check('/api/analytics/day-breakdown/', {'kind': 'revenue', 'date': self.today})
        self.check('/api/analytics/day-breakdown/', {'kind': 'usage', 'date': self.today})
        self.check('/api/analytics/recent-payments/')
        self.check('/api/accounting/dashboard/', day)

    def test_income_csv_keeps_plain_header_row(self):
        res = self.client.get('/api/analytics/income/', {'export': 'csv'})
        first_line = res.content.decode().splitlines()[0]
        self.assertTrue(first_line.startswith('Revenue report') or first_line.startswith('Date'))


class PaymentsPageTests(TestCase):
    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay',
                       'apps.billing.signals.network_automation.activate_customer'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import BillingPlan, Subscription, Transaction
        self.client = APIClient()
        self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))
        grace = Customer.objects.create(username='grace')
        plan = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10,
                                          upload_speed=10, price='2500.00', mikrotik_profile='h10')
        sub = Subscription.objects.create(customer=grace, plan=plan, expiry_date=timezone.now() + timedelta(days=30))
        Transaction.objects.create(customer=grace, subscription=sub, transaction_id='STK1', amount=2500,
                                   payment_method='mpesa', status='completed')
        old = Transaction.objects.create(customer=grace, transaction_id='STK0', amount=100,
                                         payment_method='mpesa', status='completed')
        Transaction.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=40))
        from apps.payments.models import C2BPayment
        C2BPayment.objects.create(transaction_id='TILL1', amount=50, msisdn='h' * 64, raw_data={}, first_name='SAMSON')

    def test_used_for_and_assign_state(self):
        rows = {r['transaction_id']: r for r in self.client.get('/api/analytics/recent-payments/').data['results']}
        self.assertEqual(rows['STK1']['used_for'], 'Home 10')
        self.assertEqual(rows['STK0']['used_for'], 'Account balance')
        self.assertIsNone(rows['TILL1']['used_for'])  # unmatched -> the page offers Assign
        self.assertFalse(rows['TILL1']['matched'])

    def test_period_filter_and_totals(self):
        today = timezone.localdate()
        data = self.client.get('/api/analytics/recent-payments/', {
            'start_date': (today - timedelta(days=7)).isoformat(), 'end_date': today.isoformat(),
        }).data
        self.assertEqual(sorted(r['transaction_id'] for r in data['results']), ['STK1', 'TILL1'])
        self.assertEqual(data['count'], 2)
        self.assertEqual(data['amount_total'], 2550.0)
        self.assertEqual(data['unassigned'], 1)


class FupClientsViewTests(TestCase):
    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.network_automation'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import Subscription, UsageRecord
        plan = BillingPlan.objects.create(
            name='Home 10', service_type='pppoe', download_speed=10, upload_speed=10, price='1000.00',
            mikrotik_profile='home10', fup_limit_gb=100, fup_download_speed=3, fup_upload_speed=3,
        )
        now = timezone.now()
        gb = 1024 ** 3

        def sub(username, used_gb, fup):
            customer = Customer.objects.create(username=username, service_type='pppoe', phone_number='0722618418')
            s = Subscription.objects.create(customer=customer, plan=plan, expiry_date=now + timedelta(days=20),
                                            fup_applied=fup)
            UsageRecord.objects.create(customer=customer, subscription=s, upload_bytes=used_gb * gb // 4,
                                       download_bytes=used_gb * gb * 3 // 4, start_time=now)
            return s

        sub('heavy', 140, True)
        sub('over', 104, True)
        sub('light', 20, False)  # under the limit, not throttled: not listed

    def _get(self, role):
        user = Customer.objects.create_user(username=f'staff-{role}', password='x', role=role, is_staff=True)
        client = APIClient()
        client.force_authenticate(user)
        return client.get('/api/analytics/fup-clients/')

    def test_lists_throttled_pppoe_clients_highest_first(self):
        res = self._get('admin')
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r['username'] for r in res.data['results']], ['heavy', 'over'])
        heavy = res.data['results'][0]
        self.assertEqual((heavy['used_gb'], heavy['fup_limit_gb'], heavy['percent']), (140.0, 100, 140.0))
        self.assertEqual((heavy['throttled_to'], heavy['normal_speed']), ('3M/3M', '10M/10M'))
        self.assertEqual(heavy['phone'], '0722 ••• 418')

    def test_sales_and_technicians_can_see_it(self):
        for role in ('sales', 'technician'):
            self.assertEqual(self._get(role).status_code, 200, role)

    def test_subscribers_cannot(self):
        client = APIClient()
        client.force_authenticate(Customer.objects.create(username='someone'))
        self.assertEqual(client.get('/api/analytics/fup-clients/').status_code, 403)


class HotspotLocationReportTests(TestCase):
    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.network_automation'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import Subscription, Transaction, UsageRecord
        from apps.network.models import HotspotLocation, Router
        self.router = Router.objects.create(name='Town', ip_address='10.0.0.1', username='u', password='p')
        HotspotLocation.objects.create(router=self.router, hotspot_server='hs-market', name='Market')
        plan = BillingPlan.objects.create(name='Daily 50', service_type='hotspot', download_speed=5, upload_speed=5,
                                          price='50.00', mikrotik_profile='daily50')
        now = timezone.now()
        gb = 1024 ** 3

        def buyer(username, server, amount, used=True):
            customer = Customer.objects.create(username=username, service_type='hotspot')
            sub = Subscription.objects.create(customer=customer, plan=plan, expiry_date=now + timedelta(days=1))
            if amount:
                Transaction.objects.create(customer=customer, subscription=sub, transaction_id=f'T-{username}',
                                           amount=amount, status='completed')
            if used:
                UsageRecord.objects.create(customer=customer, subscription=sub, download_bytes=2 * gb,
                                           start_time=now, nas_ip_address='10.0.0.1', hotspot_server=server)
            return customer

        buyer('amina', 'hs-market', '50.00')
        buyer('otieno', 'hs-market', '50.00')
        buyer('kevin', 'hs-stage', '100.00')   # spot not named yet
        buyer('later', '', '50.00', used=False)  # bought, not used yet

        # A voucher redeemed and used at the stage.
        vcustomer = buyer('wanjiku', 'hs-stage', None)
        batch = VoucherBatch.objects.create(plan=plan, quantity=1)
        Voucher.objects.create(code='ABC123', plan=plan, batch=batch, status='used', used_by=vcustomer,
                               used_at=now - timedelta(minutes=1))

        self.admin = Customer.objects.create_user(username='boss', password='x', role='admin', is_staff=True)

    def _get(self, user=None):
        client = APIClient()
        client.force_authenticate(user or self.admin)
        return client.get('/api/analytics/hotspot-locations/')

    def test_sales_usage_and_vouchers_per_spot(self):
        res = self._get()
        self.assertEqual(res.status_code, 200, res.data)
        spots = {r['name']: r for r in res.data['results']}
        market, stage = spots['Market'], spots['Town · hs-stage']
        self.assertTrue(market['named'])
        self.assertFalse(stage['named'])
        self.assertEqual((market['users'], market['data_gb'], market['sales_count'], market['sales_amount']),
                         (2, 4.0, 2, 100.0))
        self.assertEqual((stage['users'], stage['sales_count'], stage['sales_amount']), (2, 1, 100.0))
        self.assertEqual((stage['voucher_count'], stage['voucher_value'], stage['total_value']), (1, 50.0, 150.0))
        self.assertEqual(res.data['not_used_yet']['sales_count'], 1)

    def test_technicians_cannot_see_the_money(self):
        tech = Customer.objects.create_user(username='tech', password='x', role='technician', is_staff=True)
        self.assertEqual(self._get(tech).status_code, 403)


@override_settings(NOTIFICATIONS_ENCRYPTION_KEY=Fernet.generate_key().decode())
class HotspotSaleAtPurchaseTests(TestCase):
    """Two spots on one router port and hotspot server, told apart by their
    access points: a sale goes where the buyer's phone was when paying."""

    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.network_automation'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import Subscription, Transaction, UsageRecord
        from apps.network.models import AccessPoint, HotspotLocation, Router, WifiSighting
        router = Router.objects.create(name='Town', ip_address='10.0.0.1', username='u', password='p')
        market = HotspotLocation.objects.create(router=router, name='Market')
        stage = HotspotLocation.objects.create(router=router, name='Stage')
        ap_market = AccessPoint.objects.create(location=market, name='NS Market', ip_address='10.0.1.20',
                                               username='ubnt', password='x')
        ap_stage = AccessPoint.objects.create(location=stage, name='NS Stage', ip_address='10.0.1.21',
                                              username='ubnt', password='x')
        plan = BillingPlan.objects.create(name='Daily 50', service_type='hotspot', download_speed=5, upload_speed=5,
                                          price='50.00', mikrotik_profile='daily50')
        now = timezone.now()
        phone = 'AA:BB:CC:DD:EE:01'
        # Paid at the market...
        WifiSighting.objects.create(access_point=ap_market, mac_address=phone, first_seen=now - timedelta(minutes=5),
                                    last_seen=now + timedelta(minutes=1))
        customer = Customer.objects.create(username='amina', service_type='hotspot', hotspot_mac_address=phone)
        sub = Subscription.objects.create(customer=customer, plan=plan, expiry_date=now + timedelta(days=1))
        Transaction.objects.create(customer=customer, subscription=sub, transaction_id='T1', amount='50.00',
                                   status='completed')
        # ...then walked to the stage and used it all there.
        UsageRecord.objects.create(customer=customer, subscription=sub, download_bytes=1024 ** 3, start_time=now,
                                   nas_ip_address='10.0.0.1', hotspot_server='hotspot1', access_point=ap_stage)
        self.admin = Customer.objects.create_user(username='boss', password='x', role='admin', is_staff=True)

    def test_sale_follows_the_phone_usage_follows_the_access_point(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        res = client.get('/api/analytics/hotspot-locations/')
        spots = {r['name']: r for r in res.data['results']}
        self.assertEqual((spots['Market']['sales_count'], spots['Market']['sales_at_purchase']), (1, 1))
        self.assertEqual((spots['Market']['data_gb'], spots['Stage']['data_gb']), (0, 1.0))
        self.assertEqual(spots['Stage']['sales_count'], 0)
        self.assertEqual(spots['Market']['access_points'], ['NS Market'])


@override_settings(NOTIFICATIONS_ENCRYPTION_KEY=Fernet.generate_key().decode())
class HotspotSpotDevicesTests(TestCase):
    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.network_automation'):
            patcher = patch(target)
            self.addCleanup(patcher.stop)
            patcher.start()
        from apps.billing.models import Subscription, Transaction, UsageRecord
        from apps.network.models import AccessPoint, ActiveSession, HotspotLocation, Router, WifiSighting
        router = Router.objects.create(name='Town', ip_address='10.0.0.1', username='u', password='p')
        self.spot = HotspotLocation.objects.create(router=router, name='Test Spot')
        ap = AccessPoint.objects.create(location=self.spot, name='Test NS', ip_address='10.5.90.115',
                                        username='ubnt', password='x')
        plan = BillingPlan.objects.create(name='Daily 50', service_type='hotspot', download_speed=5, upload_speed=5,
                                          price='50.00', mikrotik_profile='daily50')
        now = timezone.now()
        buyer = Customer.objects.create(username='0722_EE01', first_name='Amina', service_type='hotspot',
                                        hotspot_mac_address='aa:bb:cc:dd:ee:01', phone_number='0722618418')
        sub = Subscription.objects.create(customer=buyer, plan=plan, expiry_date=now + timedelta(hours=20))
        Transaction.objects.create(customer=buyer, subscription=sub, transaction_id='T1', amount='50.00',
                                   status='completed')
        UsageRecord.objects.create(customer=buyer, subscription=sub, download_bytes=3 * 1024 ** 3, start_time=now)
        for mac in ('AA:BB:CC:DD:EE:01', 'AA:BB:CC:DD:EE:02'):  # the second hasn't bought
            WifiSighting.objects.create(access_point=ap, mac_address=mac, first_seen=now - timedelta(minutes=30),
                                        last_seen=now)
        ActiveSession.objects.create(customer=buyer, router=router, session_type='hotspot', session_id='*1',
                                     username='0722_EE01', ip_address='10.5.50.9', mac_address='AA:BB:CC:DD:EE:01',
                                     hotspot_server='hotspot1', start_time=now, download_bytes=5 * 1024 ** 2)
        self.admin = Customer.objects.create_user(username='boss', password='x', role='admin', is_staff=True)

    def test_devices_matched_to_their_plan_data_and_money(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        res = client.get('/api/analytics/hotspot-locations/devices/', {'spot': f'loc-{self.spot.pk}'})
        self.assertEqual(res.status_code, 200, res.data)
        first, second = res.data['results']
        self.assertEqual((first['mac'], first['signed_in'], first['access_point']), ('AA:BB:CC:DD:EE:01', True, 'Test NS'))
        self.assertEqual((first['customer']['name'], first['plan']['name'], first['plan']['active']),
                         ('Amina', 'Daily 50', True))
        self.assertEqual((first['plan']['data_used_gb'], first['paid_in_range']), (3.0, 50.0))
        self.assertEqual((second['mac'], second['customer'], second['signed_in']), ('AA:BB:CC:DD:EE:02', None, False))

    def test_report_has_a_key_per_row_and_a_daily_trend(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        res = client.get('/api/analytics/hotspot-locations/')
        self.assertTrue(all(r['key'] for r in res.data['results']))
        self.assertEqual(res.data['trend']['bucket'], 'day')
        self.assertEqual(len(res.data['trend']['points']), 30)
        today = res.data['trend']['points'][-1]['values']
        self.assertEqual(sum(today.values()), 50.0)
