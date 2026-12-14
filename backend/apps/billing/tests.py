from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import BillingPlan
from apps.billing.serializers import BillingPlanSerializer
from apps.customers.models import Customer


class PublicBillingPlanVisibilityTests(TestCase):
	def setUp(self):
		patcher = patch('apps.billing.signals.sync_plan_to_routers.delay')
		self.addCleanup(patcher.stop)
		patcher.start()

		self.public_plan = BillingPlan.objects.create(
			name='Public hotspot plan',
			service_type='hotspot',
			download_speed=10,
			upload_speed=5,
			price='100.00',
			mikrotik_profile='public-profile',
		)
		self.promo_plan = BillingPlan.objects.create(
			name='Voucher promo plan',
			service_type='hotspot',
			download_speed=10,
			upload_speed=5,
			price='50.00',
			mikrotik_profile='promo-profile',
			is_active=True,
			is_promo=True,
		)
		self.client = APIClient()

	def test_public_list_and_retrieve_hide_active_promo_plan(self):
		response = self.client.get('/api/billing/plans/')
		plans = response.data.get('results', response.data)

		self.assertEqual(response.status_code, 200)
		self.assertEqual([plan['id'] for plan in plans], [self.public_plan.id])
		self.assertEqual(
			self.client.get(f'/api/billing/plans/{self.promo_plan.id}/').status_code,
			404,
		)

	def test_staff_can_still_see_active_promo_plan(self):
		admin = Customer.objects.create_user(
			username='billing-plan-admin',
			password='test-password',
			role='admin',
			is_staff=True,
		)
		self.client.force_authenticate(user=admin)

		response = self.client.get('/api/billing/plans/')
		plans = response.data.get('results', response.data)

		self.assertEqual(response.status_code, 200)
		self.assertIn(self.promo_plan.id, [plan['id'] for plan in plans])


class FupPlanValidationTests(TestCase):
	def setUp(self):
		self.plan_data = {
			'name': 'FUP plan',
			'service_type': 'pppoe',
			'download_speed': 20,
			'upload_speed': 10,
			'price': '100.00',
			'mikrotik_profile': 'fup-profile',
		}

	def test_fup_is_optional(self):
		serializer = BillingPlanSerializer(data=self.plan_data)
		self.assertTrue(serializer.is_valid(), serializer.errors)
		self.assertIsNone(serializer.validated_data.get('fup_limit_gb'))

	def test_fractional_data_limit_is_accepted(self):
		serializer = BillingPlanSerializer(data={**self.plan_data, 'data_limit_gb': '0.5'})
		self.assertTrue(serializer.is_valid(), serializer.errors)
		self.assertEqual(str(serializer.validated_data['data_limit_gb']), '0.500')

	def test_fup_requires_limit_and_both_speeds(self):
		serializer = BillingPlanSerializer(data={**self.plan_data, 'fup_limit_gb': 10})
		self.assertFalse(serializer.is_valid())
		self.assertIn('fup_limit_gb', serializer.errors)

	def test_fup_speeds_must_not_exceed_plan_speeds(self):
		serializer = BillingPlanSerializer(data={
			**self.plan_data,
			'fup_limit_gb': 10,
			'fup_download_speed': 21,
			'fup_upload_speed': 5,
		})
		self.assertFalse(serializer.is_valid())
		self.assertIn('fup_download_speed', serializer.errors)

	def test_valid_fup_configuration_is_accepted(self):
		serializer = BillingPlanSerializer(data={
			**self.plan_data,
			'fup_limit_gb': 10,
			'fup_download_speed': 5,
			'fup_upload_speed': 2,
		})
		self.assertTrue(serializer.is_valid(), serializer.errors)

	def test_fup_threshold_must_be_below_hard_data_limit(self):
		serializer = BillingPlanSerializer(data={
			**self.plan_data,
			'data_limit_gb': 10,
			'fup_limit_gb': 10,
			'fup_download_speed': 5,
			'fup_upload_speed': 2,
		})
		self.assertFalse(serializer.is_valid())
		self.assertIn('fup_limit_gb', serializer.errors)


