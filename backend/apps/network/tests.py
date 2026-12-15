from datetime import timedelta
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing.models import BillingPlan, Subscription, UsageRecord
from apps.customers.models import Customer
from apps.network.services.mikrotik_service import MikroTikService
from apps.network.tasks import (
	collect_usage_statistics, enforce_subscription_data_limits, enforce_subscription_fup,
	update_usage_record,
)


class StaticPlanSyncTests(TestCase):
	def test_plan_speed_is_pushed_to_active_static_customers_only(self):
		from apps.network.services.network_automation import network_automation
		with patch('apps.billing.signals.sync_plan_to_routers.delay'), \
			 patch('apps.billing.signals.network_automation.activate_customer'):
			plan = BillingPlan.objects.create(
				name='Static 20', service_type='static', download_speed=20,
				upload_speed=8, price='50.00', mikrotik_profile='static-20',
			)
			active = Customer.objects.create(username='static-active', service_type='static', static_ip_address='10.9.0.5')
			expired = Customer.objects.create(username='static-expired', service_type='static', static_ip_address='10.9.0.6')
			Subscription.objects.create(customer=active, plan=plan, expiry_date=timezone.now() + timedelta(days=5))
			Subscription.objects.create(customer=expired, plan=plan, status='expired', expiry_date=timezone.now() - timedelta(days=1))

		mikrotik = MagicMock()
		mikrotik.add_simple_queue.return_value = {'success': True}
		mikrotik.add_ip_binding_bypass.return_value = {'success': True}
		result = network_automation.sync_static_plan(plan, MagicMock(), mikrotik)

		self.assertEqual(result, {'success': ['static-active'], 'failed': []})
		mikrotik.add_simple_queue.assert_called_once_with(
			name='static-active', target='10.9.0.5/32', max_limit='8M/20M', comment='ISP Billing - Static 20',
		)
		mikrotik.add_ip_binding_bypass.assert_called_once_with('10.9.0.5', comment='static-static-active')


class StaticOnlineDetectionTests(TestCase):
	def test_only_live_addresses_are_online(self):
		resources = {
			'/ip/hotspot/host': MagicMock(**{'get.return_value': [
				{'address': '10.9.0.5', 'mac-address': 'AA:BB:CC:00:00:05', 'uptime': '1h', 'idle-time': '3s'},
				{'address': '10.9.0.6', 'mac-address': 'AA:BB:CC:00:00:06', 'uptime': '2h', 'idle-time': '4m10s'},
			]}),
			'/ip/arp': MagicMock(**{'get.return_value': [
				{'address': '10.9.0.9', 'mac-address': 'AA:BB:CC:00:00:09', 'complete': 'true', 'status': 'reachable'},
				{'address': '10.9.0.10', 'mac-address': 'AA:BB:CC:00:00:10', 'complete': 'true', 'status': 'stale'},
				{'address': '10.9.0.11', 'mac-address': 'AA:BB:CC:00:00:11', 'complete': 'true', 'dynamic': 'false'},
			]}),
			'/queue/simple': MagicMock(**{'get.return_value': [
				{'name': 'online-by-host', 'bytes': '1000/2000', 'rate': '0/0'},
				{'name': 'idle-host', 'bytes': '50/60', 'rate': '0/0'},
				{'name': 'stale-arp', 'bytes': '5/5', 'rate': '0/0'},
				{'name': 'static-arp-busy', 'bytes': '7/8', 'rate': '1200/56000'},
				{'name': 'unseen', 'bytes': '300/400', 'rate': '0/0'},
			]}),
		}
		api = MagicMock()
		api.get_resource.side_effect = lambda path: resources[path]
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		targets = [
			{'username': 'online-by-host', 'ip': '10.9.0.5'},
			{'username': 'idle-host', 'ip': '10.9.0.6'},
			{'username': 'online-by-arp', 'ip': '10.9.0.9'},
			{'username': 'stale-arp', 'ip': '10.9.0.10'},
			{'username': 'static-arp-busy', 'ip': '10.9.0.11'},
			{'username': 'unseen', 'ip': '10.9.0.12'},
			{'username': 'no-queue-offline', 'ip': '10.9.0.7'},
		]

		with patch.object(service, '_get_connection', return_value=connection):
			result = service.get_static_sessions(targets)

		self.assertTrue(result['success'])
		by_user = {s['username']: s for s in result['sessions']}
		# Every queue is reported so its counters keep being tracked offline.
		self.assertNotIn('no-queue-offline', by_user)
		online = {u for u, s in by_user.items() if s['online']}
		self.assertEqual(online, {'online-by-host', 'online-by-arp', 'static-arp-busy'})
		self.assertEqual(by_user['online-by-host']['service_type'], 'static')
		self.assertEqual((by_user['online-by-host']['upload_bytes'], by_user['online-by-host']['download_bytes']), (1000, 2000))
		self.assertEqual((by_user['unseen']['upload_bytes'], by_user['unseen']['download_bytes']), (300, 400))
		self.assertEqual(by_user['online-by-arp']['mac_address'], 'AA:BB:CC:00:00:09')


class StaticUsageAccountingTests(TestCase):
	def _poll(self, sessions):
		from apps.network.models import Router
		router = Router.objects.first()
		mikrotik = MagicMock()
		mikrotik.get_active_sessions.return_value = {'success': True, 'sessions': []}
		mikrotik.get_static_sessions.return_value = {'success': True, 'sessions': sessions}
		with patch('apps.network.tasks.MikroTikService', return_value=mikrotik), \
			 patch('apps.network.tasks._static_targets_for_router', return_value=[{'username': 'static-u', 'ip': '10.9.0.5'}]):
			from apps.network.tasks import _collect_usage_once
			_collect_usage_once()
		return router

	def _session(self, up, down, online):
		return {
			'service_type': 'static', 'session_id': 'static-static-u', 'username': 'static-u',
			'address': '10.9.0.5', 'mac_address': None, 'uptime': None,
			'upload_bytes': up, 'download_bytes': down, 'online': online,
		}

	def test_going_offline_does_not_recount_lifetime_queue_bytes(self):
		from apps.network.models import ActiveSession, Router
		Router.objects.create(name='r1', ip_address='10.0.0.1', username='u', password='p')
		with patch('apps.billing.signals.sync_plan_to_routers.delay'), \
			 patch('apps.billing.signals.network_automation.activate_customer'):
			plan = BillingPlan.objects.create(
				name='Static 10', service_type='static', download_speed=10,
				upload_speed=5, price='50.00', mikrotik_profile='static-10',
			)
			customer = Customer.objects.create(username='static-u', service_type='static', static_ip_address='10.9.0.5')
			subscription = Subscription.objects.create(customer=customer, plan=plan, expiry_date=timezone.now() + timedelta(days=5))

		self._poll([self._session(1_000_000, 9_000_000, True)])   # first sight: baseline only
		self._poll([self._session(1_000_100, 9_000_200, True)])   # +100/+200
		self.assertTrue(ActiveSession.objects.filter(username='static-u').exists())
		self._poll([self._session(1_000_100, 9_000_200, False)])  # idle, not live
		self.assertFalse(ActiveSession.objects.filter(username='static-u').exists())
		self._poll([self._session(1_000_150, 9_000_250, True)])   # back: +50/+50 only

		usage = UsageRecord.objects.filter(subscription=subscription)
		self.assertEqual(sum(r.upload_bytes for r in usage), 150)
		self.assertEqual(sum(r.download_bytes for r in usage), 250)
		self.assertTrue(ActiveSession.objects.filter(username='static-u').exists())


class HotspotSessionRefreshTests(TestCase):
	def test_rate_pair_parsing(self):
		parse = MikroTikService._parse_rate_pair
		self.assertEqual(parse('5M/10M'), (5_000_000, 10_000_000))
		self.assertEqual(parse('5000000/10000000'), (5_000_000, 10_000_000))
		self.assertEqual(parse('512k/1M 2M/2M'), (512_000, 1_000_000))
		self.assertIsNone(parse(None))
		self.assertIsNone(parse('garbage'))

	def test_only_sessions_with_stale_queue_are_disconnected(self):
		resources = {
			'/ip/hotspot/user/profile': MagicMock(**{'get.return_value': [{'name': 'fast', 'rate-limit': '60M/60M'}]}),
			'/ip/hotspot/user': MagicMock(**{'get.return_value': [
				{'id': '*1', 'name': 'stale', 'profile': 'fast'},
				{'id': '*2', 'name': 'fresh', 'profile': 'fast'},
			]}),
			'/queue/simple': MagicMock(**{'get.return_value': [
				{'name': '<hotspot-stale>', 'max-limit': '10000000/10000000'},
				{'name': '<hotspot-fresh>', 'max-limit': '60000000/60000000'},
			]}),
			'/ip/hotspot/active': MagicMock(**{'get.return_value': [
				{'id': '*a', 'user': 'stale'}, {'id': '*b', 'user': 'fresh'},
			]}),
		}
		api = MagicMock()
		api.get_resource.side_effect = lambda path: resources[path]
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')

		with patch.object(service, '_get_connection', return_value=connection):
			result = service.refresh_hotspot_sessions()

		self.assertEqual(result, {'success': True, 'refreshed': ['stale']})
		resources['/ip/hotspot/active'].remove.assert_called_once_with(id='*a')


class PppoeSpeedRefreshTests(TestCase):
	def test_throttled_sessions_pick_up_a_changed_fup_speed(self):
		# FUP speed edited 3M -> 5M: the throttled session's queue still
		# runs at 3M and is dropped; the one already at the right speed, and
		# another plan's customer whose queue differs, are left alone.
		resources = {
			'/ppp/profile': MagicMock(**{'get.return_value': [
				{'name': 'home10', 'rate-limit': '10M/10M'},
				{'name': 'home10-fup', 'rate-limit': '5M/5M'},
				{'name': 'other', 'rate-limit': '20M/20M'},
			]}),
			'/ppp/secret': MagicMock(**{'get.return_value': [
				{'id': '*1', 'name': 'throttled', 'profile': 'home10-fup'},
				{'id': '*2', 'name': 'normal', 'profile': 'home10'},
				{'id': '*3', 'name': 'elsewhere', 'profile': 'other'},
			]}),
			'/queue/simple': MagicMock(**{'get.return_value': [
				{'name': '<pppoe-throttled>', 'max-limit': '3000000/3000000'},
				{'name': '<pppoe-normal>', 'max-limit': '10000000/10000000'},
				{'name': '<pppoe-elsewhere>', 'max-limit': '1000000/1000000'},
			]}),
			'/ppp/active': MagicMock(**{'get.return_value': [
				{'id': '*a', 'name': 'throttled'}, {'id': '*b', 'name': 'normal'}, {'id': '*c', 'name': 'elsewhere'},
			]}),
		}
		api = MagicMock()
		api.get_resource.side_effect = lambda path: resources[path]
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')

		with patch.object(service, '_get_connection', return_value=connection):
			result = service.refresh_pppoe_sessions(['home10', 'home10-fup', 'home10-dfup'])

		self.assertEqual(result, {'success': True, 'refreshed': ['throttled']})
		resources['/ppp/active'].remove.assert_called_once_with(id='*a')


class SharedMacUsageTests(TestCase):
	def test_usage_goes_to_customer_with_active_subscription(self):
		with patch('apps.billing.signals.sync_plan_to_routers.delay'), \
			 patch('apps.billing.signals.network_automation.activate_customer'):
			mac = '72:A3:CB:88:E0:03'
			payer = Customer.objects.create(username='payer_E003')
			Customer.objects.create(username='OLDVOUCHER')
			# Legacy rows predate MAC ownership, so set the duplicate without save().
			Customer.objects.update(hotspot_mac_address=mac)
			plan = BillingPlan.objects.create(
				name='Shared MAC plan', service_type='hotspot', download_speed=10,
				upload_speed=5, price='10.00', mikrotik_profile='shared-mac',
			)
			subscription = Subscription.objects.create(
				customer=payer, plan=plan, expiry_date=timezone.now() + timedelta(days=1),
			)

			recorded = update_usage_record(mac, 100, 200, mac, '10.5.50.248')

		self.assertTrue(recorded)
		self.assertEqual(UsageRecord.objects.filter(subscription=subscription).count(), 1)


class UsagePollingOrderTests(TestCase):
	def test_enforcement_runs_right_after_collection(self):
		calls = []
		with patch('redis.from_url', side_effect=RuntimeError('no redis')), \
			 patch('apps.network.tasks._collect_usage_once', side_effect=lambda: calls.append('collect')), \
			 patch('apps.network.tasks.enforce_subscription_data_limits', side_effect=lambda: calls.append('cap')), \
			 patch('apps.network.tasks.enforce_subscription_fup', side_effect=lambda: calls.append('fup')):
			collect_usage_statistics()

		self.assertEqual(calls, ['collect', 'cap', 'fup'])


class DataLimitEnforcementTests(TestCase):
	def setUp(self):
		patcher = patch('apps.billing.signals.sync_plan_to_routers.delay')
		self.addCleanup(patcher.stop)
		patcher.start()
		self.activate_patcher = patch('apps.billing.signals.network_automation.activate_customer')
		self.addCleanup(self.activate_patcher.stop)
		self.activate_patcher.start()
		suspend_patcher = patch(
			'apps.billing.signals.network_automation.suspend_customer',
			return_value={'success': True},
		)
		self.addCleanup(suspend_patcher.stop)
		self.suspend_mock = suspend_patcher.start()

		self.customer = Customer.objects.create(username='data-cap-customer')
		self.plan = BillingPlan.objects.create(
			name='1 GB test',
			service_type='hotspot',
			download_speed=10,
			upload_speed=5,
			price='100.00',
			data_limit_gb=1,
			mikrotik_profile='test-profile',
		)
		self.subscription = Subscription.objects.create(
			customer=self.customer,
			plan=self.plan,
			expiry_date=timezone.now() + timedelta(days=1),
		)

	def add_usage(self, upload_bytes, download_bytes):
		UsageRecord.objects.create(
			customer=self.customer,
			subscription=self.subscription,
			upload_bytes=upload_bytes,
			download_bytes=download_bytes,
			start_time=timezone.now(),
		)

	def test_expires_when_combined_upload_and_download_reach_limit(self):
		self.add_usage(600 * 1024 ** 2, 424 * 1024 ** 2)

		self.assertEqual(enforce_subscription_data_limits(), 1)

		self.subscription.refresh_from_db()
		self.assertEqual(self.subscription.status, 'expired')
		self.suspend_mock.assert_called_once_with(self.customer, portal=True)

	def test_keeps_subscription_active_below_combined_limit(self):
		self.add_usage(600 * 1024 ** 2, 423 * 1024 ** 2)

		self.assertEqual(enforce_subscription_data_limits(), 0)

		self.subscription.refresh_from_db()
		self.assertEqual(self.subscription.status, 'active')
		self.suspend_mock.assert_not_called()

	def test_half_gigabyte_data_limit_is_enforced(self):
		self.plan.data_limit_gb = '0.500'
		self.plan.save(update_fields=['data_limit_gb'])
		self.add_usage(256 * 1024 ** 2, 256 * 1024 ** 2)

		self.assertEqual(enforce_subscription_data_limits(), 1)

		self.subscription.refresh_from_db()
		self.assertEqual(self.subscription.status, 'expired')


