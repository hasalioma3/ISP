"""
Talks to GenieACS's NBI (Northbound Interface) over HTTP -- modeled on
apps.notifications.services.whatsapp_service.WhatsAppService: one shared
sidecar base URL from settings (not per-device credentials, like
MikroTikService -- there's one ACS, not one per device), same
never-raises, {'success': bool, ...} contract used everywhere else in this
codebase. NBI is internal-only (no auth of its own, no published port) --
same network-isolation-as-access-control pattern as the WhatsApp sidecar.
"""
import json
import logging

from urllib.parse import quote

import requests
from django.conf import settings

logger = logging.getLogger('tr069')


class ACSService:
    def __init__(self):
        self.base_url = settings.ACS_NBI_URL.rstrip('/')

    def _request(self, method, path, **kwargs):
        try:
            response = requests.request(method, f'{self.base_url}{path}', timeout=kwargs.pop('timeout', 30), **kwargs)
            if response.ok:
                # GenieACS returns an empty body for some 200s (e.g. a
                # successful connection-request task) -- never raise just
                # because there's nothing to parse.
                data = response.json() if response.content else None
                return {'success': True, 'data': data, 'status_code': response.status_code}
            return {'success': False, 'error': response.text or f'HTTP {response.status_code}', 'status_code': response.status_code}
        except requests.exceptions.RequestException as e:
            logger.error(f"ACS NBI {method} {path} failed: {e}")
            return {'success': False, 'error': str(e), 'data': None}

    def list_devices(self, query=None, projection=None):
        """query is a dict (MongoDB-style filter), e.g. {'_deviceId._SerialNumber': 'ABC123'}."""
        params = {}
        if query:
            params['query'] = json.dumps(query)
        if projection:
            params['projection'] = ','.join(projection)
        return self._request('GET', '/devices/', params=params)

    def get_device(self, device_id):
        result = self.list_devices(query={'_id': device_id})
        if result['success']:
            result['data'] = result['data'][0] if result['data'] else None
        return result

    def _create_task(self, device_id, task, wait_for_execution=True):
        """
        wait_for_execution=True issues a connection request so the task
        runs now (while the admin is waiting on it in the UI) instead of
        sitting queued until the device's next periodic inform (which
        could be hours away) -- GenieACS returns 200 if it actually ran,
        202 if it only got queued (device didn't respond to the connection
        request in time, e.g. it's offline or behind NAT weirdness).
        """
        params = {}
        if wait_for_execution:
            params = {'connection_request': '', 'timeout': 10000}
        # The ID goes into the URL path, so it's escaped in full: GenieACS
        # IDs already contain %-escapes of their own (a '-' in the product
        # class is stored as '%2D', e.g. 'E48D8C-RB951Ui%2D2HnD-HF7...'),
        # and sent raw GenieACS would decode them and look up a device that
        # doesn't exist -- every task on such a device failing "not found".
        result = self._request(
            'POST', f'/devices/{quote(device_id, safe="")}/tasks', params=params, json=task, timeout=15,
        )
        if result['success']:
            result['queued_only'] = result.get('status_code') == 202
        return result

    def pending_tasks(self, device_id):
        """Tasks GenieACS still holds for the device (queued for its next
        check-in, or retrying after a fault)."""
        return self._request('GET', '/tasks/', params={'query': json.dumps({'device': device_id})})

    def delete_task(self, task_id):
        return self._request('DELETE', f'/tasks/{quote(str(task_id), safe="")}')

    def reboot(self, device_id):
        return self._create_task(device_id, {'name': 'reboot'})

    def factory_reset(self, device_id):
        return self._create_task(device_id, {'name': 'factoryReset'})

    def set_wifi(self, device_id, ssid, password, wlan_index=1):
        """
        Standard TR-098 data model paths -- work on most Huawei/Tenda/
        TP-Link devices as-is, but some firmware exposes WiFi under
        vendor-specific paths instead/also (X_HW_*, X_TP_* extensions).
        Treat this as the default; devices that don't apply the change
        need a GenieACS provision/preset calibrated against their actual
        parameter tree (see get_device's raw parameter dump).
        """
        base = f'InternetGatewayDevice.LANDevice.1.WLANConfiguration.{wlan_index}'
        return self._create_task(device_id, {
            'name': 'setParameterValues',
            'parameterValues': [
                [f'{base}.SSID', ssid, 'xsd:string'],
                [f'{base}.PreSharedKey.1.PreSharedKey', password, 'xsd:string'],
                [f'{base}.KeyPassphrase', password, 'xsd:string'],
            ],
        })

    def get_diagnostics(self, device_id):
        """Pulls the handful of parameters useful for a support-facing
        diagnostics panel -- connected hosts, uptime. Return value may be
        incomplete per-brand; the UI should render whatever came back
        rather than assume every field is present."""
        return self._create_task(device_id, {
            'name': 'getParameterValues',
            'parameterNames': [
                'InternetGatewayDevice.DeviceInfo.UpTime',
                'InternetGatewayDevice.LANDevice.1.Hosts.HostNumberOfEntries',
                'InternetGatewayDevice.WANDevice.1.WANConnectionDevice.1.WANIPConnection.1.ExternalIPAddress',
            ],
        })

    def push_firmware(self, device_id, file_name):
        """file_name must already be uploaded to GenieACS (see
        upload_firmware) before this is called."""
        return self._create_task(device_id, {'name': 'download', 'file': file_name})

    def upload_firmware(self, file_name, content, oui, product_class, version):
        try:
            response = requests.put(
                f'{self.base_url}/files/{file_name}',
                data=content,
                headers={
                    'fileType': '1 Firmware Upgrade Image',
                    'oui': oui,
                    'productClass': product_class,
                    'version': version,
                },
                timeout=120,
            )
            if response.ok:
                return {'success': True}
            return {'success': False, 'error': response.text or f'HTTP {response.status_code}'}
        except requests.exceptions.RequestException as e:
            logger.error(f"ACS firmware upload failed: {e}")
            return {'success': False, 'error': str(e)}

    def refresh_object(self, device_id, object_name):
        """Re-read a subtree from the device (GenieACS only knows what it
        has been asked for)."""
        return self._create_task(device_id, {'name': 'refreshObject', 'objectName': object_name})

    def set_parameters(self, device_id, values, wait_for_execution=True):
        return self._create_task(device_id, {'name': 'setParameterValues', 'parameterValues': values},
                                 wait_for_execution=wait_for_execution)