class BillingPlanCreateReliabilityTests(TestCase):
	def setUp(self):
		self.admin = Customer.objects.create_user(
			username='plan-create-admin',
			password='test-password',
			role='admin',
			is_staff=True,
		)
		self.client = APIClient()
		self.client.force_authenticate(user=self.admin)
		self.plan_data = {
			'name': 'Reliable plan',
			'service_type': 'pppoe',
			'download_speed': 10,
			'upload_speed': 5,
			'price': '100.00',
			'mikrotik_profile': 'reliable-profile',
		}

	def test_duplicate_name_is_rejected_case_insensitively(self):
		BillingPlan.objects.create(**self.plan_data)
		serializer = BillingPlanSerializer(data={**self.plan_data, 'name': ' reliable PLAN '})

		self.assertFalse(serializer.is_valid())
		self.assertIn('name', serializer.errors)

	def test_plan_create_succeeds_when_celery_broker_is_unavailable(self):
		with patch(
			'apps.billing.signals.sync_plan_to_routers.delay',
			side_effect=RuntimeError('Redis unavailable'),
		), self.captureOnCommitCallbacks(execute=True):
			response = self.client.post('/api/billing/plans/', self.plan_data, format='json')

		self.assertEqual(response.status_code, 201)
		self.assertTrue(BillingPlan.objects.filter(name='Reliable plan').exists())


class FourLetterVoucherTests(TestCase):
	"""Voucher codes are 4 letters, case-insensitive, and wrong guesses are limited."""

	def setUp(self):
		from django.core.cache import cache
		cache.clear()
		self.addCleanup(cache.clear)
		for target in ('apps.billing.signals.sync_plan_to_routers.delay',
					   'apps.billing.signals.network_automation.activate_customer',
					   'apps.customers.signals.network_automation.activate_customer'):
			patcher = patch(target)
			self.addCleanup(patcher.stop)
			patcher.start()
		self.plan = BillingPlan.objects.create(
			name='Daily', service_type='hotspot', download_speed=5, upload_speed=5,
			price='50.00', mikrotik_profile='daily',
		)
		self.client = APIClient()

	def generate(self, n=20):
		self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))
		res = self.client.post('/api/billing/vouchers/generate/', {'quantity': n, 'plan_id': self.plan.pk}, format='json')
		self.client.force_authenticate(None)
		self.assertEqual(res.status_code, 201, res.data)
		return [v['code'] for v in res.data['vouchers']]

	def test_codes_are_four_unambiguous_letters(self):
		codes = self.generate(50)
		self.assertEqual(len(set(codes)), 50)
		for code in codes:
			self.assertRegex(code, r'^[A-HJ-NP-Z]{4}$')

	def test_redeem_is_case_insensitive_and_login_too(self):
		code = self.generate(1)[0]
		res = self.client.post('/api/billing/vouchers/redeem/', {'code': f'  {code.lower()} '}, format='json')
		self.assertEqual(res.status_code, 200, res.data)
		login = self.client.post('/api/customers/login/', {'username': code.lower(), 'password': code.lower()}, format='json')
		self.assertEqual(login.status_code, 200, login.data)

	def test_old_six_character_codes_still_redeem(self):
		from apps.billing.models import Voucher, VoucherBatch
		batch = VoucherBatch.objects.create(quantity=1, value=50, plan=self.plan)
		Voucher.objects.create(batch=batch, code='AB12CD', amount=50, plan=self.plan, status='active')
		res = self.client.post('/api/billing/vouchers/redeem/', {'code': 'ab12cd'}, format='json')
		self.assertEqual(res.status_code, 200, res.data)

	def test_wrong_guesses_are_limited_per_device(self):
		code = self.generate(1)[0]
		wrong = 'ZZZZ' if code != 'ZZZZ' else 'YYYY'
		for _ in range(5):
			res = self.client.post('/api/billing/vouchers/redeem/', {'code': wrong, 'mac_address': 'AA:BB:CC:DD:EE:FF'}, format='json')
			self.assertEqual(res.status_code, 400)
		res = self.client.post('/api/billing/vouchers/redeem/', {'code': code, 'mac_address': 'aa-bb-cc-dd-ee-ff'}, format='json')
		self.assertEqual(res.status_code, 429)
		# Another device on the same site isn't blocked.
		res = self.client.post('/api/billing/vouchers/redeem/', {'code': code, 'mac_address': '11:22:33:44:55:66'}, format='json')
		self.assertEqual(res.status_code, 200, res.data)