class FupEnforcementTests(TestCase):
	def setUp(self):
		patcher = patch('apps.billing.signals.sync_plan_to_routers.delay')
		self.addCleanup(patcher.stop)
		patcher.start()
		activate_patcher = patch('apps.billing.signals.network_automation.activate_customer')
		self.addCleanup(activate_patcher.stop)
		activate_patcher.start()
		self.apply_fup = patch(
			'apps.network.tasks.network_automation.apply_customer_fup',
			return_value={'success': True},
		)
		self.addCleanup(self.apply_fup.stop)
		self.apply_fup_mock = self.apply_fup.start()
		self.customer = Customer.objects.create(username='fup-customer')
		self.plan = BillingPlan.objects.create(
			name='FUP test',
			service_type='hotspot',
			download_speed=10,
			upload_speed=5,
			price='100.00',
			mikrotik_profile='fup-test',
			fup_limit_gb=1,
			fup_download_speed=3,
			fup_upload_speed=1,
		)
		self.subscription = Subscription.objects.create(
			customer=self.customer,
			plan=self.plan,
			expiry_date=timezone.now() + timedelta(days=1),
		)

	def add_usage(self, upload_bytes, download_bytes):
		UsageRecord.objects.create(
			customer=self.customer,
			subscription=self.subscription,
			upload_bytes=upload_bytes,
			download_bytes=download_bytes,
			start_time=timezone.now(),
		)

	def test_applies_fup_when_combined_usage_reaches_threshold(self):
		self.add_usage(600 * 1024 ** 2, 424 * 1024 ** 2)

		self.assertEqual(enforce_subscription_fup(), 1)

		self.subscription.refresh_from_db()
		self.assertTrue(self.subscription.fup_applied)
		self.apply_fup_mock.assert_called_once_with(self.customer, self.plan)

	def test_does_not_apply_fup_below_threshold(self):
		self.add_usage(600 * 1024 ** 2, 423 * 1024 ** 2)

		self.assertEqual(enforce_subscription_fup(), 0)

		self.subscription.refresh_from_db()
		self.assertFalse(self.subscription.fup_applied)
		self.apply_fup_mock.assert_not_called()

	def test_router_failure_leaves_fup_eligible_for_retry(self):
		self.add_usage(1024 ** 3, 0)
		self.apply_fup_mock.return_value = {'success': False, 'error': 'router unavailable'}

		self.assertEqual(enforce_subscription_fup(), 0)

		self.subscription.refresh_from_db()
		self.assertFalse(self.subscription.fup_applied)


class PppoeSecretUpsertTests(TestCase):
	def _service(self, existing):
		secrets = MagicMock(**{'get.return_value': existing})
		api = MagicMock()
		api.get_resource.return_value = secrets
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		return service, connection, secrets

	def test_existing_secret_is_overwritten_not_duplicated(self):
		service, connection, secrets = self._service([{'id': '*7', 'name': 'Cyrus', 'password': 'old'}])
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.add_pppoe_secret('Cyrus', 'Cyrus1234', 'Home 5 Mbps')
		self.assertTrue(result['success'])
		secrets.add.assert_not_called()
		secrets.set.assert_called_once_with(
			id='*7', disabled='no', password='Cyrus1234', profile='Home 5 Mbps', service='any',
		)

	def test_missing_secret_is_added(self):
		service, connection, secrets = self._service([{}])  # RouterOS "ghost" empty reply
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.add_pppoe_secret('NewUser', 'pw1234', 'Home 5 Mbps')
		self.assertTrue(result['success'])
		secrets.set.assert_not_called()
		secrets.add.assert_called_once_with(name='NewUser', password='pw1234', profile='Home 5 Mbps', service='any')


class PppoeSecretAdminSyncTests(TestCase):
	def setUp(self):
		from apps.network.models import PPPoESecret, Router
		self.router = Router.objects.create(name='r1', ip_address='10.0.0.1', username='u', password='p')
		self.customer = Customer.objects.create(
			username='cyrus', service_type='pppoe', pppoe_username='Cyrus', pppoe_password='old1234',
		)
		self.secret = PPPoESecret.objects.create(
			customer=self.customer, router=self.router, username='Cyrus', password='old1234', profile='Home 5 Mbps',
		)

	def test_push_renames_existing_secret_and_kicks_session(self):
		from apps.network.services.network_automation import network_automation
		mikrotik = MagicMock()
		mikrotik.update_pppoe_secret.return_value = {'success': True}
		self.secret.username, self.secret.password = 'CyrusK', 'new1234'
		with patch('apps.network.services.network_automation.MikroTikService', return_value=mikrotik):
			result = network_automation.push_pppoe_secret(self.secret, previous_username='Cyrus')
		self.assertTrue(result['success'])
		mikrotik.update_pppoe_secret.assert_called_once_with(
			'Cyrus', name='CyrusK', password='new1234', profile='Home 5 Mbps', disabled='no',
		)
		mikrotik.disconnect_pppoe_session.assert_called_once_with('Cyrus')
		mikrotik.add_pppoe_secret.assert_not_called()

	def test_push_recreates_secret_missing_on_router(self):
		from apps.network.services.network_automation import network_automation
		mikrotik = MagicMock()
		mikrotik.update_pppoe_secret.return_value = {'success': False, 'error': 'Secret not found'}
		mikrotik.add_pppoe_secret.return_value = {'success': True}
		with patch('apps.network.services.network_automation.MikroTikService', return_value=mikrotik):
			result = network_automation.push_pppoe_secret(self.secret)
		self.assertTrue(result['success'])
		mikrotik.add_pppoe_secret.assert_called_once_with('Cyrus', 'old1234', 'Home 5 Mbps')

	def test_admin_edit_updates_customer_and_router(self):
		from django.contrib.admin.sites import AdminSite
		from apps.network.admin import PPPoESecretAdmin
		from apps.network.models import PPPoESecret
		model_admin = PPPoESecretAdmin(PPPoESecret, AdminSite())
		self.secret.password = 'new1234'
		form = MagicMock(changed_data=['password'])
		with patch('apps.network.admin.network_automation.push_pppoe_secret', return_value={'success': True}) as push, \
			 patch.object(model_admin, 'message_user'):
			model_admin.save_model(MagicMock(), self.secret, form, change=True)
		push.assert_called_once()
		self.customer.refresh_from_db()
		self.assertEqual(self.customer.pppoe_password, 'new1234')


class ManagementVlanPlanTests(TestCase):
	PREFIX = 'ISP Billing - Radio Mgmt'

	def _layout(self, **extra):
		layout = {
			'interfaces': ['ether1', 'ether2', 'ether3', 'ether4', 'ether5', 'hotspot_bridge'],
			'addresses': [
				{'address': '192.168.56.20/24', 'interface': 'ether1', 'dynamic': True},
				{'address': '10.5.50.1/24', 'interface': 'hotspot_bridge', 'dynamic': False},
				{'address': '10.5.70.1/24', 'interface': 'hotspot_bridge', 'dynamic': False},
				{'address': '10.5.60.1/32', 'interface': '<pppoe-cyrus>', 'dynamic': True},
			],
			'pools': [
				{'name': 'hotspot_pool', 'ranges': '10.5.50.2-10.5.50.254'},
				{'name': 'pppoe_pool', 'ranges': '10.5.60.2-10.5.60.254'},
			],
			'vlans': [],
		}
		for key, value in extra.items():
			layout[key] = layout[key] + value
		return layout

	def _plan(self, layout):
		from apps.network.services.network_automation import plan_management_vlan
		return plan_management_vlan(layout, 'ether1', 'hotspot_bridge', self.PREFIX, 90)

	def test_picks_free_subnet_next_to_customer_subnets(self):
		plan = self._plan(self._layout())
		self.assertEqual(plan['vlan_id'], 90)
		self.assertEqual(plan['vlan_name'], 'mgmt-vlan90')
		self.assertEqual(plan['subnet'], '10.5.90.0/24')
		self.assertEqual(plan['gateway'], '10.5.90.1/24')
		self.assertEqual(plan['pool_range'], '10.5.90.100-10.5.90.200')
		self.assertEqual(plan['lan_subnet'], '192.168.56.0/24')
		self.assertEqual(plan['wan_ip'], '192.168.56.20')
		self.assertEqual(plan['blocked'], ['10.5.50.0/24', '10.5.60.0/24', '10.5.70.0/24'])
		self.assertFalse(plan['reused'])

	def test_teleport_subnet_is_allowed_alongside_lan(self):
		from apps.network.services.network_automation import plan_management_vlan
		plan = plan_management_vlan(self._layout(), 'ether1', 'hotspot_bridge', self.PREFIX, 90,
									extra_allowed=['192.168.2.0/24'])
		self.assertEqual(plan['allowed'], ['192.168.56.0/24', '192.168.2.0/24'])
		self.assertEqual(plan['subnet'], '10.5.90.0/24')
		with self.assertRaisesRegex(ValueError, 'MIKROTIK_MGMT_VLAN_ALLOWED_SUBNETS'):
			plan_management_vlan(self._layout(), 'ether1', 'hotspot_bridge', self.PREFIX, 90, extra_allowed=['nonsense'])

	def test_skips_vlan_id_and_subnet_already_in_use(self):
		plan = self._plan(self._layout(
			pools=[{'name': 'guests', 'ranges': '10.5.90.10-10.5.90.50'}],
			vlans=[{'name': 'cctv', 'vlan_id': '90', 'interface': 'ether5', 'comment': ''}],
		))
		self.assertEqual(plan['vlan_id'], 91)
		self.assertEqual(plan['subnet'], '10.5.91.0/24')

	def test_rerun_reuses_existing_management_vlan(self):
		plan = self._plan(self._layout(
			addresses=[{'address': '10.5.95.1/24', 'interface': 'mgmt-vlan93', 'dynamic': False}],
			pools=[{'name': 'isp-mgmt-pool', 'ranges': '10.5.95.100-10.5.95.200'}],
			vlans=[{'name': 'mgmt-vlan93', 'vlan_id': '93', 'interface': 'hotspot_bridge', 'comment': f'{self.PREFIX} (VLAN)'}],
		))
		self.assertTrue(plan['reused'])
		self.assertEqual((plan['vlan_id'], plan['vlan_name'], plan['subnet']), (93, 'mgmt-vlan93', '10.5.95.0/24'))
		self.assertNotIn('10.5.95.0/24', plan['blocked'])

	def test_each_router_gets_its_own_subnet(self):
		from apps.network.services.network_automation import plan_management_vlan
		plan = plan_management_vlan(self._layout(), 'ether1', 'hotspot_bridge', self.PREFIX, 90,
									taken_elsewhere=['10.5.90.0/24', '10.5.91.0/24'])
		self.assertEqual(plan['subnet'], '10.5.92.0/24')
		self.assertIsNone(plan['moved_from'])

	def test_rerun_keeps_its_subnet_unless_another_router_holds_it(self):
		from apps.network.services.network_automation import plan_management_vlan
		layout = self._layout(
			addresses=[{'address': '10.5.90.1/24', 'interface': 'mgmt-vlan90', 'dynamic': False}],
			vlans=[{'name': 'mgmt-vlan90', 'vlan_id': '90', 'interface': 'hotspot_bridge', 'comment': f'{self.PREFIX} (VLAN)'}],
		)
		kept = plan_management_vlan(layout, 'ether1', 'hotspot_bridge', self.PREFIX, 90, taken_elsewhere=['10.5.91.0/24'])
		self.assertEqual((kept['subnet'], kept['moved_from']), ('10.5.90.0/24', None))
		moved = plan_management_vlan(layout, 'ether1', 'hotspot_bridge', self.PREFIX, 90, taken_elsewhere=['10.5.90.0/24'])
		self.assertEqual((moved['subnet'], moved['moved_from']), ('10.5.91.0/24', '10.5.90.0/24'))

	def test_enable_records_the_subnet_and_avoids_other_routers(self):
		from apps.network.models import Router
		from apps.network.services.network_automation import network_automation
		Router.objects.create(name='Site A', ip_address='10.0.0.1', username='u', password='p',
							  mgmt_vlan_subnet='10.5.90.0/24')
		b = Router.objects.create(name='Site B', ip_address='10.0.0.2', username='u', password='p')
		with patch.object(network_automation, 'snapshot_router', return_value={'success': True}), \
			 patch('apps.network.services.network_automation.MikroTikService') as mt:
			mt.return_value.read_network_layout.return_value = {'success': True, 'layout': self._layout()}
			mt.return_value.apply_management_vlan.return_value = {'success': True, 'report': []}
			result = network_automation.enable_management_vlan(b)
			self.assertEqual(result['plan']['subnet'], '10.5.91.0/24')
			b.refresh_from_db()
			self.assertEqual(b.mgmt_vlan_subnet, '10.5.91.0/24')
			mt.return_value.remove_management_vlan.return_value = {'success': True, 'removed_count': 9}
			network_automation.disable_management_vlan(b)
		b.refresh_from_db()
		self.assertEqual(b.mgmt_vlan_subnet, '')

	def test_hotspot_gateway_on_the_wan_port_is_not_taken_for_the_lan(self):
		# Seen on an x86 router: the hotspot gateway sits on ether1 next to
		# the DHCP uplink. It used to become the "LAN" -- the hotspot range
		# was allowed into the radios and the next hop was 10.5.50.1.
		from apps.network.services.network_automation import plan_management_vlan
		layout = {
			'interfaces': ['ether1', 'hotspot_bridge'],
			'addresses': [
				{'address': '10.5.50.1/23', 'interface': 'ether1', 'dynamic': False},
				{'address': '192.168.58.19/24', 'interface': 'ether1', 'dynamic': True},
			],
			'pools': [{'name': 'hotspot_pool', 'ranges': '10.5.50.2-10.5.51.254'}],
			'vlans': [],
		}
		plan = plan_management_vlan(layout, 'ether1', 'hotspot_bridge', self.PREFIX, 90)
		self.assertEqual(plan['wan_ip'], '192.168.58.19')
		self.assertEqual(plan['allowed'], ['192.168.58.0/24'])
		self.assertIn('10.5.50.0/23', plan['blocked'])

	def test_management_port_is_staff_not_customers(self):
		# ether2's management_bridge (192.168.89.0/24, management_pool) was
		# blocked like a customer pool: a laptop on the management port
		# couldn't reach the radios.
		layout = self._layout(
			addresses=[{'address': '192.168.89.1/24', 'interface': 'management_bridge', 'dynamic': False}],
			pools=[{'name': 'management_pool', 'ranges': '192.168.89.10-192.168.89.254'}],
		)
		layout['interfaces'].append('management_bridge')
		plan = self._plan(layout)
		self.assertNotIn('192.168.89.0/24', plan['blocked'])
		self.assertEqual(plan['port_allowed'], [('management_bridge', '192.168.89.0/24')])
		self.assertNotEqual(plan['subnet'], '192.168.89.0/24')

	def test_errors_without_wan_address_or_bridge(self):
		from apps.network.services.network_automation import plan_management_vlan
		layout = self._layout()
		layout['addresses'] = [a for a in layout['addresses'] if a['interface'] != 'ether1']
		with self.assertRaisesRegex(ValueError, 'ether1 has no IP'):
			self._plan(layout)
		with self.assertRaisesRegex(ValueError, "doesn't exist"):
			plan_management_vlan(self._layout(), 'ether1', 'bridge-missing', self.PREFIX)