# --- PPPoE login on the device's internet WAN -------------------------------
#
# A GenieACS device document mirrors the device's parameter tree: objects
# are dicts, instances are keyed "1", "2", ..., and a parameter is a dict
# holding its "_value". Devices speak one of two data models: TR-098
# (InternetGatewayDevice..., most Huawei ONTs/routers, TP-Link, Tenda) or
# TR-181 (Device..., newer firmware).

def _instances(obj):
    if not isinstance(obj, dict):
        return []
    return sorted(((k, v) for k, v in obj.items() if k.isdigit() and isinstance(v, dict)), key=lambda kv: int(kv[0]))


def _value(obj, name):
    param = obj.get(name) if isinstance(obj, dict) else None
    return param.get('_value') if isinstance(param, dict) else None


def wan_root(doc):
    """(data model root, subtree to refresh to see the PPP connections)."""
    if isinstance(doc, dict) and 'Device' in doc and 'InternetGatewayDevice' not in doc:
        return 'Device', 'Device.PPP.Interface'
    return 'InternetGatewayDevice', 'InternetGatewayDevice.WANDevice'


def ppp_connections(doc):
    """Every PPP connection in a device document: [{path, username, label}]."""
    out = []
    igd = (doc or {}).get('InternetGatewayDevice')
    for wi, wan in _instances((igd or {}).get('WANDevice')):
        for ci, cdev in _instances(wan.get('WANConnectionDevice')):
            for pi, ppp in _instances(cdev.get('WANPPPConnection')):
                label = ' '.join(str(_value(ppp, n) or '') for n in ('X_HW_SERVICELIST', 'Name', 'ConnectionType'))
                out.append({'path': f'InternetGatewayDevice.WANDevice.{wi}.WANConnectionDevice.{ci}.WANPPPConnection.{pi}',
                            'username': _value(ppp, 'Username') or '', 'label': label})
    dev = (doc or {}).get('Device')
    for ii, iface in _instances(((dev or {}).get('PPP') or {}).get('Interface')):
        out.append({'path': f'Device.PPP.Interface.{ii}', 'username': _value(iface, 'Username') or '',
                    'label': str(_value(iface, 'Alias') or _value(iface, 'Name') or '')})
    return out


def internet_ppp(doc):
    """The PPP connection that carries internet: one labelled INTERNET
    (e.g. Huawei's "TR069_INTERNET" service list), never a TR-069/VoIP/
    IPTV-only one; else the first."""
    conns = ppp_connections(doc)
    for c in conns:
        if 'INTERNET' in c['label'].upper():
            return c
    for c in conns:
        if not any(tag in c['label'].upper() for tag in ('VOIP', 'IPTV', 'OTHER')) and 'TR069' not in c['label'].upper():
            return c
    return conns[0] if conns else None