class VoucherBatchToSalesTests(TestCase):
    def setUp(self):
        for target in ('apps.billing.signals.sync_plan_to_routers.delay',):
            p = patch(target)
            self.addCleanup(p.stop)
            p.start()
        from apps.billing.models import Voucher, VoucherBatch
        from apps.notifications.models import NotificationSettings
        NotificationSettings.objects.update_or_create(pk=1, defaults={'sales_phones': '0711000009'})
        self.plan = BillingPlan.objects.create(name='Daily', service_type='hotspot', download_speed=5, upload_speed=5,
                                               price='50.00', mikrotik_profile='d')
        self.batch = VoucherBatch.objects.create(quantity=3, value=50, plan=self.plan)
        for code, st in (('ABCD', 'active'), ('EFGH', 'active'), ('JKLM', 'used')):
            Voucher.objects.create(batch=self.batch, code=code, amount=50, plan=self.plan, status=st)
        self.seller = Customer.objects.create(username='mo', first_name='Mo', is_staff=True, role='sales',
                                              phone_number='0711000001')
        self.client = APIClient()
        self.client.force_authenticate(self.seller)

    def test_contacts_include_sales_staff_and_settings(self):
        res = self.client.get('/api/billing/batches/sales-contacts/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual({c['value'] for c in res.data['contacts']}, {'0711000001', '0711000009'})

    def test_send_unused_codes(self):
        from apps.notifications.admin_emails import send_voucher_batch
        with patch('apps.notifications.dispatch.AfricasTalkingService.send_sms',
                   return_value={'success': True, 'data': {}}) as sms, \
             patch('apps.notifications.admin_emails.send_voucher_batch.delay', side_effect=send_voucher_batch):
            res = self.client.post(f'/api/billing/batches/{self.batch.id}/send/',
                                   {'phones': ['0711000009'], 'channels': ['sms']}, format='json')
        self.assertEqual(res.status_code, 200)
        text = sms.call_args.args[1]
        self.assertIn('ABCD', text)
        self.assertNotIn('JKLM', text)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.sent_to, '0711000009')

    def test_needs_a_recipient(self):
        res = self.client.post(f'/api/billing/batches/{self.batch.id}/send/', {'phones': []}, format='json')
        self.assertEqual(res.status_code, 400)