class ManagementVlanApplyTests(TestCase):
	def test_drop_rules_end_up_above_lan_accept(self):
		plan = {
			'vlan_id': 90, 'vlan_name': 'mgmt-vlan90', 'bridge': 'hotspot_bridge', 'wan_interface': 'ether1',
			'wan_ip': '192.168.56.20', 'subnet': '10.5.90.0/24', 'gateway': '10.5.90.1/24',
			'pool_range': '10.5.90.100-10.5.90.200', 'lan_subnet': '192.168.56.0/24',
			'allowed': ['192.168.56.0/24', '192.168.2.0/24'], 'blocked': ['10.5.50.0/24'], 'reused': False,
		}
		resources = {}
		filter_rules = []

		def resource(path):
			if path not in resources:
				mock = MagicMock()
				mock.get.return_value = []
				resources[path] = mock
			return resources[path]

		fr = resource('/ip/firewall/filter')
		fr.get.side_effect = lambda **kw: [{'id': r['id'], 'comment': r['comment']} for r in filter_rules]

		def add_rule(**rule):
			rule['id'] = f"*{len(filter_rules)}"
			pos = next((i for i, r in enumerate(filter_rules) if r['id'] == rule.get('place-before')), len(filter_rules))
			filter_rules.insert(pos, rule)
		fr.add.side_effect = add_rule

		api = MagicMock()
		api.get_resource.side_effect = resource
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.apply_management_vlan(plan, 'ISP Billing - Radio Mgmt', dns_servers='8.8.8.8')

		self.assertTrue(result['success'], result)
		order = [r['comment'] for r in filter_rules]
		for allowed in ('192.168.56.0/24', '192.168.2.0/24'):
			self.assertLess(order.index('ISP Billing - Radio Mgmt [10.5.50.0/24] (Block)'),
							order.index(f'ISP Billing - Radio Mgmt [{allowed}] (Access)'))
		teleport = next(r for r in filter_rules if r['comment'] == 'ISP Billing - Radio Mgmt [192.168.2.0/24] (Access)')
		self.assertEqual((teleport['in-interface'], teleport['dst-address']), ('ether1', '10.5.90.0/24'))
		resources['/interface/vlan'].add.assert_called_once_with(
			comment='ISP Billing - Radio Mgmt (VLAN)', name='mgmt-vlan90', **{'vlan-id': '90'},
			interface='hotspot_bridge', disabled='no',
		)


	def test_wireguard_vpn_subnet_gets_its_own_accept(self):
		plan = {
			'vlan_id': 90, 'vlan_name': 'mgmt-vlan90', 'bridge': 'hotspot_bridge', 'wan_interface': 'ether1',
			'wan_ip': '192.168.56.20', 'subnet': '10.5.90.0/24', 'gateway': '10.5.90.1/24',
			'pool_range': '10.5.90.100-10.5.90.200', 'lan_subnet': '192.168.56.0/24',
			'allowed': ['192.168.56.0/24'], 'blocked': ['10.5.50.0/24'], 'reused': False,
		}
		resources, filter_rules = {}, []

		def resource(path):
			if path not in resources:
				mock = MagicMock()
				mock.get.return_value = []
				resources[path] = mock
			return resources[path]
		resource('/interface/wireguard').get.return_value = [{'name': 'hasanet_vpn'}]
		resource('/ip/address').get.return_value = [
			{'interface': 'hasanet_vpn', 'address': '192.168.4.4/24'},
			{'interface': 'ether1', 'address': '192.168.56.20/24'},
		]
		fr = resource('/ip/firewall/filter')
		fr.get.side_effect = lambda **kw: [{'id': r['id'], 'comment': r['comment']} for r in filter_rules]

		def add_rule(**rule):
			rule['id'] = f"*{len(filter_rules)}"
			pos = next((i for i, r in enumerate(filter_rules) if r['id'] == rule.get('place-before')), len(filter_rules))
			filter_rules.insert(pos, rule)
		fr.add.side_effect = add_rule
		api = MagicMock()
		api.get_resource.side_effect = resource
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.apply_management_vlan(plan, 'ISP Billing - Radio Mgmt')

		self.assertTrue(result['success'], result)
		vpn = [r for r in filter_rules if r['comment'].endswith('(VPN access)')]
		self.assertEqual([(r['in-interface'], r['src-address'], r['dst-address']) for r in vpn],
						 [('hasanet_vpn', '192.168.4.0/24', '10.5.90.0/24')])
		order = [r['comment'] for r in filter_rules]
		self.assertLess(order.index('ISP Billing - Radio Mgmt [10.5.50.0/24] (Block)'), order.index(vpn[0]['comment']))
		self.assertIn('192.168.4.0/24 (VPN, hasanet_vpn)', ' '.join(result['report']))

	def test_vpn_over_the_lan_gets_accept_and_reply_routing(self):
		# The x86 sits on UniFi's LAN (ether1 192.168.58.19, DHCP gateway
		# 192.168.58.1); UniFi routes 10.5.90.0/24 to it, so VPN pings come
		# in on ether1 while 192.168.4.0/24 is routed into the tunnel.
		# Replies must be marked back out via the LAN, and the hand-typed
		# fix ("Staff VPN ...") is taken over, not doubled.
		plan = {
			'vlan_id': 90, 'vlan_name': 'mgmt-vlan90', 'bridge': 'hotspot_bridge', 'wan_interface': 'ether1',
			'wan_ip': '192.168.58.19', 'subnet': '10.5.90.0/24', 'gateway': '10.5.90.1/24',
			'pool_range': '10.5.90.100-10.5.90.200', 'lan_subnet': '192.168.58.0/24',
			'allowed': ['192.168.58.0/24'], 'blocked': ['10.5.50.0/23'], 'reused': True,
		}
		rows = {
			'/interface/wireguard': [{'name': 'hasanet_vpn'}],
			'/ip/address': [{'interface': 'hasanet_vpn', 'address': '192.168.4.4/32'}],
			'/ip/dhcp-client': [{'interface': 'ether1', 'gateway': '192.168.58.1'}],
			'/ip/route': [
				{'id': '*r1', 'dst-address': '192.168.4.0/24', 'gateway': 'hasanet_vpn'},
				{'id': '*r2', 'dst-address': '0.0.0.0/0', 'gateway': '192.168.58.1', 'routing-table': 'mgmt-reply',
				 'comment': 'Staff VPN via LAN: replies'},
			],
			'/ip/firewall/mangle': [{'id': '*m1', 'chain': 'prerouting', 'comment': 'Staff VPN via LAN'}],
			'/ip/firewall/filter': [{'id': '*f1', 'comment': 'Staff VPN to radios via LAN'}],
			'/routing/table': [{'id': '*t1', 'name': 'mgmt-reply'}],
		}
		resources, added = {}, {}

		def resource(path):
			if path not in resources:
				mock = MagicMock()
				mock.get.side_effect = lambda **kw: [
					r for r in rows.get(path, []) if all(r.get(k) == v for k, v in kw.items())]
				mock.add.side_effect = lambda **kw: added.setdefault(path, []).append(kw)
				mock.remove.side_effect = lambda id: rows.__setitem__(
					path, [r for r in rows.get(path, []) if r.get('id') != id])
				resources[path] = mock
			return resources[path]
		api = MagicMock()
		api.get_resource.side_effect = resource
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.apply_management_vlan(plan, 'ISP Billing - Radio Mgmt')

		self.assertTrue(result['success'], result)
		# The hand-typed fix is gone; the tunnel's own route stays.
		self.assertEqual([r['id'] for r in rows['/ip/route']], ['*r1'])
		self.assertEqual(rows['/ip/firewall/mangle'], [])
		self.assertEqual(rows['/ip/firewall/filter'], [])
		resources['/routing/table'].set.assert_called_once_with(id='*t1', comment='ISP Billing - Radio Mgmt (VPN reply table)')
		resources['/routing/table'].add.assert_not_called()
		self.assertEqual([(r['dst-address'], r['gateway'], r['routing-table']) for r in added['/ip/route']],
						 [('0.0.0.0/0', '192.168.58.1', 'mgmt-reply')])
		mangle = added['/ip/firewall/mangle']
		self.assertEqual([(m['chain'], m['action']) for m in mangle],
						 [('prerouting', 'mark-connection'), ('prerouting', 'mark-routing'), ('output', 'mark-routing')])
		self.assertEqual((mangle[0]['in-interface'], mangle[0]['src-address']), ('ether1', '192.168.4.0/24'))
		self.assertEqual(mangle[1]['in-interface'], '!ether1')
		lan_accept = [f for f in added['/ip/firewall/filter'] if f['comment'].endswith('(VPN over LAN)')]
		self.assertEqual([(f['in-interface'], f['src-address'], f['dst-address']) for f in lan_accept],
						 [('ether1', '192.168.4.0/24', '10.5.90.0/24')])
		self.assertIn('VPN over the LAN: 192.168.4.0/24 via ether1, replies back through 192.168.58.1',
					  result['report'])

	def test_no_lan_routing_on_a_public_wan(self):
		api = MagicMock()
		api.get_resource.return_value.get.return_value = []
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		plan = {'lan_subnet': '197.248.115.0/24', 'subnet': '10.5.90.0/24', 'wan_interface': 'ether1'}
		self.assertEqual(service._vpn_via_lan(api, plan, 'P', [('hasanet_vpn', '192.168.4.0/24')]), ([], []))
		api.get_resource.return_value.add.assert_not_called()

	def test_unifi_client_slash32_uses_the_routed_vpn_network(self):
		# A UniFi client .conf gives the router 192.168.4.4/32; the setup
		# script routes 192.168.4.0/24 (and the ISP LAN) through the tunnel.
		# Accepting only the /32 locked out every staff laptop on the VPN.
		api = MagicMock()
		data = {
			'/interface/wireguard': [{'name': 'hasanet_vpn'}],
			'/ip/address': [{'interface': 'hasanet_vpn', 'address': '192.168.4.4/32'}],
			'/ip/route': [
				{'dst-address': '192.168.4.0/24', 'gateway': 'hasanet_vpn'},
				{'dst-address': '192.168.58.0/24', 'gateway': 'hasanet_vpn'},
				{'dst-address': '0.0.0.0/0', 'gateway': '192.168.56.1'},
			],
		}
		api.get_resource.side_effect = lambda path: MagicMock(get=MagicMock(return_value=data.get(path, [])))
		self.assertEqual(MikroTikService._wireguard_networks(api),
						 [('hasanet_vpn', '192.168.4.0/24'), ('hasanet_vpn', '192.168.58.0/24')])


class BackgroundUserSyncTests(TestCase):
	def setUp(self):
		from apps.network.models import Router
		from rest_framework.test import APIClient
		self.router = Router.objects.create(name='r1', ip_address='10.0.0.1', username='u', password='p')
		self.client = APIClient()
		self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))

	def test_task_records_results(self):
		from apps.network.tasks import sync_router_users
		with patch('apps.network.tasks.network_automation.sync_all_users',
				   return_value={'success': ['PPPoE: cyrus'], 'failed': ['koech: no such profile']}):
			sync_router_users(self.router.pk)
		self.router.refresh_from_db()
		state = self.router.last_user_sync
		self.assertEqual(state['status'], 'done')
		self.assertEqual(state['failed'], ['koech: no such profile'])
		self.assertIsNotNone(self.router.last_sync)

	def test_task_records_a_crash_instead_of_losing_it(self):
		from apps.network.tasks import sync_router_users
		with patch('apps.network.tasks.network_automation.sync_all_users', side_effect=ConnectionError('router went away')):
			sync_router_users(self.router.pk)
		self.router.refresh_from_db()
		self.assertEqual(self.router.last_user_sync['status'], 'error')
		self.assertIn('router went away', self.router.last_user_sync['error'])

	def test_view_starts_background_run_and_refuses_a_second(self):
		url = f'/api/network/routers/{self.router.pk}/sync_users/'
		with patch('apps.network.tasks.sync_router_users.delay') as delay:
			first = self.client.post(url)
			second = self.client.post(url)
		self.assertEqual(first.status_code, 202)
		self.assertTrue(second.data['running'])
		delay.assert_called_once_with(self.router.pk)
		status = self.client.get(f'/api/network/routers/{self.router.pk}/sync_users_status/')
		self.assertEqual(status.data['status'], 'running')


class RouterReachabilityTests(TestCase):
	"""An offline router must not stall page requests (it used to freeze the portal)."""

	def setUp(self):
		from apps.network.models import Router
		from rest_framework.test import APIClient
		self.router = Router.objects.create(name='r1', ip_address='10.0.0.1', username='u', password='p')
		self.client = APIClient()
		self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))

	def health(self):
		return self.client.get('/api/network/routers/health/').data[self.router.pk]

	def test_known_offline_router_is_answered_from_db_without_contacting_it(self):
		from apps.network.models import Router
		seen = timezone.now() - timedelta(hours=2)
		Router.objects.filter(pk=self.router.pk).update(
			is_online=False, status_checked_at=timezone.now(), last_seen_at=seen,
			last_error='timed out', last_health={'cpu_load': 7},
		)
		with patch.object(MikroTikService, 'get_system_health') as live:
			data = self.health()
		live.assert_not_called()
		self.assertFalse(data['online'])
		self.assertEqual(data['last_health'], {'cpu_load': 7})
		self.assertEqual(data['last_seen_at'], seen.isoformat())

	def test_offline_router_is_retried_live_after_the_recheck_window(self):
		from apps.network.models import Router
		Router.objects.filter(pk=self.router.pk).update(
			is_online=False, status_checked_at=timezone.now() - timedelta(minutes=5),
		)
		with patch.object(MikroTikService, 'get_system_health', return_value={'success': True, 'cpu_load': 3}) as live:
			data = self.health()
		live.assert_called_once()
		self.assertTrue(data['online'])
		self.router.refresh_from_db()
		self.assertTrue(self.router.is_online)
		self.assertEqual(self.router.last_health['cpu_load'], 3)

	def test_failed_live_read_marks_router_offline_and_keeps_last_health(self):
		from apps.network.models import Router
		Router.objects.filter(pk=self.router.pk).update(is_online=True, last_health={'cpu_load': 9})
		with patch.object(MikroTikService, 'get_system_health', return_value={'success': False, 'error': 'timed out'}):
			data = self.health()
		self.assertFalse(data['success'])
		self.router.refresh_from_db()
		self.assertFalse(self.router.is_online)
		self.assertEqual(self.router.last_error, 'timed out')
		self.assertEqual(self.router.last_health, {'cpu_load': 9})

	def test_usage_poll_is_the_heartbeat(self):
		with patch.object(MikroTikService, 'get_active_sessions', return_value={'success': False, 'error': 'no route'}):
			collect_usage_statistics()
		self.router.refresh_from_db()
		self.assertFalse(self.router.is_online)
		with patch.object(MikroTikService, 'get_active_sessions', return_value={'success': True, 'sessions': []}):
			collect_usage_statistics()
		self.router.refresh_from_db()
		self.assertTrue(self.router.is_online)
		self.assertIsNotNone(self.router.last_seen_at)

	def test_connect_uses_short_timeout_then_read_timeout(self):
		from django.test import override_settings
		from apps.network.services.mikrotik_service import _TimedApiPool
		pool = _TimedApiPool('10.0.0.1', username='u', password='p', plaintext_login=True)
		sock = MagicMock()
		used = {}

		def fake_get_socket(host, port, timeout, **kw):
			used['timeout'] = timeout
			return sock

		with override_settings(MIKROTIK_CONNECT_TIMEOUT=2.0, MIKROTIK_READ_TIMEOUT=15.0), \
			 patch('routeros_api.api.api_socket.get_socket', side_effect=fake_get_socket), \
			 patch('routeros_api.api.RouterOsApi.login'):
			pool.get_api()
		self.assertEqual(used['timeout'], 2.0)
		sock.settimeout.assert_called_with(15.0)


