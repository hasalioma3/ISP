from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.customers.models import Customer
from apps.network.models import PPPoESecret, Router
from apps.tr069.models import CPEDevice
from apps.tr069.services.acs_service import internet_ppp, ppp_connections


def param(value):
    return {'_value': value, '_type': 'xsd:string'}


# A Huawei ONT as GenieACS stores it: a VoIP-only PPP connection first,
# the internet one second.
HUAWEI_DOC = {
    '_id': '00259E-HG8145V5-4857544301',
    'InternetGatewayDevice': {'WANDevice': {'1': {'WANConnectionDevice': {
        '1': {'WANPPPConnection': {'1': {'Username': param('voip'), 'X_HW_SERVICELIST': param('VOIP'),
                                         'Name': param('2_VOIP_R_VID_20')}}},
        '2': {'WANPPPConnection': {'1': {'Username': param('11953358@gpon'),
                                         'X_HW_SERVICELIST': param('TR069_INTERNET'),
                                         'Name': param('1_TR069_INTERNET_R_VID_10')}}},
    }}}},
}


class PppConnectionParsingTests(TestCase):
    def test_internet_connection_is_picked_not_voip(self):
        self.assertEqual(len(ppp_connections(HUAWEI_DOC)), 2)
        conn = internet_ppp(HUAWEI_DOC)
        self.assertEqual(conn['path'], 'InternetGatewayDevice.WANDevice.1.WANConnectionDevice.2.WANPPPConnection.1')
        self.assertEqual(conn['username'], '11953358@gpon')

    def test_tr181_device(self):
        doc = {'Device': {'PPP': {'Interface': {'1': {'Username': param('amina')}}}}}
        self.assertEqual(internet_ppp(doc)['path'], 'Device.PPP.Interface.1')

    def test_no_ppp(self):
        self.assertIsNone(internet_ppp({'InternetGatewayDevice': {}}))