class SwitchChargesOnlyTopUpTests(TestCase):
	"""An upgrade keeps the end date and charges only the daily-rate difference for the days left; a
	downgrade starts a fresh period with the unused value credited."""

	def setUp(self):
		for target in ('apps.billing.signals.sync_plan_to_routers.delay',
					   'apps.billing.signals.network_automation.activate_customer',
					   'apps.customers.signals.network_automation.activate_customer',
					   'apps.payments.services.payment_processor.send_payment_confirmation_sms.delay'):
			patcher = patch(target)
			self.addCleanup(patcher.stop)
			patcher.start()
		from datetime import timedelta
		from django.utils import timezone
		from apps.billing.models import Subscription
		self.small = BillingPlan.objects.create(
			name='Home 5', service_type='pppoe', download_speed=5, upload_speed=5,
			price='1500.00', mikrotik_profile='home-5', duration_value=30, duration_unit='days',
		)
		self.big = BillingPlan.objects.create(
			name='Home 20', service_type='pppoe', download_speed=20, upload_speed=20,
			price='3000.00', mikrotik_profile='home-20', duration_value=30, duration_unit='days',
		)
		self.tiny = BillingPlan.objects.create(
			name='Home 1', service_type='pppoe', download_speed=1, upload_speed=1,
			price='300.00', mikrotik_profile='home-1', duration_value=30, duration_unit='days',
		)
		for p in (self.small, self.big, self.tiny):
			p.refresh_from_db()
		self.customer = Customer.objects.create(username='alice', phone_number='0722000001', service_type='pppoe')
		# 20 of 30 days left on the 1,500 plan -> KES 1,000 unused (a hair under, as time runs).
		self.sub = Subscription.objects.create(
			customer=self.customer, plan=self.small, status='active',
			expiry_date=timezone.now() + timedelta(days=20),
		)
		self.client = APIClient()
		self.client.force_authenticate(self.customer)

	def stk(self, plan):
		with patch('apps.payments.views.mpesa_service.initiate_stk_push',
				   return_value={'success': True, 'data': {'MerchantRequestID': 'm1', 'CheckoutRequestID': 'ws_1'}}) as stk:
			res = self.client.post('/api/payments/initiate/', {'plan_id': plan.pk, 'phone_number': '0722000001'}, format='json')
		return res, stk

	def callback(self, amount, receipt='RCPT0001'):
		from apps.payments.services.payment_processor import payment_processor
		return payment_processor.process_callback({'Body': {'stkCallback': {
			'MerchantRequestID': 'm1', 'CheckoutRequestID': 'ws_1', 'ResultCode': 0, 'ResultDesc': 'ok',
			'CallbackMetadata': {'Item': [
				{'Name': 'Amount', 'Value': amount}, {'Name': 'MpesaReceiptNumber', 'Value': receipt},
				{'Name': 'TransactionDate', 'Value': 20261118120000}, {'Name': 'PhoneNumber', 'Value': 254722000001},
			]},
		}}})

	def test_quote_shows_top_up(self):
		res = self.client.get('/api/billing/purchase-quote/', {'plan_id': self.big.pk})
		self.assertEqual(res.status_code, 200, res.data)
		self.assertTrue(res.data['is_switch'])
		self.assertEqual(res.data['current_plan']['name'], 'Home 5')
		# Upgrade, 20 days left: (3000/30 - 1500/30) x 20 = 1,000 top-up.
		self.assertEqual(res.data['amount_due'], 1000)
		renew = self.client.get('/api/billing/purchase-quote/', {'plan_id': self.small.pk}).data
		self.assertFalse(renew['is_switch'])
		self.assertEqual(renew['amount_due'], 1500)

	def test_stk_charges_top_up_and_callback_applies_switch(self):
		from decimal import Decimal
		res, stk = self.stk(self.big)
		self.assertEqual(res.status_code, 200, res.data)
		self.assertEqual(stk.call_args.kwargs['amount'], Decimal('1000'))
		end_before = self.sub.expiry_date
		self.callback(1000)
		self.sub.refresh_from_db()
		self.customer.refresh_from_db()
		self.assertEqual(self.sub.plan, self.big)
		self.assertEqual(self.sub.expiry_date, end_before)  # the end date doesn't move
		# The top-up shrinks as time passes, so a few cents may be left over -- never a shortfall.
		self.assertGreaterEqual(self.customer.account_balance, Decimal('0'))
		self.assertLess(self.customer.account_balance, Decimal('1'))

	def test_paying_same_switch_twice_does_not_double_the_credit(self):
		from decimal import Decimal
		from apps.billing.services import purchase_plan
		quote = (self.small.pk, Decimal('2000'))
		_, _, applied = purchase_plan(self.customer, self.big, Decimal('1000'), quote=quote)
		self.assertTrue(applied)
		bal = self.customer.account_balance
		_, _, applied = purchase_plan(self.customer, self.big, Decimal('1000'), quote=quote)
		self.assertFalse(applied)  # now on Home 20 already: a renewal needs the full 3,000
		self.assertEqual(self.customer.account_balance, bal + Decimal('1000'))

	def test_downgrade_still_starts_a_fresh_period(self):
		from datetime import timedelta
		from django.utils import timezone
		from apps.billing.services import apply_subscription
		sub, credited = apply_subscription(self.customer, self.tiny)
		self.assertAlmostEqual(float(credited), 1000, delta=1)
		self.assertGreater(sub.expiry_date, timezone.now() + timedelta(days=29))

	def test_upgrade_from_balance_keeps_end_date(self):
		from decimal import Decimal
		from apps.billing.services import purchase_plan_from_balance
		self.customer.account_balance = Decimal('1200')
		self.customer.save()
		end_before = self.sub.expiry_date
		sub, _ = purchase_plan_from_balance(self.customer, self.big)
		self.customer.refresh_from_db()
		self.assertEqual((sub.plan_id, sub.expiry_date), (self.big.pk, end_before))
		self.assertAlmostEqual(float(self.customer.account_balance), 200, delta=1)

	def test_downgrade_covered_by_credit_needs_no_stk(self):
		res, stk = self.stk(self.tiny)
		self.assertEqual(res.status_code, 400)
		self.assertTrue(res.data['no_payment_needed'])
		stk.assert_not_called()
		quote = self.client.get('/api/billing/purchase-quote/', {'plan_id': self.tiny.pk}).data
		self.assertEqual(quote['amount_due'], 0)
		self.assertTrue(quote['balance_covers'])
		res = self.client.post('/api/billing/purchase-with-balance/', {'plan_id': self.tiny.pk}, format='json')
		self.assertEqual(res.status_code, 200, res.data)
		self.customer.refresh_from_db()
		self.assertAlmostEqual(float(self.customer.account_balance), 700, delta=1)