class OnlineUsersUsageTests(TestCase):
	def test_rows_include_plan_period_and_all_time_usage(self):
		from apps.billing.models import UsageRecord
		from apps.network.models import Router, ActiveSession
		from rest_framework.test import APIClient
		with patch('apps.billing.signals.sync_plan_to_routers.delay'), \
			 patch('apps.billing.signals.network_automation.activate_customer'), \
			 patch('apps.billing.signals.network_automation.suspend_customer', return_value={'success': True}):
			plan = BillingPlan.objects.create(name='P', service_type='pppoe', download_speed=5, upload_speed=5,
											  price='10.00', mikrotik_profile='p')
			customer = Customer.objects.create(username='kim', service_type='pppoe')
			old = Subscription.objects.create(customer=customer, plan=plan, expiry_date=timezone.now() - timedelta(days=1), status='expired')
			current = Subscription.objects.create(customer=customer, plan=plan, expiry_date=timezone.now() + timedelta(days=3))
		GB = 1024 ** 3
		UsageRecord.objects.create(customer=customer, subscription=old, download_bytes=4 * GB, start_time=timezone.now())
		UsageRecord.objects.create(customer=customer, subscription=current, download_bytes=GB, start_time=timezone.now())
		router = Router.objects.create(name='r', ip_address='10.0.0.9', username='u', password='p')
		ActiveSession.objects.create(router=router, customer=customer, session_id='s1', session_type='pppoe',
									 username='kim', ip_address='10.5.60.2', start_time=timezone.now())
		client = APIClient()
		client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))
		row = client.get('/api/network/online-users/').data[0]
		self.assertEqual(row['period_usage_gb'], 1.0)
		self.assertEqual(row['total_usage_gb'], 5.0)


class RenewalPortalTests(TestCase):
	def setUp(self):
		from apps.network.models import PPPoESecret, Router
		self.router = Router.objects.create(name='r1', ip_address='10.0.0.1', username='u', password='p',
											portal_url='https://portal.example.com/portal', expired_portal_enabled=True)
		self.customer = Customer.objects.create(username='wanjiru', service_type='pppoe', pppoe_username='wanjiru',
												pppoe_password='pw12345', status='active')
		self.secret = PPPoESecret.objects.create(customer=self.customer, router=self.router, username='wanjiru',
												 password='pw12345', profile='home10')
		self.mikrotik = MagicMock()
		for name in ('park_expired_secret', 'unpark_secret', 'disable_pppoe_secret', 'disconnect_pppoe_session',
					 'update_pppoe_secret', 'disable_hotspot_user', 'disconnect_hotspot_session', 'remove_hotspot_cookie'):
			getattr(self.mikrotik, name).return_value = {'success': True}
		p = patch('apps.network.services.network_automation.MikroTikService', return_value=self.mikrotik)
		p.start()
		self.addCleanup(p.stop)
		# No real DNS in tests: the portal "resolves" to one address.
		r = patch('apps.network.services.renew_portal._resolve', return_value=['203.0.113.7'])
		r.start()
		self.addCleanup(r.stop)

	def park(self):
		from apps.network.services.network_automation import network_automation
		return network_automation.suspend_customer(self.customer, portal=True)

	def test_expiry_parks_on_portal_instead_of_disabling(self):
		from apps.network.services.renew_portal import portal_address_for
		self.assertTrue(self.park()['success'])
		kwargs = self.mikrotik.park_expired_secret.call_args.kwargs
		self.assertEqual(kwargs['address'], portal_address_for(self.customer.id))
		self.assertTrue(kwargs['redirect_url'].startswith('https://portal.example.com/renew?t='))
		self.assertTrue(kwargs['redirect_url'].endswith('&s=1'))
		self.assertEqual(kwargs['profile'], 'isp-expired')
		self.mikrotik.disable_pppoe_secret.assert_not_called()
		self.secret.refresh_from_db()
		self.assertEqual((self.secret.status, self.secret.portal_address), ('disabled', kwargs['address']))

	def test_cancellation_still_disables(self):
		from apps.network.services.network_automation import network_automation
		network_automation.suspend_customer(self.customer)
		self.mikrotik.park_expired_secret.assert_not_called()
		self.mikrotik.disable_pppoe_secret.assert_called_once_with('wanjiru')

	def test_park_failure_falls_back_to_disable(self):
		self.mikrotik.park_expired_secret.return_value = {'success': False, 'error': 'timeout'}
		self.park()
		self.mikrotik.disable_pppoe_secret.assert_called_once_with('wanjiru')

	def test_router_without_portal_disables(self):
		self.router.expired_portal_enabled = False
		self.router.save()
		self.park()
		self.mikrotik.park_expired_secret.assert_not_called()
		self.mikrotik.disable_pppoe_secret.assert_called_once()

	def test_repeat_suspend_keeps_the_same_link(self):
		self.park()
		first = self.mikrotik.park_expired_secret.call_args.kwargs['redirect_url']
		self.park()
		self.assertEqual(self.mikrotik.park_expired_secret.call_args.kwargs['redirect_url'], first)

	def renew_token(self):
		self.park()
		return self.mikrotik.park_expired_secret.call_args.kwargs['redirect_url'].split('t=', 1)[1].split('&', 1)[0]

	def test_link_gives_a_renewal_pass_not_a_login(self):
		from rest_framework.test import APIClient
		client = APIClient()
		res = client.post('/api/billing/renew/session/', {'token': self.renew_token()}, format='json')
		self.assertEqual(res.status_code, 200, res.data)
		self.assertEqual(set(res.data), {'pass', 'expires_in', 'first_name'})  # no refresh token, no account details
		client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['pass']}")
		for path in ('/api/billing/renew/summary/', '/api/billing/plans/', '/api/loyalty/me/'):
			self.assertEqual(client.get(path).status_code, 200, path)
		self.assertEqual(client.get('/api/billing/renew/summary/').data['parked'], True)
		for path in ('/api/customers/profile/', '/api/billing/transactions/', '/api/billing/subscriptions/'):
			self.assertEqual(client.get(path).status_code, 403, path)
		self.assertEqual(client.put('/api/customers/profile/update/', {'email': 'x@example.com'}, format='json').status_code, 403)
		self.assertEqual(client.post('/api/customers/profile/change-password/',
									 {'old_password': 'a', 'new_password': 'b'}, format='json').status_code, 403)

	def test_normal_login_token_is_unaffected(self):
		from rest_framework.test import APIClient
		from rest_framework_simplejwt.tokens import RefreshToken
		client = APIClient()
		client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.customer).access_token}')
		self.assertEqual(client.get('/api/customers/profile/').status_code, 200)

	def test_token_works_only_while_parked(self):
		from rest_framework.test import APIClient
		token = self.renew_token()
		client = APIClient()
		self.assertEqual(client.post('/api/billing/renew/session/', {'token': token}, format='json').status_code, 200)
		self.assertEqual(client.post('/api/billing/renew/session/', {'token': token + 'x'}, format='json').status_code, 401)

		# Renewing unparks them, and the old link stops working.
		from apps.network.services.network_automation import network_automation
		with patch('apps.billing.signals.sync_plan_to_routers.delay'):
			plan = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10, upload_speed=10,
											  price='2500.00', mikrotik_profile='home10')
		network_automation._activate_pppoe(self.customer, plan, self.router, self.mikrotik, profile_name='home10')
		self.mikrotik.unpark_secret.assert_called_once_with(
			'wanjiru', rule_comment=f'ISP Billing - Renewal Portal [customer {self.customer.id}]', remote_address=None)
		self.mikrotik.disconnect_pppoe_session.assert_called_with('wanjiru')
		self.secret.refresh_from_db()
		self.assertIsNone(self.secret.portal_address)
		self.assertEqual((self.secret.status, self.secret.profile), ('enabled', 'home10'))
		self.assertEqual(client.post('/api/billing/renew/session/', {'token': token}, format='json').status_code, 401)

	def test_admin_push_keeps_parked_secret_enabled(self):
		from apps.network.services.network_automation import network_automation
		self.park()
		self.secret.refresh_from_db()
		network_automation.push_pppoe_secret(self.secret)
		self.assertEqual(self.mikrotik.update_pppoe_secret.call_args.kwargs['disabled'], 'no')

	def test_enable_parks_customers_already_expired(self):
		from apps.network.services.network_automation import network_automation
		self.customer.status = 'expired'
		self.customer.save()
		self.secret.status = 'disabled'
		self.secret.save()
		self.mikrotik.apply_expired_portal.return_value = {'success': True, 'report': ['ok'], 'proxy_port': 8082}
		result = network_automation.enable_expired_portal(self.router)
		self.assertTrue(result['success'], result)
		self.mikrotik.park_expired_secret.assert_called_once()
		kwargs = self.mikrotik.apply_expired_portal.call_args.kwargs
		self.assertEqual(kwargs['portal_hosts'], ['portal.example.com', '203.0.113.7'])
		self.assertEqual(kwargs['fallback_url'], 'https://portal.example.com/renew?s=1')

	def test_parking_refreshes_portal_addresses(self):
		self.park()
		self.mikrotik.sync_portal_list.assert_called_once_with(
			'isp_portal', ['portal.example.com', '203.0.113.7'], 'ISP Billing - Renewal Portal')


class RenewalPortalRouterSetupTests(TestCase):
	def _apply(self, dns_remote='false', **extra):
		rows = {'/ip/firewall/filter': [], '/ip/firewall/nat': [], '/ip/proxy/access': []}
		resources = {}

		def resource(path):
			if path not in resources:
				mock = MagicMock()
				mock.get.return_value = []
				if path in rows:
					table = rows[path]
					mock.get.side_effect = lambda table=table, **kw: [
						dict(r) for r in table if all(r.get(k) == v for k, v in kw.items())]

					def add(table=table, **rule):
						rule['id'] = f"*{len(table)}"
						pos = next((i for i, r in enumerate(table) if r['id'] == rule.get('place-before')), len(table))
						table.insert(pos, rule)
					mock.add.side_effect = add
				if path == '/ip/proxy':
					mock.get.return_value = [{'enabled': 'false', 'port': '8080'}]
				if path == '/ip/dns':
					mock.get.return_value = [{'allow-remote-requests': dns_remote}]
				resources[path] = mock
			return resources[path]

		api = MagicMock()
		api.get_resource.side_effect = resource
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.apply_expired_portal(
				subnet='10.255.0.0/16', local_address='10.10.0.1', dns_servers='8.8.8.8', rate_limit='512k/512k',
				proxy_port=8082, portal_hosts=['portal.example.com', '203.0.113.7'],
				fallback_url='https://portal.example.com/renew',
				comment_prefix='ISP Billing - Renewal Portal', profile_name='isp-expired', address_list='isp_expired',
				portal_list='isp_portal', **extra,
			)
		self.assertTrue(result['success'], result)
		tags = {path: [r['comment'].split('(', 1)[-1].rstrip(')') for r in table] for path, table in rows.items()}
		return rows, tags, resources

	def test_rules_are_ordered_and_proxy_guarded(self):
		rows, tags, resources = self._apply()
		self.assertEqual(tags['/ip/firewall/filter'], [
			'Proxy', 'Proxy guard', 'DNS to router', 'DNS tcp to router', 'DNS guard', 'DNS guard tcp',
			'Portal', 'Ping', 'DNS', 'DNS tcp', 'Reset other TCP', 'Drop the rest'])
		guard = rows['/ip/firewall/filter'][1]
		self.assertNotIn('src-address-list', guard)
		self.assertEqual((guard['dst-port'], guard['action']), ('8082', 'drop'))
		self.assertEqual(tags['/ip/firewall/nat'], ['DNS via router', 'DNS tcp via router', 'Redirect HTTP', 'NAT'])
		redirect = rows['/ip/firewall/nat'][2]
		self.assertEqual((redirect['chain'], redirect['to-ports'], redirect['dst-address-list']),
						 ('dstnat', '8082', '!isp_portal'))
		resources['/ip/proxy'].set.assert_called_once_with(enabled='yes', port='8082', **{'max-cache-size': 'none'})
		resources['/ip/firewall/address-list'].add.assert_any_call(
			list='isp_portal', address='portal.example.com', comment='ISP Billing - Renewal Portal (Portal host)')

	def test_portal_host_is_never_redirected_by_the_proxy(self):
		# Above the fallback (and so above every per-customer redirect,
		# which is inserted just above the fallback); host names only.
		rows, tags, _ = self._apply(passthrough_hosts=['connectivity.example.net'])
		self.assertEqual(tags['/ip/proxy/access'],
						 ['Allow portal.example.com', 'Allow connectivity.example.net', 'Fallback'])
		allow = rows['/ip/proxy/access'][0]
		self.assertEqual((allow['action'], allow['dst-host'], allow['src-address']),
						 ('allow', 'portal.example.com', '10.255.0.0/16'))

	def test_remote_dns_turned_on_only_when_off_and_guarded(self):
		_, tags, resources = self._apply(dns_remote='false')
		resources['/ip/dns'].set.assert_called_once_with(**{'allow-remote-requests': 'yes'})
		self.assertIn('DNS guard', tags['/ip/firewall/filter'])

		_, tags, resources = self._apply(dns_remote='true')
		resources['/ip/dns'].set.assert_not_called()
		self.assertNotIn('DNS guard', tags['/ip/firewall/filter'])

	def test_remove_turns_remote_dns_back_off_only_if_we_turned_it_on(self):
		for ours in (True, False):
			filt = MagicMock()
			filt.get.side_effect = lambda ours=ours, **kw: (
				[{'id': '*1', 'comment': 'ISP Billing - Renewal Portal (DNS guard)'}] if ours else [])
			dns, other = MagicMock(), MagicMock()
			other.get.return_value = []
			api = MagicMock()
			api.get_resource.side_effect = lambda path: {'/ip/firewall/filter': filt, '/ip/dns': dns}.get(path, other)
			connection = MagicMock()
			connection.get_api.return_value = api
			service = MikroTikService(host='127.0.0.1', username='u', password='p')
			with patch.object(service, '_get_connection', return_value=connection):
				result = service.remove_expired_portal(comment_prefix='ISP Billing - Renewal Portal',
													   profile_name='isp-expired', proxy_port=8082)
			self.assertTrue(result['success'], result)
			if ours:
				dns.set.assert_called_once_with(**{'allow-remote-requests': 'no'})
			else:
				dns.set.assert_not_called()


class RenewQuoteUsesBalanceTests(TestCase):
	def test_balance_is_netted_off_only_when_asked(self):
		from decimal import Decimal
		from apps.billing.services import quote_plan_purchase
		with patch('apps.billing.signals.sync_plan_to_routers.delay'):
			plan = BillingPlan.objects.create(name='Home 10', service_type='pppoe', download_speed=10, upload_speed=10,
											  price='1000.00', mikrotik_profile='home10')
		plan.refresh_from_db()
		customer = Customer.objects.create(username='otieno', service_type='pppoe', account_balance=Decimal('300.50'))
		self.assertEqual(quote_plan_purchase(customer, plan)['amount_due'], Decimal('1000'))
		q = quote_plan_purchase(customer, plan, use_balance=True)
		self.assertEqual((q['amount_due'], q['balance_used']), (Decimal('700'), Decimal('300.50')))
		customer.account_balance = Decimal('5000')
		self.assertEqual(quote_plan_purchase(customer, plan, use_balance=True)['amount_due'], Decimal('0'))


class ProxyRedirectVersionTests(TestCase):
	def test_v7_form_first_then_v6(self):
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		v7 = MagicMock()
		v7.get.return_value = []
		service._proxy_redirect_upsert(v7, 'c', '10.255.0.5', 'https://p/renew?t=x', place_before='*3')
		v7.add.assert_called_once_with(comment='c', **{'src-address': '10.255.0.5', 'action': 'redirect',
													   'action-data': 'p/renew?t=x', 'place-before': '*3'})

		v6 = MagicMock()
		v6.get.return_value = []
		v6.add.side_effect = [Exception("unknown parameter action-data"), None]
		service._proxy_redirect_upsert(v6, 'c', '10.255.0.5', 'https://p/renew?t=x')
		self.assertEqual(v6.add.call_args.kwargs['redirect-to'], 'p/renew?t=x')
		self.assertEqual(v6.add.call_args.kwargs['action'], 'deny')

	def test_other_errors_are_not_retried(self):
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		access = MagicMock()
		access.get.return_value = []
		access.add.side_effect = Exception('not enough permissions')
		with self.assertRaises(Exception):
			service._proxy_redirect_upsert(access, 'c', '10.255.0.5', 'https://p/renew')
		self.assertEqual(access.add.call_count, 1)


