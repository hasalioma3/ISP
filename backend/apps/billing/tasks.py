"""
Celery tasks for billing automation
"""
from celery import shared_task
from django.utils import timezone
from apps.billing.models import Subscription
from apps.network.services.network_automation import network_automation
import logging

logger = logging.getLogger('apps.billing')


@shared_task
def check_expired_subscriptions():
    """
    Check for expired subscriptions and suspend network access
    Runs every hour via Celery Beat
    """
    logger.info("Checking for expired subscriptions...")
    
    # Find expired subscriptions that are still marked as active
    expired_subscriptions = Subscription.objects.filter(
        status='active',
        expiry_date__lte=timezone.now()
    )
    
    count = 0
    for subscription in expired_subscriptions:
        try:
            # Update subscription status
            subscription.status = 'expired'
            subscription.save()
            
            # Suspend network access
            result = network_automation.suspend_customer(subscription.customer, portal=True)
            
            if result['success']:
                logger.info(f"Suspended customer: {subscription.customer.username}")
                count += 1
            else:
                logger.error(f"Failed to suspend {subscription.customer.username}: {result.get('error')}")
        
        except Exception as e:
            logger.error(f"Error processing subscription {subscription.id}: {str(e)}", exc_info=True)
    
    logger.info(f"Suspended {count} expired subscriptions")
    return count


@shared_task(bind=True, max_retries=None)
def retry_subscription_activation(self, subscription_id):
    """
    Push a paid subscription to the routers after a router couldn't be
    reached when it was recorded (apps.billing.activation). Retried with a
    growing wait (1, 2, 4 ... minutes, then every 30) while the subscription
    is still active; it stops by itself once it expires or is replaced.
    """
    sub = Subscription.objects.select_related('customer', 'plan').filter(pk=subscription_id).first()
    if not sub or sub.status != 'active' or sub.is_expired:
        return 'not active any more'
    try:
        network_automation.activate_customer(sub.customer, sub.plan)
    except Exception as e:
        delay = min(60 * 2 ** self.request.retries, 1800)
        logger.warning(f"{sub.customer.username}: activation still failing ({e}); next try in {delay}s")
        raise self.retry(countdown=delay)
    logger.info(f"{sub.customer.username}: {sub.plan.name} activated on the router after a deferred start")
    return 'activated'