class AutoRenewFromBalanceTests(TestCase):
	"""At expiry, money on account renews the plan the subscriber is on now."""

	def setUp(self):
		from decimal import Decimal
		from datetime import timedelta
		from django.utils import timezone
		from apps.billing.models import Subscription
		for target in ('apps.billing.signals.sync_plan_to_routers.delay',
					   'apps.billing.signals.network_automation.activate_customer',
					   'apps.notifications.tasks.send_suspension_notice.delay',
					   'apps.notifications.tasks.send_auto_renew_notice.delay'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		self.suspend = patch('apps.billing.signals.network_automation.suspend_customer',
							 return_value={'success': True})
		self.addCleanup(self.suspend.stop)
		self.suspended = self.suspend.start()
		self.plan = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10,
											   upload_speed=10, price='2500.00', mikrotik_profile='home10')
		self.customer = Customer.objects.create(username='wanjiku', service_type='pppoe',
												account_balance=Decimal('3000'))
		self.expired_at = timezone.now() - timedelta(minutes=1)
		self.sub = Subscription.objects.create(customer=self.customer, plan=self.plan, status='active',
											   expiry_date=timezone.now() + timedelta(days=1))
		Subscription.objects.filter(pk=self.sub.pk).update(expiry_date=self.expired_at)

	def _run(self):
		from apps.network.tasks import check_expired_subscriptions
		with self.captureOnCommitCallbacks(execute=True):
			check_expired_subscriptions()
		self.sub.refresh_from_db()
		self.customer.refresh_from_db()

	def test_balance_renews_the_same_subscription_without_a_suspension(self):
		from decimal import Decimal
		from apps.billing.models import Transaction
		self._run()
		self.assertEqual(self.sub.status, 'active')
		# Extended from the old expiry, to midnight of the day it runs out (PPPoE).
		from apps.billing.models import end_of_local_day
		self.assertEqual(self.sub.expiry_date, end_of_local_day(self.expired_at + self.plan.get_duration_timedelta()))
		self.assertEqual(self.customer.account_balance, Decimal('500'))
		txn = Transaction.objects.get()
		self.assertEqual((txn.payment_method, txn.amount, txn.subscription_id), ('balance', Decimal('2500'), self.sub.pk))
		self.assertTrue(txn.transaction_id.startswith('AUTORENEW-'))
		self.suspended.assert_not_called()

	def test_a_plan_switched_to_before_expiry_is_the_one_renewed(self):
		from decimal import Decimal
		cheap = BillingPlan.objects.create(name='Home 5', service_type='pppoe', download_speed=5,
										   upload_speed=5, price='1500.00', mikrotik_profile='home5')
		from apps.billing.models import Subscription
		Subscription.objects.filter(pk=self.sub.pk).update(plan=cheap)
		self._run()
		self.assertEqual((self.sub.plan_id, self.sub.status), (cheap.pk, 'active'))
		self.assertEqual(self.customer.account_balance, Decimal('1500'))

	def test_not_enough_balance_expires_as_before(self):
		from decimal import Decimal
		Customer.objects.filter(pk=self.customer.pk).update(account_balance=Decimal('2000'))
		self._run()
		self.assertEqual(self.sub.status, 'expired')
		self.assertEqual(self.customer.account_balance, Decimal('2000'))
		self.suspended.assert_called_once()

	def test_a_retired_plan_is_not_renewed(self):
		BillingPlan.objects.filter(pk=self.plan.pk).update(is_active=False)
		self._run()
		self.assertEqual(self.sub.status, 'expired')

	def test_a_free_or_promo_plan_is_not_renewed(self):
		# A KES 0 hotspot promo voucher: "the balance covers KES 0" is always true.
		from decimal import Decimal
		from apps.billing.models import Transaction
		BillingPlan.objects.filter(pk=self.plan.pk).update(price=Decimal('0'), is_promo=True)
		self.customer.account_balance = Decimal('0')
		self.customer.save()
		self._run()
		self.assertEqual(self.sub.status, 'expired')
		self.assertFalse(Transaction.objects.exists())

	def test_a_promo_plan_with_a_price_is_not_renewed_either(self):
		BillingPlan.objects.filter(pk=self.plan.pk).update(is_promo=True)
		self._run()
		self.assertEqual(self.sub.status, 'expired')