class PortalListSyncTests(TestCase):
	def test_only_changes_what_differs(self):
		addr = MagicMock()
		addr.get.return_value = [
			{'id': '*1', 'address': 'portal.example.com', 'comment': 'ISP Billing - Renewal Portal (Portal host)'},
			{'id': '*2', 'address': '198.51.100.1', 'comment': 'ISP Billing - Renewal Portal (Portal host)'},
			{'id': '*3', 'address': '198.51.100.9', 'comment': 'added by hand'},
		]
		api = MagicMock()
		api.get_resource.return_value = addr
		MikroTikService._sync_portal_list(api, 'isp_portal', ['portal.example.com', '203.0.113.7'],
										  'ISP Billing - Renewal Portal')
		addr.remove.assert_called_once_with(id='*2')
		addr.add.assert_called_once_with(list='isp_portal', address='203.0.113.7',
										 comment='ISP Billing - Renewal Portal (Portal host)')

	def test_address_the_router_already_lists_is_not_added_again(self):
		addr = MagicMock()
		# Dynamic entry the router made from resolving the host name.
		addr.get.return_value = [{'id': '*9', 'address': '104.21.13.55', 'dynamic': 'true', 'comment': ''}]
		addr.add.side_effect = lambda **kw: None
		api = MagicMock()
		api.get_resource.return_value = addr
		MikroTikService._sync_portal_list(api, 'isp_portal', ['portal.example.com', '104.21.13.55', '172.67.132.157'],
										  'ISP Billing - Renewal Portal')
		self.assertEqual(sorted(c.kwargs['address'] for c in addr.add.call_args_list),
						 ['172.67.132.157', 'portal.example.com'])
		addr.remove.assert_not_called()


class PlanFupReconcileTests(TestCase):
	"""Changing a plan's FUP lifts it from customers now under the limit."""

	def setUp(self):
		for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.reconcile_plan_fup.delay',
					   'apps.billing.signals.network_automation.activate_customer'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		activate = patch('apps.network.tasks.network_automation.activate_customer')
		self.addCleanup(activate.stop)
		self.activate = activate.start()
		self.plan = BillingPlan.objects.create(
			name='Home 10', service_type='pppoe', download_speed=10, upload_speed=10, price='1000.00',
			mikrotik_profile='home10', fup_limit_gb=100, fup_download_speed=3, fup_upload_speed=3,
			daily_fup_limit_gb=10, daily_fup_download_speed=5, daily_fup_upload_speed=5,
		)
		self.customer = Customer.objects.create(username='wanjiru', service_type='pppoe')
		self.sub = Subscription.objects.create(customer=self.customer, plan=self.plan,
											   expiry_date=timezone.now() + timedelta(days=20), fup_applied=True)
		# 120 GB this period, 12 GB of it today.
		UsageRecord.objects.create(customer=self.customer, subscription=self.sub, upload_bytes=0,
								   download_bytes=120 * 1024 ** 3, start_time=timezone.now())
		# Same singleton the signal uses: forget the activation setUp caused.
		self.activate.reset_mock()

	def _change_plan(self, **fields):
		BillingPlan.objects.filter(pk=self.plan.pk).update(**fields)
		from apps.network.tasks import reconcile_plan_fup
		return reconcile_plan_fup(self.plan.pk)

	def test_raised_limit_gives_full_speed_back(self):
		# The flag must already be cleared when the router push happens:
		# that's what makes it pick the plan's own profile.
		seen = []
		self.activate.side_effect = lambda *a: seen.append(Subscription.objects.get(pk=self.sub.pk).fup_applied)
		result = self._change_plan(fup_limit_gb=200)
		self.sub.refresh_from_db()
		self.assertFalse(self.sub.fup_applied)
		self.assertEqual(result['lifted'], 1)
		self.assertEqual(seen, [False])

	def test_removed_fup_gives_full_speed_back(self):
		self._change_plan(fup_limit_gb=None, fup_download_speed=None, fup_upload_speed=None)
		self.sub.refresh_from_db()
		self.assertFalse(self.sub.fup_applied)
		self.activate.assert_called_once()

	def test_still_over_the_new_limit_stays_throttled(self):
		result = self._change_plan(fup_limit_gb=110)
		self.sub.refresh_from_db()
		self.assertTrue(self.sub.fup_applied)
		self.assertEqual(result['lifted'], 0)
		self.activate.assert_not_called()

	def test_daily_fup_lifted_when_daily_limit_raised(self):
		Subscription.objects.filter(pk=self.sub.pk).update(fup_applied=False, daily_fup_date=timezone.localdate())
		self._change_plan(daily_fup_limit_gb=500)
		self.sub.refresh_from_db()
		self.assertIsNone(self.sub.daily_fup_date)
		self.activate.assert_called_once()

	def test_only_the_lifted_fup_goes(self):
		# Daily limit raised, period FUP still exceeded: keeps the period FUP
		# but the daily marker goes.
		Subscription.objects.filter(pk=self.sub.pk).update(daily_fup_date=timezone.localdate())
		self._change_plan(daily_fup_limit_gb=500)
		self.sub.refresh_from_db()
		self.assertTrue(self.sub.fup_applied)
		self.assertIsNone(self.sub.daily_fup_date)

	def test_router_failure_keeps_the_throttle_recorded(self):
		self.activate.side_effect = Exception('router unreachable')
		result = self._change_plan(fup_limit_gb=200)
		self.sub.refresh_from_db()
		self.assertTrue(self.sub.fup_applied)
		self.assertEqual(len(result['failed']), 1)

	def test_editing_a_plan_queues_the_reconcile(self):
		from apps.billing.signals import reconcile_plan_fup
		with self.captureOnCommitCallbacks(execute=True):
			self.plan.fup_limit_gb = 200
			self.plan.save()
		reconcile_plan_fup.delay.assert_called_with(self.plan.pk)


class StaleFupSweepTests(TestCase):
	"""The per-minute FUP run also lifts throttles that are no longer due."""

	def setUp(self):
		for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.reconcile_plan_fup.delay'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		activate = patch('apps.network.tasks.network_automation.activate_customer')
		self.addCleanup(activate.stop)
		self.activate = activate.start()
		self.plan = BillingPlan.objects.create(
			name='Home 10', service_type='pppoe', download_speed=10, upload_speed=10, price='1000.00',
			mikrotik_profile='home10', fup_limit_gb=150, fup_download_speed=5, fup_upload_speed=5,
		)

	def _sub(self, username, used_gb, plan=None):
		customer = Customer.objects.create(username=username, service_type='pppoe')
		sub = Subscription.objects.create(customer=customer, plan=plan or self.plan,
										  expiry_date=timezone.now() + timedelta(days=20))
		UsageRecord.objects.create(customer=customer, subscription=sub, upload_bytes=0,
								   download_bytes=int(used_gb * 1024 ** 3), start_time=timezone.now())
		Subscription.objects.filter(pk=sub.pk).update(fup_applied=True)
		return sub

	def test_flag_under_the_limit_is_cleared_and_full_speed_pushed(self):
		stale = self._sub('salim', 89)
		due = self._sub('heavy', 160)
		self.activate.reset_mock()
		with patch('apps.network.tasks.network_automation.apply_customer_fup') as apply_fup:
			enforce_subscription_fup()
		stale.refresh_from_db()
		due.refresh_from_db()
		self.assertFalse(stale.fup_applied)
		self.assertTrue(due.fup_applied)
		self.activate.assert_called_once()
		self.assertEqual(self.activate.call_args.args[0].username, 'salim')
		apply_fup.assert_not_called()

	def test_plan_switch_does_not_carry_the_old_throttle(self):
		from apps.billing.services import apply_subscription
		small = BillingPlan.objects.create(
			name='Home 5', service_type='pppoe', download_speed=5, upload_speed=5, price='500.00',
			mikrotik_profile='home5', fup_limit_gb=70, fup_download_speed=3, fup_upload_speed=3,
		)
		sub = self._sub('brian', 80, plan=small)
		customer = sub.customer
		apply_subscription(customer, self.plan)
		sub.refresh_from_db()
		self.assertEqual(sub.plan_id, self.plan.pk)
		self.assertFalse(sub.fup_applied)

	def test_renewal_starts_a_fresh_count_and_lifts_the_throttle(self):
		from apps.billing.services import apply_subscription
		from apps.network.tasks import _usage_by_subscription, update_usage_record
		sub = self._sub('peter', 160)
		old_expiry = Subscription.objects.get(pk=sub.pk).expiry_date
		apply_subscription(sub.customer, self.plan)
		sub.refresh_from_db()
		self.assertGreater(sub.expiry_date, old_expiry)
		self.assertFalse(sub.fup_applied)
		self.assertIsNotNone(sub.usage_since)
		self.assertEqual(_usage_by_subscription([sub.pk]), {})

		# Later the same day: new bytes start a new record, not today's old one.
		update_usage_record('peter', 1024 ** 3, 0, mac='', ip='')
		self.assertEqual(_usage_by_subscription([sub.pk]), {sub.pk: 1024 ** 3})
		self.assertEqual(UsageRecord.objects.filter(subscription=sub).count(), 2)

		# And the per-minute FUP run doesn't throttle them again.
		with patch('apps.network.tasks.network_automation.apply_customer_fup') as apply_fup:
			enforce_subscription_fup()
		apply_fup.assert_not_called()


class HotspotSpotUsageTests(TestCase):
	def test_usage_is_kept_per_hotspot_server(self):
		from apps.network.tasks import update_usage_record
		with patch('apps.billing.signals.sync_plan_to_routers.delay'), \
			 patch('apps.billing.signals.network_automation.activate_customer'):
			plan = BillingPlan.objects.create(name='Daily', service_type='hotspot', download_speed=5, upload_speed=5,
											  price='50.00', mikrotik_profile='daily')
			customer = Customer.objects.create(username='roamer', service_type='hotspot')
			Subscription.objects.create(customer=customer, plan=plan, expiry_date=timezone.now() + timedelta(days=1))
		update_usage_record('roamer', 10, 20, '', '10.5.0.9', '10.0.0.1', hotspot_server='hs-market')
		update_usage_record('roamer', 1, 2, '', '10.5.0.9', '10.0.0.1', hotspot_server='hs-market')
		update_usage_record('roamer', 5, 5, '', '10.5.0.9', '10.0.0.1', hotspot_server='hs-stage')
		rows = {r.hotspot_server: r.total_bytes for r in UsageRecord.objects.filter(customer=customer)}
		self.assertEqual(rows, {'hs-market': 33, 'hs-stage': 10})

	def test_session_reader_reports_the_hotspot_server(self):
		resources = {
			'/ip/hotspot/active': MagicMock(**{'get.return_value': [
				{'id': '*1', 'user': 'roamer', 'address': '10.5.0.9', 'mac-address': 'AA', 'server': 'hs-market',
				 'bytes-in': '1', 'bytes-out': '2', 'uptime': '1m'},
			]}),
			'/ppp/active': MagicMock(**{'get.return_value': []}),
		}
		api = MagicMock()
		api.get_resource.side_effect = lambda path: resources[path]
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.get_active_sessions()
		self.assertEqual(result['sessions'][0]['hotspot_server'], 'hs-market')


@override_settings(NOTIFICATIONS_ENCRYPTION_KEY=Fernet.generate_key().decode())
class AccessPointPollingTests(TestCase):
	def setUp(self):
		from apps.network.models import AccessPoint, HotspotLocation, Router
		router = Router.objects.create(name='Town', ip_address='10.0.0.1', username='u', password='p')
		self.location = HotspotLocation.objects.create(router=router, name='Market')
		self.ap = AccessPoint.objects.create(location=self.location, name='Market NS', ip_address='10.0.1.20',
											 username='ubnt', password='secret')

	def _airos(self, answer):
		session = MagicMock()
		session.get.side_effect = [MagicMock(), answer]
		return patch('apps.network.services.access_points.requests.Session', return_value=session), session

	def test_airos_stations_are_read_and_normalised(self):
		from apps.network.services.access_points import fetch_clients
		answer = MagicMock()
		answer.json.return_value = [{'mac': 'aa:bb:cc:dd:ee:01'}, {'mac': 'AABBCCDDEE02'}, {'name': 'no mac'}]
		patcher, session = self._airos(answer)
		with patcher:
			self.assertEqual(fetch_clients(self.ap), ['AA:BB:CC:DD:EE:01', 'AA:BB:CC:DD:EE:02'])
		files = session.post.call_args.kwargs['files']
		self.assertEqual((files['username'][1], files['password'][1]), ('ubnt', 'secret'))
		self.assertTrue(session.get.call_args.args[0].startswith('https://10.0.1.20/sta.cgi'))

	def test_wrong_login_is_reported_not_raised(self):
		from apps.network.models import AccessPoint
		from apps.network.services.access_points import poll
		answer = MagicMock()
		answer.json.side_effect = ValueError('html login page')
		patcher, _ = self._airos(answer)
		with patcher:
			result = poll(self.ap)
		self.assertFalse(result['success'])
		self.assertIn('sign-in failed', result['error'])
		self.assertIn('sign-in failed', AccessPoint.objects.get(pk=self.ap.pk).last_error)

	def test_sightings_extend_while_seen_and_restart_after_a_gap(self):
		from apps.network.models import WifiSighting
		from apps.network.services.access_points import record_poll
		t0 = timezone.now()
		record_poll(self.ap, ['AA:BB:CC:DD:EE:01'], now=t0)
		record_poll(self.ap, ['AA:BB:CC:DD:EE:01'], now=t0 + timedelta(minutes=1))
		self.assertEqual(WifiSighting.objects.count(), 1)
		self.assertEqual(WifiSighting.objects.get().last_seen, t0 + timedelta(minutes=1))
		record_poll(self.ap, ['AA:BB:CC:DD:EE:01'], now=t0 + timedelta(minutes=30))
		self.assertEqual(WifiSighting.objects.count(), 2)

	def test_password_is_stored_encrypted_and_never_returned(self):
		from django.db import connection
		from rest_framework.test import APIClient
		with connection.cursor() as cursor:
			cursor.execute('SELECT password FROM access_points WHERE id = %s', [self.ap.pk])
			self.assertNotEqual(cursor.fetchone()[0], 'secret')
		admin = Customer.objects.create_user(username='boss', password='x', role='admin', is_staff=True)
		client = APIClient()
		client.force_authenticate(admin)
		res = client.get('/api/network/access-points/')
		self.assertEqual(res.status_code, 200)
		self.assertNotIn('password', res.data[0])
		# Editing without a password keeps the old one.
		client.patch(f'/api/network/access-points/{self.ap.pk}/', {'name': 'Market NS2'}, format='json')
		self.ap.refresh_from_db()
		self.assertEqual((self.ap.name, self.ap.password), ('Market NS2', 'secret'))

	def test_tplink_eap_clients_with_md5_login(self):
		import hashlib
		from apps.network.services.access_points import fetch_clients
		self.ap.kind, self.ap.use_https = 'tplink_eap', False
		answer = MagicMock()
		answer.json.return_value = {'success': True, 'data': [{'MAC': 'AA-BB-CC-DD-EE-01', 'SSID': 'Hotspot'}]}
		session = MagicMock()
		session.headers = {}
		session.post.side_effect = [MagicMock(), answer]
		with patch('apps.network.services.access_points.requests.Session', return_value=session):
			self.assertEqual(fetch_clients(self.ap), ['AA:BB:CC:DD:EE:01'])
		login = session.post.call_args_list[0]
		self.assertEqual(login.kwargs['data']['password'], hashlib.md5(b'secret').hexdigest().upper())
		self.assertEqual(session.headers['Referer'], 'http://10.0.1.20/')

	def test_tplink_eap_falls_back_to_plain_password(self):
		from apps.network.services.access_points import fetch_clients
		self.ap.kind = 'tplink_eap'
		login_page = MagicMock()
		login_page.json.side_effect = ValueError('html')
		answer = MagicMock()
		answer.json.return_value = {'success': True, 'data': []}
		session = MagicMock()
		session.headers = {}
		session.post.side_effect = [MagicMock(), login_page, MagicMock(), answer]
		with patch('apps.network.services.access_points.requests.Session', return_value=session):
			self.assertEqual(fetch_clients(self.ap), [])
		self.assertEqual(session.post.call_args_list[2].kwargs['data']['password'], 'secret')


