"""
Recording a paid plan must not depend on a router being reachable.

Saving an active Subscription activates the customer on MikroTik
(billing/signals.py), and by default a failure there raises -- rolling back
the subscription, so whoever created it learns the customer isn't really
connected. That's right for a plan nobody has paid for yet, but wrong once
money has arrived: an offline or slow router (a remote site over a VPN that
had dropped) made C2B payments land as "Activation failed" and refused
every manual Assign with a 502, so a paying customer couldn't be recorded
at all until the router came back.

Inside `deferrable_activation()` a router failure is instead logged, the
subscription is kept, and `retry_subscription_activation` is queued to push
it once the router answers. The block yields a list that collects the
failures, so the caller can say "recorded, router not reached yet".
"""
import logging
import threading
from contextlib import contextmanager

logger = logging.getLogger(__name__)
_local = threading.local()


@contextmanager
def deferrable_activation():
    previous = getattr(_local, 'errors', None)
    _local.errors = []
    try:
        yield _local.errors
    finally:
        _local.errors = previous


def defer(subscription, error):
    """Called by the subscription signal when activation failed. Returns
    False outside deferrable_activation() (the caller re-raises)."""
    errors = getattr(_local, 'errors', None)
    if errors is None:
        return False
    errors.append(str(error))
    logger.warning(f"{subscription.customer.username}: {subscription.plan.name} recorded, router not reached "
                   f"({error}); retrying in the background")
    from django.db import transaction
    from apps.billing.tasks import retry_subscription_activation
    sub_id = subscription.pk
    transaction.on_commit(lambda: retry_subscription_activation.delay(sub_id), robust=True)
    return True


def deferred_note(errors):
    """The sentence to add to a success message when activation was deferred."""
    if not errors:
        return ''
    return (f" The router couldn't be reached ({'; '.join(errors)[:200]}), so access is switched on "
            f"automatically as soon as it answers.")