class PppoeMidnightExpiryTests(TestCase):
	"""PPPoE periods end at 23:59:59 Nairobi time; hotspot keeps exact times."""

	def setUp(self):
		for target in ('apps.billing.signals.sync_plan_to_routers.delay',
					   'apps.billing.signals.network_automation.activate_customer',
					   'apps.customers.signals.network_automation.activate_customer'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		self.pppoe = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10,
												upload_speed=10, price='2500.00', mikrotik_profile='home10',
												duration_value=30, duration_unit='days')
		self.hotspot = BillingPlan.objects.create(name='1 hour', service_type='hotspot', download_speed=5,
												  upload_speed=5, price='20.00', mikrotik_profile='h1',
												  duration_value=1, duration_unit='hours')
		self.customer = Customer.objects.create(username='kim', service_type='pppoe')

	def local(self, dt):
		return timezone.localtime(dt)

	def test_new_pppoe_subscription_ends_at_midnight_of_its_last_day(self):
		from apps.billing.services import apply_subscription
		paid_at = timezone.make_aware(timezone.datetime(2026, 12, 13, 10, 15))
		with patch('apps.billing.services.timezone.now', return_value=paid_at):
			sub, _ = apply_subscription(self.customer, self.pppoe)
		end = self.local(sub.expiry_date)
		self.assertEqual((end.date().isoformat(), end.hour, end.minute, end.second), ('2027-01-12', 23, 59, 59))

	def test_renewal_extends_from_the_old_midnight(self):
		from apps.billing.services import apply_subscription
		sub, _ = apply_subscription(self.customer, self.pppoe)
		first = sub.expiry_date
		sub, _ = apply_subscription(self.customer, self.pppoe)
		self.assertEqual(sub.expiry_date - first, timedelta(days=30))
		self.assertEqual((self.local(sub.expiry_date).hour, self.local(sub.expiry_date).minute), (23, 59))

	def test_hotspot_keeps_its_exact_duration(self):
		now = timezone.now()
		self.assertEqual(self.hotspot.expiry_from(now), now + timedelta(hours=1))