class FupPeriodRolloverTests(TestCase):
	"""A 3-month PPPoE plan gets a fresh FUP allowance every 30 days."""

	def setUp(self):
		for target in ('apps.billing.signals.sync_plan_to_routers.delay', 'apps.billing.signals.reconcile_plan_fup.delay'):
			p = patch(target)
			self.addCleanup(p.stop)
			p.start()
		activate = patch('apps.network.tasks.network_automation.activate_customer')
		self.addCleanup(activate.stop)
		self.activate = activate.start()
		self.plan = BillingPlan.objects.create(
			name='Home 10 x3', service_type='pppoe', download_speed=10, upload_speed=10, price='3000.00',
			mikrotik_profile='home10', fup_limit_gb=150, fup_download_speed=5, fup_upload_speed=5,
			duration_value=3, duration_unit='months',
		)
		self.customer = Customer.objects.create(username='mwangi', service_type='pppoe')
		self.sub = Subscription.objects.create(customer=self.customer, plan=self.plan,
											   expiry_date=timezone.now() + timedelta(days=50))
		bought = timezone.now() - timedelta(days=40)
		Subscription.objects.filter(pk=self.sub.pk).update(start_date=bought, fup_applied=True)
		record = UsageRecord.objects.create(customer=self.customer, subscription=self.sub,
											download_bytes=160 * 1024 ** 3, start_time=bought)
		UsageRecord.objects.filter(pk=record.pk).update(created_at=bought + timedelta(days=20))
		self.bought = bought
		self.activate.reset_mock()

	def test_new_period_counts_from_the_purchase_and_lifts_the_fup(self):
		from apps.network.tasks import _usage_by_subscription, roll_fup_periods
		self.assertEqual(roll_fup_periods(), 1)
		self.sub.refresh_from_db()
		self.assertEqual(self.sub.usage_since, self.bought + timedelta(days=30))
		self.assertFalse(self.sub.fup_applied)
		self.assertEqual(_usage_by_subscription([self.sub.pk]), {})
		self.activate.assert_called_once()
		# Not again until the next period is due.
		self.assertEqual(roll_fup_periods(), 0)

	def test_router_unreachable_keeps_the_throttle_recorded(self):
		from apps.network.tasks import roll_fup_periods
		self.activate.side_effect = Exception('router unreachable')
		roll_fup_periods()
		self.sub.refresh_from_db()
		self.assertTrue(self.sub.fup_applied)
		self.assertEqual(self.sub.usage_since, self.bought + timedelta(days=30))

	def test_dashboard_reset_date_is_the_period_end(self):
		self.assertEqual(self.sub.usage_period_end(), self.sub.start_date + timedelta(days=30))

	def test_hotspot_plans_are_not_rolled(self):
		from apps.network.tasks import roll_fup_periods
		BillingPlan.objects.filter(pk=self.plan.pk).update(service_type='hotspot')
		self.assertEqual(roll_fup_periods(), 0)

	def test_admin_extension_starts_a_fresh_count(self):
		from rest_framework.test import APIClient
		boss = Customer.objects.create_superuser(username='boss', password='x')
		client = APIClient()
		client.force_authenticate(boss)
		with patch('apps.customers.views._notify_change'):
			res = client.post(f'/api/customers/subscribers/{self.customer.pk}/extend/',
							  {'expiry_date': (timezone.localdate() + timedelta(days=80)).isoformat()}, format='json')
		self.assertEqual(res.status_code, 200, getattr(res, 'data', res))
		self.sub.refresh_from_db()
		self.assertFalse(self.sub.fup_applied)
		self.assertGreater(self.sub.usage_since, timezone.now() - timedelta(minutes=1))


class FactoryResetKeepingAccessTests(TestCase):
	WAN_DHCP = {'success': True, 'dhcp': True, 'addresses': [], 'gateway': '', 'dns': '', 'identity': 'Hex "POE"',
				'api_port': '8728', 'api_ssl_port': '8729', 'has_flash': False}

	def setUp(self):
		from apps.network.models import Router
		self.router = Router.objects.create(name='Hex_POE', ip_address='192.168.56.10', username='isp-portal',
											password='p', provisioned=True, expired_portal_enabled=True)

	def _script(self, wan=None, subnet='192.168.88.0/24'):
		import ipaddress
		from apps.network.services.network_automation import network_automation
		return network_automation.build_after_reset_script(wan or self.WAN_DHCP, 'ether1', 'isp-after-reset.rsc',
														   ipaddress.ip_network(subnet))

	def test_script_restores_portal_access_and_quotes_the_name(self):
		script = self._script()
		self.assertIn('/system identity set name="Hex \\"POE\\""', script)
		self.assertEqual(script.count('dst-port=8728,8729,8291,22 action=accept'), 3)
		self.assertIn('comment="ISP Billing - Portal Access [192.168.0.0/16]"', script)
		self.assertIn('/file remove [find where name="isp-after-reset.rsc"]', script)

	def test_internet_is_automatic_even_if_the_wan_was_static(self):
		script = self._script({**self.WAN_DHCP, 'dhcp': False, 'addresses': ['192.168.58.198/24'],
							   'gateway': '192.168.58.1'})
		self.assertIn('/ip dhcp-client add interface=ether1 disabled=no use-peer-dns=yes add-default-route=yes', script)
		self.assertNotIn('192.168.58.198', script)

	def test_default_bridge_and_dhcp_go_and_the_management_network_comes(self):
		script = self._script(subnet='10.20.30.0/24')
		self.assertLess(script.index('/interface bridge remove [find]'), script.index('/interface bridge add'))
		self.assertIn(':do { /ip dhcp-server remove [find] } on-error={}', script)
		self.assertIn('/interface bridge add name=management_bridge', script)
		self.assertIn('[/interface ethernet find where name!="ether1"]', script)
		self.assertIn('/ip address add address=10.20.30.1/24 interface=management_bridge', script)
		self.assertIn('/ip pool add name=management_pool ranges=10.20.30.10-10.20.30.254', script)
		self.assertIn('/ip dhcp-server network add address=10.20.30.0/24 gateway=10.20.30.1 dns-server=10.20.30.1', script)
		self.assertIn('/ip dns set allow-remote-requests=yes', script)
		# The resolver is closed to the WAN.
		self.assertIn('in-interface=ether1 protocol=udp dst-port=53 action=drop', script)
		self.assertIn('src-address=10.20.30.0/24 out-interface=ether1 action=masquerade', script)

	WG = {'interfaces': [{'id': '*1', 'name': 'hasanet_vpn', 'private-key': 'PRIV/key+=', 'listen-port': '13231',
						  'mtu': '1420', 'disabled': 'false'}],
		  'peers': [{'id': '*2', 'interface': 'hasanet_vpn', 'public-key': 'PUB=', 'endpoint-address': '197.248.115.49',
					 'endpoint-port': '51820', 'allowed-address': '192.168.4.0/24,192.168.58.0/24',
					 'persistent-keepalive': '25s', 'preshared-key': ''}],
		  'addresses': [{'id': '*3', 'address': '192.168.4.4/32', 'interface': 'hasanet_vpn'}],
		  'routes': [{'id': '*4', 'dst-address': '192.168.58.0/24', 'gateway': 'hasanet_vpn',
					  'comment': 'ISP system via WireGuard'}],
		  'filter': [{'id': '*5', 'chain': 'input', 'in-interface': 'hasanet_vpn', 'action': 'accept', 'bytes': '99'}],
		  'nat': [], 'error': ''}

	def test_wireguard_tunnel_is_rebuilt_before_any_other_firewall_rule(self):
		script = self._script({**self.WAN_DHCP, 'wireguard': self.WG})
		self.assertIn('/interface wireguard add name="hasanet_vpn" private-key="PRIV/key+=" listen-port="13231" '
					  'mtu="1420" }', script)
		self.assertIn('/interface wireguard peers add interface="hasanet_vpn" public-key="PUB=" '
					  'endpoint-address="197.248.115.49" endpoint-port="51820" '
					  'allowed-address="192.168.4.0/24,192.168.58.0/24" persistent-keepalive="25s" }', script)
		self.assertIn('/ip address add address="192.168.4.4/32" interface="hasanet_vpn"', script)
		self.assertIn('/ip route add dst-address="192.168.58.0/24" gateway="hasanet_vpn" '
					  'comment="ISP system via WireGuard"', script)
		rule = '/ip firewall filter add chain="input" action="accept" in-interface="hasanet_vpn" }'
		self.assertIn(rule, script)
		self.assertNotIn('bytes', script)
		self.assertLess(script.index(rule), script.index('Portal Access [10.0.0.0/8]'))
		# A rejected line is logged and skipped; the rest of the script still runs.
		self.assertIn(':do { /interface wireguard add', script)
		ntp = script.index('/system ntp client set enabled=yes')
		self.assertLess(ntp, script.index('/interface wireguard add'))

	def test_reset_refused_when_the_tunnel_key_cant_be_read_or_the_network_clashes(self):
		from apps.network.services.network_automation import network_automation
		for wg, subnet, expected in (({**self.WG, 'error': "can't read the private key"}, '192.168.88.0/24', 'private key'),
									 (self.WG, '192.168.58.0/24', 'WireGuard')):
			with patch('apps.backups.routers.backup_router', return_value={'ok': True, 'files': {}}), \
					patch.object(network_automation, '_save_reset_backup', return_value='x'), \
					patch('apps.network.services.network_automation.MikroTikService') as svc:
				svc.return_value.read_wan_setup.return_value = {**self.WAN_DHCP, 'wireguard': wg}
				result = network_automation.factory_reset_router(self.router, subnet)
			self.assertIn(expected, result.get('error', ''), result)
			svc.return_value.factory_reset_keeping_access.assert_not_called()

	def test_wireguard_is_read_with_what_hangs_off_it(self):
		data = {
			'/interface/wireguard': [{'id': '*1', 'name': 'hasanet_vpn', 'private-key': 'K'}],
			'/interface/wireguard/peers': [{'id': '*2', 'interface': 'hasanet_vpn'}, {'id': '*9', 'interface': 'other'}],
			'/ip/address': [{'id': '*3', 'address': '192.168.4.4/32', 'interface': 'hasanet_vpn'},
							{'id': '*8', 'address': '10.0.0.1/24', 'interface': 'ether1'}],
			'/ip/route': [{'id': '*4', 'dst-address': '192.168.58.0/24', 'gateway': 'hasanet_vpn'},
						  {'id': '*5', 'dst-address': '192.168.4.4/32', 'gateway': 'hasanet_vpn', 'dynamic': 'true'},
						  {'id': '*6', 'dst-address': '0.0.0.0/0', 'gateway': '10.0.0.254'}],
			'/ip/firewall/filter': [{'id': '*7', 'chain': 'input', 'in-interface': 'hasanet_vpn'},
									{'id': '*10', 'chain': 'input', 'in-interface': 'ether1'}],
			'/ip/firewall/nat': [],
		}
		api = MagicMock()
		api.get_resource.side_effect = lambda path: MagicMock(get=MagicMock(return_value=data[path]))
		wg = MikroTikService._read_wireguard(api)
		self.assertEqual([len(wg[k]) for k in ('interfaces', 'peers', 'addresses', 'routes', 'filter', 'nat')],
						 [1, 1, 1, 1, 1, 0])
		self.assertEqual(wg['error'], '')
		data['/interface/wireguard'][0]['private-key'] = ''
		self.assertIn('sensitive', MikroTikService._read_wireguard(api)['error'])

	def test_management_subnet_is_checked(self):
		from apps.network.services.network_automation import network_automation
		ok = lambda v: network_automation.validate_management_subnet(self.router, v)
		self.assertIsNone(ok('192.168.88.0/24')[1])
		self.assertIn('like', ok('nonsense')[1])
		self.assertIn('private', ok('8.8.8.0/24')[1])
		self.assertIn('private', ok('10.0.0.0/30')[1])
		self.assertIn("WAN address", ok('192.168.56.0/24')[1])  # the router's own WAN is 192.168.56.10
		self.assertIn('hotspot', ok(self.router.hotspot_subnet)[1])

	def test_router_side_removes_hotspot_files_only_then_resets_keeping_users(self):
		files = MagicMock()
		files.call.return_value = [
			{'id': '*1', 'name': 'hotspot'}, {'id': '*2', 'name': 'hotspot/login.html'},
			{'id': '*3', 'name': 'hotspot/img/logo.png'}, {'id': '*4', 'name': 'isp-auto-backup.backup'},
			{'id': '*5', 'name': 'flash/hotspot/status.html'},
		]
		system = MagicMock()
		system.call.side_effect = Exception('connection closed')  # the router went down: fine
		api = MagicMock()
		api.get_resource.side_effect = lambda path: {'/file': files, '/system': system}[path]
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			result = service.factory_reset_keeping_access('isp-after-reset.rsc', 'SCRIPT')
		self.assertEqual(result, {'success': True, 'hotspot_files_removed': 4})
		removed = [c.kwargs['id'] for c in files.remove.call_args_list]
		self.assertEqual(sorted(removed), ['*1', '*2', '*3', '*5'])
		self.assertEqual(removed[-1], '*1')  # the folder itself last
		files.add.assert_called_once_with(name='isp-after-reset.rsc', contents='SCRIPT')
		system.call.assert_called_once_with('reset-configuration', {
			'keep-users': 'yes', 'no-defaults': 'yes', 'skip-backup': 'yes', 'run-after-reset': 'isp-after-reset.rsc'})

	def test_file_list_never_asks_for_contents(self):
		files = MagicMock()
		files.call.return_value = [{'id': '*3', 'name': 'hotspot/img/logo.png'}]
		api = MagicMock()
		api.get_resource.return_value = files
		self.assertEqual(MikroTikService._list_files(api), [{'id': '*3', 'name': 'hotspot/img/logo.png'}])
		files.call.assert_called_once_with('print', {'.proplist': '.id,name'})

	def test_file_list_survives_binary_contents(self):
		# A RouterOS that sends contents anyway: a PNG in the reply.
		files = MagicMock()
		files.call.side_effect = UnicodeDecodeError('utf-8', b'\x89PNG', 0, 1, 'invalid start byte')
		api = MagicMock()
		api.get_resource.return_value = files
		api.get_binary_resource.return_value.get.return_value = [
			{b'id': b'*3', b'name': b'hotspot/img/logo.png', b'contents': b'\x89PNG\r\n'},
		]
		self.assertEqual(MikroTikService._list_files(api), [{'id': '*3', 'name': 'hotspot/img/logo.png'}])

	def test_no_backup_no_reset(self):
		from apps.network.services.network_automation import network_automation
		with patch('apps.backups.routers.backup_router', return_value={'ok': False, 'error': 'could not connect'}), \
				patch('apps.network.services.network_automation.MikroTikService') as svc:
			result = network_automation.factory_reset_router(self.router, '192.168.88.0/24')
		self.assertIn('nothing was changed', result['error'])
		svc.return_value.factory_reset_keeping_access.assert_not_called()

	def test_records_follow_the_reset(self):
		import tempfile
		from django.test import override_settings
		from apps.network.models import ActiveSession, PPPoESecret
		from apps.network.services.network_automation import network_automation
		customer = Customer.objects.create(username='cate', service_type='pppoe')
		PPPoESecret.objects.create(customer=customer, router=self.router, username='cate', password='x',
								   profile='isp-expired', synced_to_router=True, portal_address='10.255.0.9',
								   portal_since=timezone.now())
		ActiveSession.objects.create(customer=customer, router=self.router, session_type='pppoe', session_id='*1',
									 username='cate', ip_address='10.5.60.254', start_time=timezone.now())
		with override_settings(BACKUP_DIR=tempfile.mkdtemp()), \
				patch('apps.backups.routers.backup_router', return_value={'ok': True, 'files': {'config.json': b'{}'}}), \
				patch('apps.network.services.network_automation.MikroTikService') as svc:
			svc.return_value.read_wan_setup.return_value = self.WAN_DHCP
			svc.return_value.factory_reset_keeping_access.return_value = {'success': True, 'hotspot_files_removed': 3}
			result = network_automation.factory_reset_router(self.router, '192.168.88.0/24')
		self.assertTrue(result['success'], result)
		self.router.refresh_from_db()
		self.assertEqual((self.router.provisioned, self.router.expired_portal_enabled), (False, False))
		secret = PPPoESecret.objects.get()
		self.assertEqual((secret.synced_to_router, secret.portal_address), (False, None))
		self.assertFalse(ActiveSession.objects.exists())

	def test_only_the_superadmin_with_the_name_typed(self):
		from rest_framework.test import APIClient
		url = f'/api/network/routers/{self.router.pk}/factory_reset/'
		client = APIClient()
		client.force_authenticate(Customer.objects.create_user(username='adm', password='x', role='admin', is_staff=True))
		self.assertEqual(client.post(url, {'confirm': 'Hex_POE'}, format='json').status_code, 403)
		client.force_authenticate(Customer.objects.create_superuser(username='boss', password='x'))
		self.assertEqual(client.post(url, {'confirm': 'hex'}, format='json').status_code, 400)
		res = client.post(url, {'confirm': 'Hex_POE', 'management_subnet': '8.8.8.0/24'}, format='json')
		self.assertEqual(res.status_code, 400)
		self.assertIn('private', res.data['error'])