class PushPppoeTests(TestCase):
    def setUp(self):
        self.router = Router.objects.create(name='Core', ip_address='10.0.0.1', username='u', password='p')
        self.customer = Customer.objects.create(username='amina', service_type='pppoe')
        PPPoESecret.objects.create(customer=self.customer, router=self.router, username='amina-home',
                                   password='s3cret', profile='home10')
        self.device = CPEDevice.objects.create(genieacs_device_id=HUAWEI_DOC['_id'], serial_number='4857544301',
                                               customer=self.customer)
        self.acs = patch('apps.tr069.services.pppoe.ACSService').start()
        self.addCleanup(patch.stopall)
        acs = self.acs.return_value
        acs.get_device.return_value = {'success': True, 'data': HUAWEI_DOC}
        acs.refresh_object.return_value = {'success': True, 'queued_only': False}
        acs.set_parameters.return_value = {'success': True, 'queued_only': False}

    def test_login_is_set_on_the_internet_connection(self):
        from apps.tr069.services.pppoe import push_pppoe
        result = push_pppoe(self.device)
        self.assertTrue(result['success'], result)
        path = 'InternetGatewayDevice.WANDevice.1.WANConnectionDevice.2.WANPPPConnection.1'
        self.acs.return_value.refresh_object.assert_called_once_with(self.device.genieacs_device_id,
                                                                     'InternetGatewayDevice.WANDevice')
        self.acs.return_value.set_parameters.assert_called_once_with(self.device.genieacs_device_id, [
            [f'{path}.Username', 'amina-home', 'xsd:string'],
            [f'{path}.Password', 's3cret', 'xsd:string'],
            [f'{path}.Enable', True, 'xsd:boolean'],
        ], wait_for_execution=True)
        self.device.refresh_from_db()
        self.assertEqual((self.device.pppoe_username, self.device.pppoe_push_error), ('amina-home', ''))
        self.assertIsNotNone(self.device.pppoe_pushed_at)

    def test_unreachable_device_gets_the_change_queued(self):
        # Behind NAT the ACS can't knock: the WAN tree from earlier
        # check-ins is used and the change waits for the next one.
        from apps.tr069.services.pppoe import push_pppoe
        self.acs.return_value.refresh_object.return_value = {'success': True, 'queued_only': True}
        self.acs.return_value.set_parameters.return_value = {'success': True, 'queued_only': True}
        result = push_pppoe(self.device)
        self.assertTrue(result['success'], result)
        self.assertTrue(result['queued_only'])
        self.assertFalse(self.acs.return_value.set_parameters.call_args.kwargs['wait_for_execution'])

    def test_unreachable_device_with_unknown_wan_is_reported(self):
        from apps.tr069.services.pppoe import push_pppoe
        self.acs.return_value.refresh_object.return_value = {'success': True, 'queued_only': True}
        self.acs.return_value.get_device.return_value = {'success': True, 'data': {'InternetGatewayDevice': {}}}
        result = push_pppoe(self.device)
        self.assertFalse(result['success'])
        self.acs.return_value.set_parameters.assert_not_called()
        self.device.refresh_from_db()
        self.assertIn('next check-in', self.device.pppoe_push_error)

    def test_device_without_ppp_connection(self):
        from apps.tr069.services.pppoe import push_pppoe
        self.acs.return_value.get_device.return_value = {'success': True, 'data': {'InternetGatewayDevice': {}}}
        result = push_pppoe(self.device)
        self.assertFalse(result['success'])
        self.assertIn('no PPPoE internet connection', result['error'])

    def test_technician_can_push(self):
        tech = Customer.objects.create_user(username='tech', password='x', role='technician', is_staff=True)
        client = APIClient()
        client.force_authenticate(tech)
        res = client.post(f'/api/tr069/devices/{self.device.pk}/push_pppoe/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(client.post(f'/api/tr069/devices/{self.device.pk}/factory_reset/').status_code, 403)

    def test_changing_the_login_queues_a_push_to_the_router(self):
        from apps.network.services.network_automation import network_automation
        with patch.object(network_automation, 'push_pppoe_secret', return_value={'success': True}), \
                patch('apps.tr069.tasks.push_pppoe_for_customer.delay') as queued, \
                self.captureOnCommitCallbacks(execute=True):
            network_automation.update_pppoe_credentials(self.customer, 'amina2', 'n3w')
        queued.assert_called_once_with(self.customer.pk)


class SyncLinksByPppoeLoginTests(TestCase):
    def test_unlinked_device_finds_its_customer(self):
        from apps.tr069.tasks import sync_cpe_devices
        router = Router.objects.create(name='Core', ip_address='10.0.0.1', username='u', password='p')
        customer = Customer.objects.create(username='otieno', service_type='pppoe')
        PPPoESecret.objects.create(customer=customer, router=router, username='11953358@gpon', password='x',
                                   profile='home10')
        doc = {**HUAWEI_DOC, '_deviceId': {'_SerialNumber': '4857544301', '_Manufacturer': 'Huawei',
                                           '_ProductClass': 'HG8145V5'},
               '_lastInform': timezone.now().isoformat()}
        with patch('apps.tr069.tasks.ACSService') as acs:
            acs.return_value.list_devices.return_value = {'success': True, 'data': [doc]}
            self.assertEqual(sync_cpe_devices(), 1)
        device = CPEDevice.objects.get()
        self.assertEqual((device.customer_id, device.brand, device.pppoe_username, device.is_online),
                         (customer.pk, 'huawei', '11953358@gpon', True))


class ConnectionRequestLoginTests(TestCase):
    def _sync(self):
        from apps.tr069.tasks import sync_cpe_devices
        doc = {**HUAWEI_DOC, '_deviceId': {'_SerialNumber': '4857544301'}, '_lastInform': timezone.now().isoformat()}
        with patch('apps.tr069.tasks.ACSService') as acs:
            acs.return_value.list_devices.return_value = {'success': True, 'data': [doc]}
            acs.return_value.set_parameters.return_value = {'success': True}
            sync_cpe_devices()
            sync_cpe_devices()
        return acs.return_value.set_parameters

    def test_set_once_on_each_device(self):
        from django.test import override_settings
        with override_settings(ACS_CR_USERNAME='cr', ACS_CR_PASSWORD='cr-secret'):
            set_parameters = self._sync()
        set_parameters.assert_called_once_with(HUAWEI_DOC['_id'], [
            ['InternetGatewayDevice.ManagementServer.ConnectionRequestUsername', 'cr', 'xsd:string'],
            ['InternetGatewayDevice.ManagementServer.ConnectionRequestPassword', 'cr-secret', 'xsd:string'],
        ], wait_for_execution=False)
        self.assertIsNotNone(CPEDevice.objects.get().connection_request_set_at)

    def test_nothing_without_configured_login(self):
        from django.test import override_settings
        with override_settings(ACS_CR_USERNAME='', ACS_CR_PASSWORD=''):
            self._sync().assert_not_called()


class DeviceIdEscapingTests(TestCase):
    def test_escapes_inside_the_device_id_survive_the_url(self):
        from apps.tr069.services.acs_service import ACSService
        with patch('apps.tr069.services.acs_service.requests.request') as request:
            request.return_value.ok = True
            request.return_value.content = b''
            request.return_value.status_code = 200
            ACSService().reboot('E48D8C-RB951Ui%2D2HnD-HF70987V316')
        url = request.call_args[0][1]
        self.assertTrue(url.endswith('/devices/E48D8C-RB951Ui%252D2HnD-HF70987V316/tasks'), url)


class PushNeedsARealLoginTests(TestCase):
    def test_customer_without_a_pppoe_secret_gets_nothing_pushed(self):
        from apps.tr069.services.pppoe import push_pppoe
        customer = Customer.objects.create(username='nosecret', service_type='pppoe')
        device = CPEDevice.objects.create(genieacs_device_id='X-1', serial_number='S1', customer=customer)
        with patch('apps.tr069.services.pppoe.ACSService') as acs:
            result = push_pppoe(device)
        self.assertFalse(result['success'])
        self.assertIn('no PPPoE account', result['error'])
        acs.return_value.set_parameters.assert_not_called()


class StalePushIsCancelledTests(TestCase):
    def test_an_older_queued_login_push_is_cancelled_first(self):
        from apps.tr069.services.pppoe import push_pppoe
        router = Router.objects.create(name='Core', ip_address='10.0.0.1', username='u', password='p')
        customer = Customer.objects.create(username='tik', service_type='pppoe')
        PPPoESecret.objects.create(customer=customer, router=router, username='tik', password='pw', profile='p')
        device = CPEDevice.objects.create(genieacs_device_id=HUAWEI_DOC['_id'], serial_number='S2', customer=customer)
        with patch('apps.tr069.services.pppoe.ACSService') as svc:
            acs = svc.return_value
            acs.get_device.return_value = {'success': True, 'data': HUAWEI_DOC}
            acs.refresh_object.return_value = {'success': True, 'queued_only': True}
            acs.set_parameters.return_value = {'success': True, 'queued_only': True}
            acs.delete_task.return_value = {'success': True}
            acs.pending_tasks.return_value = {'success': True, 'data': [
                {'_id': 'old-push', 'name': 'setParameterValues', 'parameterValues': [
                    ['InternetGatewayDevice.WANDevice.1.WANConnectionDevice.2.WANPPPConnection.1.Username', 'cate', 'xsd:string']]},
                {'_id': 'wifi', 'name': 'setParameterValues', 'parameterValues': [
                    ['InternetGatewayDevice.LANDevice.1.WLANConfiguration.1.SSID', 'x', 'xsd:string']]},
                {'_id': 'refresh', 'name': 'refreshObject'},
            ]}
            result = push_pppoe(device)
        self.assertTrue(result['success'], result)
        acs.delete_task.assert_called_once_with('old-push')
