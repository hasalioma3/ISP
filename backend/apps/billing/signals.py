
from django.db.models.signals import post_save, post_delete, m2m_changed
from django.db import transaction
from django.utils import timezone
from django.dispatch import receiver
from apps.billing.models import BillingPlan
from apps.network.tasks import sync_plan_to_routers, reconcile_plan_fup
import logging

logger = logging.getLogger(__name__)


def _queue_plan_sync(plan_id):
    try:
        sync_plan_to_routers.delay(plan_id)
    except Exception:
        logger.exception("Could not queue router sync for billing plan %s", plan_id)

@receiver(post_save, sender=BillingPlan)
def sync_plan_on_save(sender, instance, created, **kwargs):
    """
    Trigger sync when plan details change -- including on creation. This
    runs async (.delay()), so by the time a worker actually picks it up,
    any M2M `routers` set via the same request's serializer.save() is
    already committed; there's no real timing hazard to defer for. Skipping
    this on creation used to mean a brand-new plan's PPP/Hotspot profile
    never got pushed to any router until it was edited at least once --
    silently breaking activation for every customer assigned to it in the
    meantime (see sync_plan_to_routers' router-selection fallback for the
    other half of this: a plan with no routers explicitly assigned needs
    the same "fall back to all active routers" treatment activate_customer
    already has).
    """
    transaction.on_commit(lambda: _queue_plan_sync(instance.id))
    if not created:
        # A FUP removed or its limit raised: lift it from whoever is now
        # under the new limit (see reconcile_plan_fup). Cheap no-op when
        # nobody on the plan is throttled.
        transaction.on_commit(lambda: _queue_fup_reconcile(instance.id))


def _queue_fup_reconcile(plan_id):
    try:
        reconcile_plan_fup.delay(plan_id)
    except Exception:
        logger.exception("Could not queue FUP reconcile for billing plan %s", plan_id)

@receiver(m2m_changed, sender=BillingPlan.routers.through)
def sync_plan_on_routers_change(sender, instance, action, **kwargs):
    """
    Trigger sync when routers are added/removed
    """
    if action in ["post_add", "post_remove", "post_clear"]:
        transaction.on_commit(lambda: _queue_plan_sync(instance.id))

from apps.billing.models import Subscription
from apps.network.services.network_automation import network_automation

@receiver(post_save, sender=Subscription)
def sync_subscription_on_save(sender, instance, created, **kwargs):
    """
    Trigger network automation when a Subscription is created or updated,
    and keep Customer.status in sync with it -- Customer has no expiry of
    its own, so this is the only place that status reflects reality. Only
    applied when this is the customer's most recent subscription, so an
    older one expiring can't clobber a newer active one's status.
    """
    is_latest = not Subscription.objects.filter(
        customer=instance.customer, created_at__gt=instance.created_at
    ).exists()

    if instance.status == 'active' and not instance.is_expired:
        try:
            network_automation.activate_customer(instance.customer, instance.plan)
        except Exception as e:
            # Paid plans are recorded even if a router can't be reached
            # (apps.billing.activation); anything else still fails.
            from apps.billing import activation
            if not activation.defer(instance, e):
                raise
        if is_latest and instance.customer.status != 'active':
            instance.customer.status = 'active'
            instance.customer.save(update_fields=['status'])
    elif instance.status in ['expired', 'cancelled', 'suspended'] and Subscription.objects.filter(
        customer=instance.customer, status='active', expiry_date__gt=timezone.now()
    ).exclude(pk=instance.pk).exists():
        # An older subscription ending while the customer already holds a
        # renewed one: they must stay connected and stay 'active'. Before
        # this check the old one's expiry suspended them on the router, and
        # (depending on which row was newest) marked them expired.
        if instance.customer.status != 'active':
            instance.customer.status = 'active'
            instance.customer.save(update_fields=['status'])
    elif instance.status in ['expired', 'cancelled', 'suspended']:
        # Best-effort: the subscription is genuinely expired/cancelled
        # regardless of whether the router happens to be reachable right
        # now, so a suspend failure is logged, not raised -- letting it
        # raise here would roll back this very save() and leave the
        # subscription stuck 'active' forever, retried every minute by
        # check_expired_subscriptions with no way to ever succeed.
        # A plan that ran out parks PPPoE customers on the renewal portal
        # (where the router has it on); cancelled/suspended ones are cut off.
        result = network_automation.suspend_customer(instance.customer, portal=instance.status == 'expired')
        if not result.get('success'):
            logger.error(f"Failed to suspend {instance.customer.username} on expiry: {result.get('error')}")
        if is_latest:
            new_status = 'suspended' if instance.status == 'cancelled' else instance.status
            if instance.customer.status != new_status:
                instance.customer.status = new_status
                instance.customer.save(update_fields=['status'])


@receiver(post_delete, sender=Subscription)
def suspend_on_subscription_delete(sender, instance, **kwargs):
    """
    Deleting a subscription must cut access too, otherwise the router user
    stays enabled. Skipped if the customer still has another live one.
    """
    from django.utils import timezone
    from apps.customers.models import Customer
    customer = Customer.objects.filter(pk=instance.customer_id).first()
    if customer is None:
        return
    still_active = Subscription.objects.filter(
        customer=customer, status='active', expiry_date__gt=timezone.now()
    ).exists()
    if still_active:
        return
    result = network_automation.suspend_customer(customer)
    if not result.get('success'):
        logger.error(f"Failed to suspend {customer.username} after subscription delete: {result.get('error')}")
    if customer.status == 'active':
        customer.status = 'suspended'
        customer.save(update_fields=['status'])