class FreeTrialTests(TestCase):
	MAC = 'aa-bb-cc-dd-ee-0f'

	def setUp(self):
		from apps.billing.models import FreeTrialSettings
		for target in ('apps.billing.signals.sync_plan_to_routers.delay',
					   'apps.billing.signals.network_automation.activate_customer',
					   'apps.customers.signals.network_automation.activate_customer'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		self.plan = BillingPlan.objects.create(name='Trial speed', service_type='hotspot', download_speed=2,
											   upload_speed=2, price='20.00', mikrotik_profile='trial',
											   duration_value=1, duration_unit='hours')
		FreeTrialSettings.objects.update_or_create(pk=1, defaults={'enabled': True, 'minutes': 15,
																   'every_days': 1, 'plan': self.plan})
		self.client = APIClient()

	def claim(self, mac=None, phone='0712345678'):
		return self.client.post('/api/billing/free-trial/', {'mac': mac or self.MAC, 'phone_number': phone},
								format='json')

	def test_trial_gives_the_configured_minutes_once_per_window(self):
		from apps.billing.models import Subscription
		res = self.claim()
		self.assertEqual(res.status_code, 200, res.data)
		sub = Subscription.objects.get()
		self.assertTrue(sub.is_trial)
		self.assertEqual(sub.customer.username, '0712345678_EE0F')
		self.assertAlmostEqual((sub.expiry_date - timezone.now()).total_seconds(), 15 * 60, delta=5)
		# Same device with another phone, or same phone on another device: refused.
		Subscription.objects.update(expiry_date=timezone.now() - timedelta(minutes=1), status='expired')
		self.assertEqual(self.claim(phone='0799000000').status_code, 400)
		res = self.claim(mac='11:22:33:44:55:66')
		self.assertEqual(res.status_code, 400)
		self.assertIn('next one is available', res.data['error'])

	def test_available_again_after_the_window(self):
		from apps.billing.models import FreeTrialUse, Subscription
		self.assertEqual(self.claim().status_code, 200)
		Subscription.objects.update(expiry_date=timezone.now() - timedelta(minutes=1), status='expired')
		FreeTrialUse.objects.update(created_at=timezone.now() - timedelta(days=1, minutes=1))
		self.assertEqual(self.claim().status_code, 200)

	def test_once_ever_when_every_days_is_zero(self):
		from apps.billing.models import FreeTrialSettings, FreeTrialUse, Subscription
		FreeTrialSettings.objects.filter(pk=1).update(every_days=0)
		self.assertEqual(self.claim().status_code, 200)
		Subscription.objects.update(expiry_date=timezone.now() - timedelta(minutes=1), status='expired')
		FreeTrialUse.objects.update(created_at=timezone.now() - timedelta(days=400))
		res = self.claim()
		self.assertEqual(res.status_code, 400)
		self.assertIn('already used', res.data['error'])

	def test_disabled_trial_is_refused(self):
		from apps.billing.models import FreeTrialSettings
		FreeTrialSettings.objects.filter(pk=1).update(enabled=False)
		self.assertFalse(self.client.get('/api/billing/free-trial/').data['enabled'])
		self.assertEqual(self.claim().status_code, 400)

	def test_buying_during_a_trial_converts_it_without_credit(self):
		from decimal import Decimal
		from apps.billing.models import Subscription
		from apps.billing.services import apply_subscription
		self.claim()
		trial = Subscription.objects.get()
		paid = BillingPlan.objects.create(name='Day', service_type='hotspot', download_speed=5, upload_speed=5,
										  price='50.00', mikrotik_profile='day', duration_value=1, duration_unit='days')
		sub, credited = apply_subscription(trial.customer, paid)
		self.assertEqual((sub.pk, sub.plan_id, sub.is_trial, credited), (trial.pk, paid.pk, False, Decimal('0')))

	def test_uses_list_shows_who_and_whether_they_bought(self):
		from decimal import Decimal
		from apps.billing.models import Transaction
		self.claim()
		self.claim(mac='11:22:33:44:55:66', phone='0799000000')
		buyer = Customer.objects.get(username='0712345678_EE0F')
		Transaction.objects.create(customer=buyer, transaction_id='RCPT1', amount=Decimal('20'),
								   payment_method='mpesa', status='completed')
		self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))
		res = self.client.get('/api/billing/free-trial/uses/')
		self.assertEqual(res.status_code, 200, res.data)
		self.assertEqual((res.data['count'], res.data['bought_after']), (2, 1))
		by_phone = {r['phone_number']: r['bought_after'] for r in res.data['results']}
		self.assertEqual(by_phone, {'0712345678': True, '0799000000': False})
		self.assertEqual(self.client.get('/api/billing/free-trial/uses/', {'search': '0799'}).data['count'], 1)

	def test_settings_api(self):
		admin = Customer.objects.create(username='boss', is_staff=True, is_superuser=True)
		self.client.force_authenticate(admin)
		res = self.client.patch('/api/billing/free-trial/settings/', {'minutes': 20, 'every_days': 7}, format='json')
		self.assertEqual(res.status_code, 200, res.data)
		self.assertEqual((res.data['minutes'], res.data['every_days']), (20, 7))
		res = self.client.patch('/api/billing/free-trial/settings/', {'plan': None}, format='json')
		self.assertEqual(res.status_code, 400)  # can't stay enabled without a plan


