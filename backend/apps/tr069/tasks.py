import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .models import CPEDevice
from .services.acs_service import ACSService

logger = logging.getLogger('tr069')

ONLINE_THRESHOLD = timedelta(hours=1)


def _brand_from_manufacturer(manufacturer):
    m = (manufacturer or '').lower()
    if 'huawei' in m:
        return 'huawei'
    if 'tenda' in m:
        return 'tenda'
    if 'tp-link' in m or 'tplink' in m:
        return 'tplink'
    return 'other'


def _queue_connection_request_login(doc):
    """
    Queue our connection-request username/password onto a device (runs at
    its next check-in). A device never reports its own password, so until
    GenieACS has set one itself it can't knock on the device and every
    action waits up to a whole inform interval. Returns True if queued.
    """
    from django.conf import settings
    if not (settings.ACS_CR_USERNAME and settings.ACS_CR_PASSWORD):
        return False
    root = 'Device' if 'Device' in doc and 'InternetGatewayDevice' not in doc else 'InternetGatewayDevice'
    result = ACSService().set_parameters(doc['_id'], [
        [f'{root}.ManagementServer.ConnectionRequestUsername', settings.ACS_CR_USERNAME, 'xsd:string'],
        [f'{root}.ManagementServer.ConnectionRequestPassword', settings.ACS_CR_PASSWORD, 'xsd:string'],
    ], wait_for_execution=False)
    if not result['success']:
        logger.warning(f"Could not queue the connection-request login for {doc['_id']}: {result.get('error')}")
    return result['success']


@shared_task
def sync_cpe_devices():
    """
    Pull the device list from GenieACS and update/create CPEDevice rows:
    last inform (online = within the hour), model, firmware, and the
    PPPoE login each device is set to. A device GenieACS has seen that we
    don't know yet is created unlinked -- and linked straight away when its
    PPPoE login is a customer's (an already-installed router finds its
    owner by itself); otherwise an admin links it on the CPE page.

    Only the fields used here are fetched (projection), not each device's
    whole parameter tree.
    """
    from apps.network.models import PPPoESecret

    from .services.acs_service import internet_ppp

    result = ACSService().list_devices(projection=[
        '_id', '_deviceId', '_lastInform',
        'InternetGatewayDevice.DeviceInfo.SoftwareVersion', 'Device.DeviceInfo.SoftwareVersion',
        'InternetGatewayDevice.WANDevice', 'Device.PPP.Interface',
    ])
    if not result['success']:
        logger.error(f"sync_cpe_devices: failed to list devices from ACS: {result.get('error')}")
        return 0

    now = timezone.now()
    synced = linked = 0
    for doc in result.get('data') or []:
        device_id = doc.get('_id')
        if not device_id:
            continue

        device_info = doc.get('_deviceId', {}) or {}
        last_inform = None
        if doc.get('_lastInform'):
            try:
                last_inform = timezone.datetime.fromisoformat(doc['_lastInform'].replace('Z', '+00:00'))
            except (ValueError, AttributeError):
                last_inform = None
        software = ''
        for root in ('InternetGatewayDevice', 'Device'):
            value = (((doc.get(root) or {}).get('DeviceInfo') or {}).get('SoftwareVersion') or {})
            if isinstance(value, dict) and value.get('_value'):
                software = str(value['_value'])
        ppp = internet_ppp(doc)

        defaults = {
            'serial_number': device_info.get('_SerialNumber', '') or '',
            'manufacturer': device_info.get('_Manufacturer', '') or '',
            'model_name': device_info.get('_ProductClass', '') or '',
            'brand': _brand_from_manufacturer(device_info.get('_Manufacturer')),
            'last_inform': last_inform,
            'is_online': bool(last_inform and (now - last_inform) < ONLINE_THRESHOLD),
        }
        if software:
            defaults['software_version'] = software
        if ppp and ppp['username']:
            defaults['pppoe_username'] = ppp['username']
        device, _ = CPEDevice.objects.update_or_create(genieacs_device_id=device_id, defaults=defaults)
        synced += 1
        if device.connection_request_set_at is None and _queue_connection_request_login(doc):
            device.connection_request_set_at = now
            device.save(update_fields=['connection_request_set_at', 'updated_at'])

        if not device.customer_id and device.pppoe_username:
            secret = PPPoESecret.objects.filter(username=device.pppoe_username).select_related('customer').first()
            if secret and not CPEDevice.objects.filter(customer=secret.customer).exists():
                device.customer = secret.customer
                device.save(update_fields=['customer', 'updated_at'])
                linked += 1
                logger.info(f"sync_cpe_devices: {device.serial_number} linked to {secret.customer.username} "
                            f"by its PPPoE login")

    logger.info(f"sync_cpe_devices: synced {synced} devices, linked {linked}")
    return synced


@shared_task
def push_pppoe_for_customer(customer_id):
    """After a customer's PPPoE login changes: give it to their router."""
    from .services.pppoe import push_pppoe
    device = CPEDevice.objects.filter(customer_id=customer_id).select_related('customer').first()
    if device is None:
        return None
    result = push_pppoe(device)
    if not result['success']:
        logger.warning(f"PPPoE push to {device.serial_number} failed: {result.get('error')}")
    return result