class ProvisionAllPortsTests(TestCase):
	"""ether1 internet, ether2 management, every other port hotspot."""
	RB4011 = [{'name': n, 'type': t} for n, t in (
		('ether1', 'ether'), ('ether10', 'ether'), ('ether2', 'ether'), ('ether3', 'ether'), ('ether4', 'ether'),
		('ether5', 'ether'), ('ether6', 'ether'), ('ether7', 'ether'), ('ether8', 'ether'), ('ether9', 'ether'),
		('sfp-sfpplus1', 'ether'), ('wlan1', 'wlan'), ('hotspot_bridge', 'bridge'), ('<pppoe-cate>', 'pppoe-in'),
		('vlan90', 'vlan'),
	)]

	def test_every_physical_port_but_wan_and_management_in_port_order(self):
		from apps.network.services.network_automation import network_automation
		self.assertEqual(network_automation.provision_bridge_ports(self.RB4011), [
			'ether3', 'ether4', 'ether5', 'ether6', 'ether7', 'ether8', 'ether9', 'ether10', 'sfp-sfpplus1', 'wlan1'])

	def test_a_fixed_list_still_overrides(self):
		from django.test import override_settings
		from apps.network.services.network_automation import network_automation
		with override_settings(MIKROTIK_PROVISION_BRIDGE_PORTS=['ether3', 'wlan2']):
			self.assertEqual(network_automation.provision_bridge_ports(self.RB4011), ['ether3'])

	def test_provision_puts_them_all_on_the_hotspot_bridge(self):
		from apps.network.models import Router
		from apps.network.services.network_automation import network_automation
		router = Router.objects.create(name='RB4011', ip_address='192.168.56.20', username='u', password='p',
									   portal_url='https://portal.example.com/portal')
		with patch('apps.network.services.network_automation.MikroTikService') as svc, \
				patch('apps.billing.signals.sync_plan_to_routers.delay'):
			mikrotik = svc.return_value
			mikrotik.list_interfaces.return_value = {'success': True, 'interfaces': self.RB4011}
			mikrotik.get_provisioning_snapshot.return_value = {'success': True, 'snapshot': {}}
			try:
				network_automation.provision_router(router)
			except Exception:
				pass  # later steps against the mock are not what's tested here
		bridged = [c.args[0] for c in mikrotik.set_bridge_port.call_args_list]
		self.assertEqual(bridged[:8], ['ether3', 'ether4', 'ether5', 'ether6', 'ether7', 'ether8', 'ether9', 'ether10'])
		self.assertNotIn('ether1', bridged)
		self.assertNotIn('ether2', bridged)


class BridgePortCommentTests(TestCase):
	def _run(self, existing):
		ports = MagicMock()
		ports.get.return_value = existing
		api = MagicMock()
		api.get_resource.return_value = ports
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			self.assertTrue(service.set_bridge_port('ether3', 'hotspot_bridge', comment='ISP Billing - Hotspot (port)')['success'])
		return ports

	def test_a_moved_port_gets_its_new_bridges_comment(self):
		ports = self._run([{'id': '*1', 'interface': 'ether3', 'bridge': 'management_bridge',
							'comment': 'ISP Billing - Management (port)'}])
		ports.set.assert_called_once_with(id='*1', bridge='hotspot_bridge', comment='ISP Billing - Hotspot (port)')

	def test_already_right_is_left_alone(self):
		ports = self._run([{'id': '*1', 'interface': 'ether3', 'bridge': 'hotspot_bridge',
							'comment': 'ISP Billing - Hotspot (port)'}])
		ports.set.assert_not_called()

	def test_a_new_port_is_added_with_the_comment(self):
		ports = self._run([])
		ports.add.assert_called_once_with(interface='ether3', bridge='hotspot_bridge', comment='ISP Billing - Hotspot (port)')


@override_settings(LOADTEST_ACTIVATION_WORKERS=1)  # threads can't see a test's transaction
class LoadTestTests(TestCase):
	def setUp(self):
		from apps.network.models import Router
		self.router = Router.objects.create(name='RB951Ui', ip_address='192.168.56.17', username='admin', password='x',
											hotspot_subnet='10.5.50.0/24', pppoe_subnet='10.5.60.0/24')
		for target, kw in (('apps.billing.signals.sync_plan_to_routers.delay', {}),
						   ('apps.network.tasks.sync_plan_to_routers', {}),
						   ('apps.billing.signals.network_automation.activate_customer', {}),
						   ('apps.billing.signals.network_automation.suspend_customer', {'return_value': {'success': True}}),
						   ('apps.network.services.loadtest.SAMPLE_SECONDS', {'new': 0})):
			p = patch(target, **kw)
			self.addCleanup(p.stop)
			p.start()

	def test_params_are_bounded(self):
		from apps.network.services.loadtest import clean_params
		self.assertIsNone(clean_params({'pppoe': 20, 'hotspot': 5})[1])
		self.assertIn('between', clean_params({'pppoe': 5000})[1])
		self.assertIn('at least one', clean_params({'pppoe': 0, 'hotspot': 0})[1])
		self.assertIn('hold_max', clean_params({'churn': True, 'hold_min': 60, 'hold_max': 10})[1])

	def test_a_run_creates_accounts_through_billing_samples_and_cleans_up(self):
		from apps.billing.models import BillingPlan, Subscription
		from apps.network.models import LoadTest
		from apps.network.services import loadtest
		test = LoadTest.objects.create(router=self.router, router_name='RB951Ui',
									   params=loadtest.clean_params({'pppoe': 3, 'hotspot': 2, 'minutes': 1})[0])
		calls = {}

		def agent(method, path, **kw):
			calls[path] = kw.get('json')
			if path == '/announce':
				return {'mac': 'A4:AE:12:26:15:8C'}
			if path == '/start':
				# While the agent runs, the accounts exist and are subscribed.
				self.assertEqual(Subscription.objects.filter(customer__username__startswith='loadtest-').count(), 5)
				return {'started': 5}
			done = {'state': 'done', 'pppoe': {'target': 3, 'up': 3}, 'hotspot': {'target': 2, 'up': 1},
					'logins': {'ok': 4, 'failed': 1, 'p50_ms': 900, 'p95_ms': 2100},
					'failures': {'hotspot login refused': 1}, 'traffic': {'mbps_now': 0}}
			return done

		with patch('apps.network.services.loadtest.agent_health',
				   return_value={'reachable': True, 'problems': [], 'parent_iface': 'eth1', 'traffic_url': ''}), \
				patch('apps.network.services.loadtest._agent', side_effect=agent), \
				patch('apps.network.services.mikrotik_service.MikroTikService.get_load_metrics',
					  return_value={'success': True, 'cpu': 37, 'memory_pct': 41.0, 'ppp_active': 3, 'ppp_test': 3,
									'hotspot_active': 1, 'hotspot_test': 1}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.remove_by_prefix',
					  return_value={'success': True, 'removed': 0}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.find_bridge_host',
					  return_value={'interface': 'ether3', 'bridge': 'hotspot_bridge'}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.hotspot_pool_room',
					  return_value={'success': True, 'size': 253, 'used': 10}), \
				patch('apps.network.services.loadtest.time.sleep'):
			loadtest.run(test.pk)

		test.refresh_from_db()
		self.assertEqual(test.status, 'finished', test.error)
		self.assertEqual([a['username'] for a in calls['/start']['pppoe']], ['loadtest-p001', 'loadtest-p002', 'loadtest-p003'])
		self.assertEqual(calls['/start']['hotspot_gateway'], '10.5.50.1')
		self.assertEqual(test.timeline[0]['cpu'], 37)
		self.assertEqual((test.summary['logins_failed'], test.summary['login_p95_ms']), (1, 2100))
		# Nothing of the test is left in billing.
		self.assertFalse(Customer.objects.filter(username__startswith='loadtest-').exists())
		self.assertFalse(BillingPlan.objects.filter(name__startswith='loadtest-').exists())

	def test_unreachable_agent_fails_without_creating_anything(self):
		from apps.network.models import LoadTest
		from apps.network.services import loadtest
		test = LoadTest.objects.create(router=self.router, router_name='RB951Ui',
									   params=loadtest.clean_params({'pppoe': 2})[0])
		with patch('apps.network.services.loadtest.agent_health', return_value={'reachable': False, 'error': 'down'}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.remove_by_prefix',
					  return_value={'success': True, 'removed': 0}):
			loadtest.run(test.pk)
		test.refresh_from_db()
		self.assertEqual(test.status, 'failed')
		self.assertIn('down', test.error)
		self.assertFalse(Customer.objects.filter(username__startswith='loadtest-').exists())

	def test_test_hotspot_accounts_never_roam_to_other_routers(self):
		from apps.network.models import Router
		from apps.network.services.network_automation import network_automation
		Router.objects.create(name='Production', ip_address='192.168.58.10', username='u', password='p')
		with patch('apps.billing.signals.sync_plan_to_routers.delay'):
			plan = BillingPlan.objects.create(name='loadtest-hotspot (test 1)', service_type='hotspot', download_speed=5,
											  upload_speed=5, price=0, mikrotik_profile='loadtest-hotspot-1')
		plan.routers.set([self.router])
		customer = Customer.objects.create(username='loadtest-h001', service_type='hotspot')
		from apps.network.services.network_automation import NetworkAutomation
		touched = []
		with patch.object(network_automation, '_activate_hotspot',
						  side_effect=lambda c, p, router, m, **kw: touched.append(router.name)), \
				patch('apps.network.services.network_automation.MikroTikService'):
			# The class's own method: setUp stubs it on the shared instance.
			NetworkAutomation.activate_customer(network_automation, customer, plan)
		self.assertEqual(touched, ['RB951Ui'])

	def test_only_the_superadmin(self):
		from rest_framework.test import APIClient
		client = APIClient()
		client.force_authenticate(Customer.objects.create_user(username='adm', password='x', role='admin', is_staff=True))
		self.assertEqual(client.get('/api/network/load-tests/').status_code, 403)


	def test_agent_on_another_router_stops_before_creating_anything(self):
		from apps.network.models import LoadTest
		from apps.network.services import loadtest
		test = LoadTest.objects.create(router=self.router, router_name='RB951Ui',
									   params=loadtest.clean_params({'pppoe': 2})[0])
		with patch('apps.network.services.loadtest.agent_health',
				   return_value={'reachable': True, 'problems': [], 'parent_iface': 'eth1', 'traffic_url': ''}), \
				patch('apps.network.services.loadtest._agent', return_value={'mac': 'A4:AE:12:26:15:8C'}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.find_bridge_host', return_value=None), \
				patch('apps.network.services.mikrotik_service.MikroTikService.remove_by_prefix',
					  return_value={'success': True, 'removed': 0}), \
				patch('apps.network.services.loadtest.time.sleep'):
			loadtest.run(test.pk)
		test.refresh_from_db()
		self.assertEqual(test.status, 'failed')
		self.assertIn("isn't on RB951Ui", test.error)
		self.assertFalse(Customer.objects.filter(username__startswith='loadtest-').exists())

	@override_settings(NOTIFICATIONS_ENCRYPTION_KEY=Fernet.generate_key().decode(),
					   LOADTEST_AGENT_URL='http://env-agent:8765', LOADTEST_AGENT_TOKEN='envtoken')
	def test_agent_address_and_token_are_set_on_the_portal(self):
		from rest_framework.test import APIClient
		from apps.network.services import loadtest
		self.assertEqual(loadtest.agent_config(), ('http://env-agent:8765', 'envtoken'))  # env fallback
		client = APIClient()
		client.force_authenticate(Customer.objects.create_superuser(username='boss', password='x'))
		url = '/api/network/load-tests/agent-settings/'
		self.assertTrue(client.get(url).data['from_environment'])
		self.assertEqual(client.put(url, {'url': 'not a url'}, format='json').status_code, 400)
		res = client.put(url, {'url': 'http://192.168.56.50:8765/', 'token': 'secret-token'}, format='json')
		self.assertEqual(res.data, {'url': 'http://192.168.56.50:8765', 'token_set': True, 'from_environment': False})
		self.assertNotIn('secret-token', str(res.data))
		# A blank token on a later save keeps the stored one.
		client.put(url, {'url': 'http://192.168.56.51:8765'}, format='json')
		self.assertEqual(loadtest.agent_config(), ('http://192.168.56.51:8765', 'secret-token'))
		with patch('apps.network.services.loadtest.requests.request') as req:
			req.return_value.status_code = 200
			req.return_value.ok = True
			req.return_value.json.return_value = {'problems': []}
			loadtest.agent_health()
		self.assertEqual(req.call_args.args[1], 'http://192.168.56.51:8765/health')
		self.assertEqual(req.call_args.kwargs['headers'], {'X-Agent-Token': 'secret-token'})


	def test_more_hotspot_customers_than_the_pool_holds_stops_first(self):
		from apps.network.models import LoadTest
		from apps.network.services import loadtest
		test = LoadTest.objects.create(router=self.router, router_name='RB951Ui',
									   params=loadtest.clean_params({'hotspot': 300})[0])
		with patch('apps.network.services.loadtest.agent_health',
				   return_value={'reachable': True, 'problems': [], 'parent_iface': 'eth1', 'traffic_url': ''}), \
				patch('apps.network.services.loadtest._agent', return_value={'mac': 'A4:AE:12:26:15:8C'}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.find_bridge_host',
					  return_value={'interface': 'ether3', 'bridge': 'hotspot_bridge'}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.hotspot_pool_room',
					  return_value={'success': True, 'size': 253, 'used': 55}), \
				patch('apps.network.services.mikrotik_service.MikroTikService.remove_by_prefix',
					  return_value={'success': True, 'removed': 0}), \
				patch('apps.network.services.loadtest.time.sleep'):
			loadtest.run(test.pk)
		test.refresh_from_db()
		self.assertEqual(test.status, 'failed')
		self.assertIn('198 free address(es)', test.error)
		self.assertFalse(Customer.objects.filter(username__startswith='loadtest-').exists())

	def test_cleanup_takes_back_the_devices_leases_and_hotspot_hosts(self):
		rows = {
			'/ip/dhcp-server/lease': [{'id': '*1', 'mac-address': '02:15:7e:aa:bb:cc'},
									  {'id': '*2', 'mac-address': 'DC:A6:32:11:22:33'}],
			'/ip/hotspot/host': [{'id': '*3', 'mac-address': '02:15:7E:00:00:01'}],
		}
		resources = {}

		def resource(path):
			if path not in resources:
				resources[path] = MagicMock(**{'get.return_value': rows.get(path, [])})
			return resources[path]
		api = MagicMock()
		api.get_resource.side_effect = resource
		connection = MagicMock()
		connection.get_api.return_value = api
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			self.assertEqual(service.remove_by_prefix('loadtest-')['removed'], 2)
		resources['/ip/dhcp-server/lease'].remove.assert_called_once_with(id='*1')  # not the real device
		resources['/ip/hotspot/host'].remove.assert_called_once_with(id='*3')