class CompensateTests(TestCase):
	def setUp(self):
		from apps.billing.models import Subscription
		for target in ('apps.billing.signals.sync_plan_to_routers.delay',
					   'apps.billing.signals.network_automation.activate_customer',
					   'apps.customers.signals.network_automation.activate_customer'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		self.plan = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10,
											   upload_speed=10, price='2500.00', mikrotik_profile='home10')
		now = timezone.now()
		self.running = Customer.objects.create(username='running', service_type='pppoe')
		self.recent = Customer.objects.create(username='recent', service_type='pppoe')
		self.old = Customer.objects.create(username='old', service_type='pppoe')
		self.s_running = Subscription.objects.create(customer=self.running, plan=self.plan, status='active',
													 expiry_date=now + timedelta(days=5))
		self.s_recent = Subscription.objects.create(customer=self.recent, plan=self.plan, status='expired',
													expiry_date=now - timedelta(days=1))
		self.s_old = Subscription.objects.create(customer=self.old, plan=self.plan, status='expired',
												 expiry_date=now - timedelta(days=30))
		self.client = APIClient()
		self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, role='admin'))

	def compensate(self, **body):
		with patch('apps.notifications.tasks.send_customer_account_notice.delay') as notice, \
			 patch('apps.notifications.tasks.send_staff_alert.delay'), \
			 self.captureOnCommitCallbacks(execute=True):
			res = self.client.post('/api/customers/subscribers/compensate/', body, format='json')
		return res, notice

	def test_all_customers(self):
		before = self.s_running.expiry_date
		res, notice = self.compensate(days=3, all=True, reason='Fibre cut')
		self.assertEqual(res.status_code, 200, res.data)
		self.assertEqual((res.data['extended'], res.data['reactivated'], res.data['skipped']), (1, 1, 1))
		for s in (self.s_running, self.s_recent, self.s_old):
			s.refresh_from_db()
		self.assertEqual(self.s_running.expiry_date - before, timedelta(days=3))
		self.assertEqual(self.s_recent.status, 'active')
		self.assertEqual(self.s_old.status, 'expired')
		self.assertEqual(notice.call_count, 2)

	def test_only_ticked_customers_and_no_notice(self):
		before = self.s_running.expiry_date
		res, notice = self.compensate(days=2, customer_ids=[self.recent.id], notify=False)
		self.assertEqual(res.data['reactivated'], 1)
		self.s_running.refresh_from_db()
		self.assertEqual(self.s_running.expiry_date, before)
		self.assertFalse(notice.called)

	def test_admin_only_and_validated(self):
		self.client.force_authenticate(Customer.objects.create(username='sam', is_staff=True, role='sales'))
		self.assertEqual(self.compensate(days=2, all=True)[0].status_code, 403)
		self.client.force_authenticate(Customer.objects.create(username='b2', is_staff=True, role='admin'))
		self.assertEqual(self.compensate(days=0, all=True)[0].status_code, 400)
		self.assertEqual(self.compensate(days=2)[0].status_code, 400)
