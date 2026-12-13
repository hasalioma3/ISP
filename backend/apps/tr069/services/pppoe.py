"""
Pushing a customer's PPPoE login to their router over TR-069, so a
technician never types it into the device.
"""
import logging

from django.utils import timezone

from .acs_service import ACSService, internet_ppp, wan_root

logger = logging.getLogger('tr069')


def customer_pppoe_login(customer):
    """The login the customer's PPPoE secret has on the MikroTik -- the
    same fallback _activate_pppoe uses when it creates one."""
    from apps.network.models import PPPoESecret
    secret = PPPoESecret.objects.filter(customer=customer).first()
    if secret:
        return secret.username, secret.password
    return (customer.pppoe_username or customer.username), (customer.pppoe_password or customer.username)


def push_pppoe(device):
    """
    Set the device's internet PPPoE login to its customer's. Three steps:
    re-read the WAN subtree (so we know the device's current connections),
    pick the internet PPP connection, set Username/Password/Enable on it.

    A device must already have a PPPoE internet connection (factory/ISP
    default, or created once by hand): creating one remotely means
    vendor-specific VLAN/binding parameters, which differ per model.
    Returns {'success', 'message'|'error', 'queued_only'}.
    """
    def fail(error):
        device.pppoe_push_error = error[:255]
        device.save(update_fields=['pppoe_push_error', 'updated_at'])
        return {'success': False, 'error': error}

    if not device.customer_id:
        return fail('Link the device to a customer first.')
    # Only a login that really exists on a MikroTik is pushed. Without a
    # PPPoE secret, customer_pppoe_login falls back to a made-up one
    # (username as password), and pushing that replaces the router's
    # working login with one no server accepts -- the router drops
    # offline and can't be reached to undo it.
    from apps.network.models import PPPoESecret
    if not PPPoESecret.objects.filter(customer_id=device.customer_id).exists():
        return fail(f"{device.customer.username} has no PPPoE account on any router yet, so there's no "
                    f"login to give the device. Activate their PPPoE plan first.")
    username, password = customer_pppoe_login(device.customer)
    acs = ACSService()

    found = acs.get_device(device.genieacs_device_id)
    if not found['success'] or not found.get('data'):
        return fail(f"GenieACS doesn't know this device: {found.get('error') or 'not found'}")
    _, subtree = wan_root(found['data'])
    refreshed = acs.refresh_object(device.genieacs_device_id, subtree)
    if not refreshed['success']:
        return fail(f"Could not read the device's WAN settings: {refreshed.get('error')}")

    # A router behind a MikroTik's NAT (the usual customer router: a
    # private PPPoE address) can always reach the ACS, but the ACS can't
    # knock on it -- so "didn't answer just now" is the normal case, not
    # an error. Then the WAN tree GenieACS already holds from earlier
    # check-ins is used and the change is queued for the next one (within
    # the inform interval); the refresh above stays queued too, so if the
    # tree wasn't known yet it will be after that check-in.
    unreachable = refreshed.get('queued_only')
    if not unreachable:
        found = acs.get_device(device.genieacs_device_id)
    conn = internet_ppp((found.get('data') or {}) if found['success'] else {})
    if not conn and unreachable:
        return fail("GenieACS can't reach the device to ask now (normal behind NAT), and doesn't know its "
                    "WAN settings yet. They're read at its next check-in (within 5 minutes); push again "
                    "after that.")
    if not conn:
        return fail('This device has no PPPoE internet connection to set. Create one on it once (PPPoE, with '
                    'the right VLAN), then push again.')

    # A push queued earlier for a router that was offline (e.g. another
    # customer's login, before the device was re-linked) is still waiting
    # in GenieACS and would be applied at the next check-in too -- possibly
    # after this one, leaving the old login. Only our own PPPoE-login
    # tasks are cancelled, nothing else queued for the device.
    _cancel_pending_pppoe_pushes(acs, device.genieacs_device_id)

    result = acs.set_parameters(device.genieacs_device_id, [
        [f"{conn['path']}.Username", username, 'xsd:string'],
        [f"{conn['path']}.Password", password, 'xsd:string'],
        [f"{conn['path']}.Enable", True, 'xsd:boolean'],
    ], wait_for_execution=not unreachable)
    if not result['success']:
        return fail(f"The device refused the change: {result.get('error')}")
    device.pppoe_username = username
    device.pppoe_pushed_at = timezone.now()
    device.pppoe_push_error = ''
    device.save(update_fields=['pppoe_username', 'pppoe_pushed_at', 'pppoe_push_error', 'updated_at'])
    logger.info('PPPoE login %s pushed to %s (%s)', username, device.serial_number, conn['path'])
    if result.get('queued_only'):
        return {'success': True, 'queued_only': True,
                'message': f'Queued: {username} is set on {conn["path"]} at the next contact.'}
    return {'success': True, 'queued_only': False, 'message': f'{username} set on the device; it redials now.'}


def _cancel_pending_pppoe_pushes(acs, device_id):
    pending = acs.pending_tasks(device_id)
    if not pending.get('success'):
        return 0
    cancelled = 0
    for task in pending.get('data') or []:
        if task.get('name') != 'setParameterValues':
            continue
        names = [str(v[0]) for v in task.get('parameterValues') or [] if v]
        if any(n.endswith('.Username') and ('PPP' in n) for n in names):
            if acs.delete_task(task.get('_id')).get('success'):
                cancelled += 1
    if cancelled:
        logger.info('Cancelled %d earlier PPPoE push(es) still queued for %s', cancelled, device_id)
    return cancelled