class BiggerHotspotNetworkTests(TestCase):
	def _api(self, rows):
		resources = {}

		def resource(path):
			if path not in resources:
				resources[path] = MagicMock(**{'get.side_effect': lambda **kw: [
					r for r in rows.get(path, []) if all(r.get(k) == v for k, v in kw.items())]})
			return resources[path]
		api = MagicMock()
		api.get_resource.side_effect = resource
		connection = MagicMock()
		connection.get_api.return_value = api
		return connection, resources

	def test_the_gateway_address_is_changed_not_doubled(self):
		connection, res = self._api({'/ip/address': [
			{'id': '*1', 'address': '10.5.50.1/24', 'interface': 'hotspot_bridge', 'comment': 'ISP Billing - Hotspot gateway'}]})
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			service.add_interface_address('10.5.48.1/22', 'hotspot_bridge', comment='ISP Billing - Hotspot gateway')
		res['/ip/address'].set.assert_called_once_with(id='*1', address='10.5.48.1/22')
		res['/ip/address'].add.assert_not_called()

	def test_a_leftover_gateway_on_another_port_is_removed(self):
		connection, res = self._api({'/ip/address': [
			{'id': '*1', 'address': '10.5.50.1/23', 'interface': 'ether1', 'comment': 'ISP Billing - Hotspot gateway'},
			{'id': '*2', 'address': '10.5.50.1/24', 'interface': 'hotspot_bridge', 'comment': 'ISP Billing - Hotspot gateway'},
			{'id': '*3', 'address': '192.168.58.19/24', 'interface': 'ether1'}]})
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			self.assertTrue(service.add_interface_address(
				'10.5.50.1/24', 'hotspot_bridge', comment='ISP Billing - Hotspot gateway')['success'])
		res['/ip/address'].remove.assert_called_once_with(id='*1')
		res['/ip/address'].add.assert_not_called()

	def test_the_old_dhcp_network_goes(self):
		connection, res = self._api({'/ip/dhcp-server/network': [
			{'id': '*1', 'address': '10.5.50.0/24', 'gateway': '10.5.50.1'},
			{'id': '*2', 'address': '192.168.87.0/24', 'gateway': '192.168.87.1'}]})
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			service.add_dhcp_network('10.5.48.0/22', '10.5.48.1')
		res['/ip/dhcp-server/network'].add.assert_called_once_with(address='10.5.48.0/22', gateway='10.5.48.1')
		res['/ip/dhcp-server/network'].remove.assert_called_once_with(id='*1')  # not the management one

	def test_the_nat_rule_follows_the_network(self):
		connection, res = self._api({'/ip/firewall/nat': [
			{'id': '*1', 'chain': 'srcnat', 'src-address': '10.5.50.0/24', 'action': 'masquerade',
			 'comment': 'ISP Billing - Hotspot NAT'}]})
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			service.add_nat_masquerade('10.5.48.0/22', comment='ISP Billing - Hotspot NAT')
		res['/ip/firewall/nat'].set.assert_called_once_with(id='*1', **{'src-address': '10.5.48.0/22'})
		res['/ip/firewall/nat'].add.assert_not_called()

	def test_router_settings_check_the_network(self):
		from apps.network.models import Router
		from apps.network.serializers.router import RouterSerializer
		router = Router.objects.create(name='RB951Ui', ip_address='192.168.56.17', username='u', password='p',
									   hotspot_subnet='10.5.50.0/24', pppoe_subnet='10.5.60.0/24')
		def errors(**data):
			s = RouterSerializer(router, data=data, partial=True)
			return '' if s.is_valid() else str(s.errors)
		self.assertIn('Did you mean 10.5.48.0/22', errors(hotspot_subnet='10.5.50.0/22'))
		self.assertIn('overlaps the PPPoE', errors(hotspot_subnet='10.5.56.0/21'))
		self.assertIn('private', errors(hotspot_subnet='8.8.8.0/24'))
		self.assertEqual(errors(hotspot_subnet='10.5.48.0/22'), '')


class PortalWalledGardenTests(TestCase):
	"""The hotspot login page only redirects to the portal, so the portal's
	host must be walled-gardened by host name alone, and the login-page
	button must (re)add it, not only a full Provision."""

	_api = BiggerHotspotNetworkTests._api

	def test_host_is_stripped_of_scheme_path_and_port(self):
		from apps.network.services.network_automation import NetworkAutomation as S
		self.assertEqual(S.walled_garden_host('https://portal.hasanet.net/portal'), 'portal.hasanet.net')
		self.assertEqual(S.walled_garden_host('portal.hasanet.net/portal'), 'portal.hasanet.net')
		self.assertEqual(S.walled_garden_host('portal.hasanet.net:8443'), 'portal.hasanet.net')
		self.assertEqual(S.walled_garden_host('10.0.0.5'), '10.0.0.5')

	def test_our_entry_with_a_path_is_replaced_by_the_bare_host(self):
		connection, res = self._api({'/ip/hotspot/walled-garden': [
			{'id': '*1', 'dst-host': 'portal.hasanet.net/portal', 'comment': 'ISP Billing - Portal'},
			{'id': '*2', 'dst-host': 'admin.example/x', 'comment': 'someone else'}]})
		service = MikroTikService(host='127.0.0.1', username='u', password='p')
		with patch.object(service, '_get_connection', return_value=connection):
			service.add_walled_garden_host('portal.hasanet.net', comment='ISP Billing - Portal')
		res['/ip/hotspot/walled-garden'].remove.assert_called_once_with(id='*1')
		res['/ip/hotspot/walled-garden'].add.assert_called_once_with(
			**{'dst-host': 'portal.hasanet.net', 'comment': 'ISP Billing - Portal'})

	@override_settings(MIKROTIK_WALLED_GARDEN_HOSTS=['portal.hasanet.net/portal'])
	def test_login_page_sync_also_walled_gardens_the_portal(self):
		from apps.network.services.network_automation import network_automation
		router = MagicMock(portal_url='https://portal.hasanet.net/portal', ip_address='127.0.0.1',
						   username='u', password='p', port=8728, use_ssl=False)
		with patch('apps.network.services.network_automation.MikroTikService') as svc:
			svc.return_value.configure_hotspot_login_page.return_value = {'success': True}
			svc.return_value.add_walled_garden_host.return_value = {'success': True}
			result = network_automation.sync_hotspot_login_page(router)
		self.assertNotIn('walled_garden_errors', result)
		svc.return_value.add_walled_garden_host.assert_called_once_with(
			'portal.hasanet.net', comment='ISP Billing - Portal')


class RoamingRouterFailureTests(TestCase):
	"""A hotspot customer is put on every router (roaming); only the plan's
	own routers decide whether the activation -- and the payment -- succeeds."""

	def setUp(self):
		from apps.network.models import Router
		self.home = Router.objects.create(name='Home', ip_address='10.0.0.1', username='u', password='p')
		self.remote = Router.objects.create(name='Citrix 210', ip_address='192.168.4.4', username='u', password='p')
		with patch('apps.billing.signals.sync_plan_to_routers.delay'):
			self.plan = BillingPlan.objects.create(name='Daily', service_type='hotspot', download_speed=5,
												   upload_speed=5, price=50, mikrotik_profile='daily')
		self.plan.routers.set([self.home])
		self.customer = Customer.objects.create(username='0719609887_5A70', service_type='hotspot')

	def _activate(self, failing):
		from apps.network.services.network_automation import NetworkAutomation, network_automation
		touched = []

		def hotspot(c, p, router, m, **kw):
			touched.append(router.name)
			if router.name == failing:
				raise Exception('timed out')

		with patch.object(network_automation, '_activate_hotspot', side_effect=hotspot), \
				patch('apps.network.services.network_automation.MikroTikService'):
			NetworkAutomation.activate_customer(network_automation, self.customer, self.plan)
		return touched

	def test_a_roaming_router_timing_out_does_not_fail_the_activation(self):
		self.assertEqual(sorted(self._activate('Citrix 210')), ['Citrix 210', 'Home'])

	def test_a_plan_router_failing_is_fine_if_another_router_took_the_account(self):
		# A plan with no routers of its own targets every router.
		self.plan.routers.clear()
		self.assertEqual(sorted(self._activate('Citrix 210')), ['Citrix 210', 'Home'])

	def test_failing_on_every_router_still_fails(self):
		from apps.network.services.network_automation import NetworkAutomation, network_automation
		with patch.object(network_automation, '_activate_hotspot', side_effect=Exception('timed out')), \
				patch('apps.network.services.network_automation.MikroTikService'), \
				self.assertRaisesRegex(Exception, 'Home: timed out'):
			NetworkAutomation.activate_customer(network_automation, self.customer, self.plan)

	def test_a_roaming_router_known_offline_is_not_tried(self):
		with patch('apps.network.services.router_status.known_offline', side_effect=lambda r: r.name == 'Citrix 210'):
			self.assertEqual(self._activate(None), ['Home'])


class RouterDeleteTests(TestCase):
	def setUp(self):
		from apps.network.models import PPPoESecret, Router
		from rest_framework.test import APIClient
		self.router = Router.objects.create(name='old', ip_address='10.0.0.9', username='u', password='p')
		customer = Customer.objects.create(username='kim')
		PPPoESecret.objects.create(customer=customer, router=self.router, username='kim', password='x', profile='p')
		self.client = APIClient()
		self.client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, is_superuser=True))

	def test_delete_removes_the_router_and_its_accounts(self):
		from apps.network.models import PPPoESecret, Router
		resp = self.client.delete(f'/api/network/routers/{self.router.pk}/')
		self.assertEqual(resp.status_code, 204)
		self.assertFalse(Router.objects.filter(pk=self.router.pk).exists())
		self.assertFalse(PPPoESecret.objects.exists())

	def test_a_conflicting_write_is_a_409_not_a_500(self):
		from django.db import IntegrityError
		with patch('apps.network.models.Router.delete', side_effect=IntegrityError('still referenced')):
			resp = self.client.delete(f'/api/network/routers/{self.router.pk}/')
		self.assertEqual(resp.status_code, 409)
		self.assertIn('Try again', resp.data['error'])


class UnpaidHotspotSweepTests(TestCase):
	"""Hotspot devices online with no live plan are logged off; paying ones are left alone."""
	MAC = 'EA:05:AB:CA:FB:00'

	def setUp(self):
		from apps.network.models import Router
		with patch('apps.billing.signals.sync_plan_to_routers.delay'):
			self.plan = BillingPlan.objects.create(name='1 Day', service_type='hotspot', download_speed=5,
												   upload_speed=5, price='50.00', mikrotik_profile='day')
		self.router = Router.objects.create(name='Citrix', ip_address='10.0.0.1', username='u', password='p',
											is_online=True)
		self.customer = Customer.objects.create(username='0711000000_FB00', service_type='hotspot',
												hotspot_mac_address=self.MAC)
		# Creating the expired fixture subscriptions fires the expiry signal.
		suspend = patch('apps.billing.signals.network_automation.suspend_customer', return_value={'success': True})
		self.addCleanup(suspend.stop)
		suspend.start()
		mt = patch('apps.network.tasks.MikroTikService')
		self.addCleanup(mt.stop)
		self.mt = mt.start().return_value
		for name in ('disable_hotspot_user', 'set_hotspot_mac_user', 'remove_hotspot_cookie',
					 'disconnect_hotspot_session', 'disconnect_hotspot_by_mac'):
			getattr(self.mt, name).return_value = {'success': True}

	def session(self):
		from apps.network.models import ActiveSession
		return ActiveSession.objects.create(router=self.router, customer=self.customer, session_id='*1',
											session_type='hotspot', username=self.MAC, mac_address=self.MAC,
											ip_address='10.5.50.20', start_time=timezone.now())

	def sub(self, ended_minutes_ago, status='expired'):
		Subscription.objects.create(customer=self.customer, plan=self.plan, status=status,
									expiry_date=timezone.now() - timedelta(minutes=ended_minutes_ago))

	def run_sweep(self):
		from apps.network.tasks import cut_off_unpaid_hotspot_sessions
		with patch('apps.customers.signals.network_automation.activate_customer'), \
			 patch('apps.billing.signals.network_automation.activate_customer'):
			return cut_off_unpaid_hotspot_sessions()

	def test_expired_days_ago_is_cut_off(self):
		from apps.network.models import ActiveSession
		self.sub(ended_minutes_ago=3 * 24 * 60)
		self.session()
		self.assertEqual(self.run_sweep(), 1)
		self.mt.set_hotspot_mac_user.assert_called_with(self.MAC, 'default', disabled=True)
		self.mt.disconnect_hotspot_by_mac.assert_called_with(self.MAC)
		self.assertFalse(ActiveSession.objects.exists())

	def test_live_plan_on_any_account_with_the_mac_is_left_alone(self):
		self.sub(ended_minutes_ago=3 * 24 * 60)
		other = Customer.objects.create(username='0722000000_FB00', service_type='hotspot', hotspot_mac_address=self.MAC)
		with patch('apps.billing.signals.network_automation.activate_customer'):
			Subscription.objects.create(customer=other, plan=self.plan, status='active',
										expiry_date=timezone.now() + timedelta(hours=5))
		self.session()
		self.assertEqual(self.run_sweep(), 0)
		self.mt.disconnect_hotspot_session.assert_not_called()

	def test_just_expired_is_left_to_the_normal_expiry_run(self):
		self.sub(ended_minutes_ago=2)
		self.session()
		self.assertEqual(self.run_sweep(), 0)

	def test_offline_router_is_skipped(self):
		self.sub(ended_minutes_ago=3 * 24 * 60)
		self.router.is_online = False
		self.router.save()
		self.session()
		with patch('apps.network.tasks.router_status.known_offline', return_value=True):
			self.assertEqual(self.run_sweep(), 0)
