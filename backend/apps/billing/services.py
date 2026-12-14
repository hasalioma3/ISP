"""
Central subscription-assignment and wallet logic.

apply_subscription() enforces "at most one active subscription per
service_type" -- every activation path (STK push callback, C2B
confirmation, admin manual top-up/assign, plan switch) must go through it
rather than creating a Subscription row directly. Before this existed, each
call site duplicated its own reuse-or-create logic (inconsistently), which
is how a customer could end up with two simultaneously "Active" PPPoE
subscriptions.

purchase_plan() is the wallet-model entry point for a fresh payment (STK/
C2B): account_balance is a real running ledger, not just an edge-case
credit -- every payment lands in it first, and the plan's price is then
deducted from it. This makes any leftover (a payment that doesn't exactly
cover the plan, or exceeds it) visible and spendable rather than silently
absorbed or lost, and it composes with apply_subscription's own proration
credit on a plan switch for free (both just move account_balance).
"""
from decimal import Decimal, ROUND_CEILING

from django.utils import timezone

from apps.billing.models import Subscription


def get_daily_rate(plan):
    """Plan price spread evenly over its real duration, for prorating a partially-used plan."""
    duration_days = Decimal(plan.get_duration_timedelta().total_seconds()) / Decimal(86400)
    if duration_days <= 0:
        return Decimal('0')
    return Decimal(str(plan.price)) / duration_days  # str(): an unsaved plan may still hold '1500.00'


def get_active_subscription(customer, service_type):
    """The customer's current non-expired active subscription for this service_type, if any."""
    return Subscription.objects.filter(
        customer=customer,
        plan__service_type=service_type,
        status='active',
        expiry_date__gt=timezone.now(),
    ).order_by('-created_at').first()


def is_upgrade_keeping_end_date(active, plan):
    """
    Does switching `active` to `plan` keep the current end date? Yes for an
    upgrade: a plan that costs more per day, whose own duration covers the
    time left (so the top-up is never more than the plan's price). Downgrades
    and everything else start a fresh full period from now.
    """
    if not active or active.is_trial or active.plan_id == plan.id:
        return False
    remaining = active.expiry_date - timezone.now()
    return (get_daily_rate(plan) > get_daily_rate(active.plan)
            and remaining <= plan.get_duration_timedelta())


def preview_plan_switch(customer, plan):
    """
    What apply_subscription would do for this customer/plan, without
    actually changing anything -- lets a caller check affordability (e.g.
    paying for a switch out of account_balance) before committing to a
    switch that triggers real network activation and can't be cleanly
    undone once it fires.

    Returns (current_active_subscription_or_None, credit), where every
    caller charges plan.price and adds `credit` to the balance, so what the
    customer really pays for a switch is plan.price - credit:

    - Upgrade (is_upgrade_keeping_end_date): the plan changes now but the
      END DATE STAYS. The customer pays only the difference for the days
      left -- (new daily rate - old daily rate) x days left -- so credit is
      plan.price minus that top-up. E.g. Home 10 (2,500/30 days) to Home 20
      (3,500/30 days) with 12 days left costs (116.67 - 83.33) x 12 = 400,
      and the billing day doesn't move.
    - Downgrade/other switch: a fresh full period from now, and credit is the
      unused value left on the old plan at its daily rate.
    - No switch (renewal, first purchase, or a free trial): 0.
    """
    active = get_active_subscription(customer, plan.service_type)
    # A free trial has no unused value to credit: it cost nothing.
    if not active or active.plan_id == plan.id or active.is_trial:
        return active, Decimal('0')

    remaining = active.expiry_date - timezone.now()
    remaining_days = Decimal(remaining.total_seconds()) / Decimal(86400)
    if is_upgrade_keeping_end_date(active, plan):
        top_up = ((get_daily_rate(plan) - get_daily_rate(active.plan)) * remaining_days).quantize(Decimal('0.01'))
        return active, max(Decimal('0'), Decimal(str(plan.price)) - top_up)
    credit = (get_daily_rate(active.plan) * remaining_days).quantize(Decimal('0.01'))
    return active, credit


def quote_plan_purchase(customer, plan, use_balance=False):
    """
    What a fresh M-Pesa payment for `plan` should charge right now.

    Switching from a different active plan of the same service_type is
    charged only the top-up: the new plan's price minus the unused value
    left on the current one (preview_plan_switch). Renewals and first
    purchases are charged the full price. The existing account_balance is
    deliberately NOT netted off here -- that stays the customer's choice
    ("Pay from balance"), as before.

    amount_due is rounded UP to whole shillings because M-Pesa only takes
    integers (mpesa_service truncates with int(), which would undercharge
    by up to a shilling and leave the switch unapplied). It is 0 when the
    credit covers the whole new plan (a downgrade): no STK is possible for
    that, the switch is done from balance instead and the surplus credit
    lands in account_balance.

    use_balance=True nets the customer's positive account_balance off as
    well (the renewal portal's "use my balance", which is also where
    redeemed loyalty points land): purchase_plan adds the payment to the
    balance and then deducts the price, so paying price - credit - balance
    is exactly enough. If the balance is spent elsewhere before the
    callback, the payment just stays in balance like any short payment.

    Returns a dict: price, credit, balance_used, amount_due, current_plan
    (or None), current_subscription (or None).
    """
    active, credit = preview_plan_switch(customer, plan)
    due = plan.price - credit
    balance_used = Decimal('0')
    if use_balance and customer.account_balance > 0 and due > 0:
        balance_used = min(customer.account_balance, due)
        due -= balance_used
    due = max(Decimal('0'), due).quantize(Decimal('1'), rounding=ROUND_CEILING)
    switching = bool(active and active.plan_id != plan.id)
    return {
        'price': plan.price,
        'credit': credit,
        'balance_used': balance_used,
        'amount_due': due,
        'current_plan': active.plan if switching else None,
        'current_subscription': active if switching else None,
    }


def start_fresh_usage_period(subscription):
    """A fresh usage count (FUP, data cap, usage alerts) from now, with any
    throttle lifted -- for a renewal, plan switch or extension. Call before
    the subscription's save(), so the activation it triggers puts the
    customer on the plan's own profile at full speed."""
    subscription.usage_since = timezone.now()
    subscription.fup_applied = False
    subscription.daily_fup_date = None
    subscription.usage_alerts_sent = []


def apply_subscription(customer, plan):
    """
    Assign `plan` to `customer`, enforcing at most one active subscription
    per service_type:
    - No existing active subscription for this service_type -> create one.
    - Existing active subscription for the SAME plan -> renew (extend
      expiry_date by the plan's duration).
    - Existing active subscription for a DIFFERENT plan:
      - upgrade (more per day) -> the same row switches to the new plan and
        KEEPS ITS END DATE; the price difference for the days left is what
        the customer pays (preview_plan_switch's credit is plan.price minus
        that difference, added to account_balance before the caller deducts
        plan.price);
      - downgrade -> the unused value remaining on the old plan is prorated
        and credited to account_balance (never just lost), then the row is
        switched to the new plan for its full duration starting now.

    Returns (subscription, credited_amount) -- credited_amount is the
    prorated balance credit from a plan switch, or Decimal('0') otherwise.
    Does NOT deduct anything from account_balance for the new plan itself
    -- callers that pay for the new plan from a fresh payment (STK/C2B/cash
    top-up) don't need to, and callers paying from existing balance (plan
    switch funded by account_balance) handle that deduction themselves,
    after checking affordability via preview_plan_switch first.
    """
    active, credited = preview_plan_switch(customer, plan)

    if active and active.is_trial:
        # Paying during a free trial: the trial row becomes the paid plan,
        # starting now (no trial minutes carried over, no credit, and no
        # suspend-then-activate blip on the router).
        active.is_trial = False
        active.plan = plan
        start_fresh_usage_period(active)
        active.start_date = timezone.now()
        active.expiry_date = plan.expiry_from(active.start_date)
        active.status = 'active'
        active.save()
        return active, Decimal('0')

    if active and active.plan_id == plan.id:
        # From the old expiry, so the billing day is kept (and PPPoE stays
        # on midnight -- see BillingPlan.expiry_from).
        active.expiry_date = plan.expiry_from(active.expiry_date)
        active.status = 'active'
        # A renewal starts a fresh usage count and lifts any throttle (see
        # Subscription.usage_since): they've paid for a new allowance. The
        # flags are cleared before save() so the activation it triggers
        # puts them on the plan's own profile at full speed.
        start_fresh_usage_period(active)
        active.save()
        return active, Decimal('0')

    if credited:
        customer.account_balance += credited
        customer.save(update_fields=['account_balance'])

    if active and is_upgrade_keeping_end_date(active, plan):
        # Upgrade: the new plan applies from now until the SAME end date
        # (the price difference for the days left was charged via `credited`
        # above, see preview_plan_switch). The usage count isn't restarted --
        # it's the same billing period -- but any throttle is lifted so they
        # get the new speed; enforcement re-applies within a minute if
        # they're over the new plan's limit too.
        active.plan = plan
        active.fup_applied = False
        active.daily_fup_date = None
        active.status = 'active'
        active.save()
        return active, credited

    if active:
        active.plan = plan
        # The old plan's throttles don't carry over: its FUP/daily-FUP
        # flags described the OLD plan's limits, and left set they kept a
        # switched customer on the "-fup" profile (and listed on the
        # dashboard) though they were under the new plan's limit. Cleared
        # before save() so the activation it triggers picks the new plan's
        # own profile; enforcement re-applies within a minute if due.
        start_fresh_usage_period(active)
        active.start_date = timezone.now()
        active.expiry_date = plan.expiry_from(active.start_date)
        active.status = 'active'
        active.save()
        return active, credited

    subscription = Subscription.objects.create(
        customer=customer,
        plan=plan,
        expiry_date=plan.expiry_from(timezone.now()),
        status='active',
    )
    return subscription, credited


def purchase_plan(customer, plan, payment_amount, quote=None):
    """
    Wallet-model purchase for a fresh payment: credit payment_amount to
    account_balance, then, if the balance plus any switch credit now covers
    plan.price, apply the plan via apply_subscription (renew/switch/create)
    and deduct plan.price.

    The switch credit counts towards affordability because a plan switch is
    charged only the top-up (quote_plan_purchase): a customer with KES 1,200
    left on a 3,000 plan switching to a 2,500 one pays KES 1,300, and that
    payment plus the credit apply_subscription adds is what covers 2,500.

    `quote` is the (switch_from_plan_id, credit) the STK prompt was priced
    with. The credit shrinks every second the old plan keeps running, so by
    the time the callback lands it can be a few shillings short of what the
    customer was quoted -- they paid exactly what we asked, so the decay is
    honoured (added to balance) rather than leaving the switch unapplied.
    Only while the customer is still on the quoted plan: once that switch
    has happened (a second STK for the same switch paid twice) or the old
    plan has ended, there is no credit to honour and the payment simply
    lands in balance like any other short payment.

    If the balance doesn't cover plan.price (a partial C2B payment, or one
    smaller than any plan), the payment is still credited and kept as
    balance rather than lost -- no plan is applied yet; the customer (or an
    admin, via switch_plan) can complete the purchase once there's enough.

    Returns (subscription_or_None, switch_credited, applied). `applied` is
    False when the plan wasn't purchased (insufficient balance) --
    switch_credited is always Decimal('0') in that case, since
    apply_subscription never ran.
    """
    active, credit = preview_plan_switch(customer, plan)
    honoured = Decimal('0')
    if quote and active and active.plan_id != plan.id and active.plan_id == quote[0]:
        honoured = max(Decimal('0'), Decimal(str(quote[1])) - credit)

    customer.account_balance += payment_amount + honoured
    customer.save(update_fields=['account_balance'])

    if customer.account_balance + credit < plan.price:
        if honoured:
            # Nothing was applied, so the quote wasn't used either.
            customer.account_balance -= honoured
            customer.save(update_fields=['account_balance'])
        return None, Decimal('0'), False

    subscription, switch_credited = apply_subscription(customer, plan)
    customer.account_balance -= plan.price
    customer.save(update_fields=['account_balance'])
    return subscription, switch_credited + honoured, True


class InsufficientBalance(Exception):
    """Raised by purchase_plan_from_balance -- carries the numbers so callers can build a clear error message."""
    def __init__(self, available, required):
        self.available = available
        self.required = required
        super().__init__(f"KES {available} available, KES {required} required")


def purchase_plan_from_balance(customer, plan):
    """
    Pay for `plan` entirely out of the customer's EXISTING account_balance
    (no fresh payment involved) -- shared by the admin 'switch plan' action
    and the customer self-service purchase/renew/upgrade flow. Works
    equally for a first-time purchase (no active subscription yet), a
    same-plan renewal, or a switch to a different plan.

    Affordability -- including any proration credit from switching away
    from a different active plan -- is checked BEFORE apply_subscription
    runs: its save() synchronously triggers real network activation via a
    signal, which can't be undone by a later rollback, so we can't "try it
    and roll back" on insufficient funds.

    Raises InsufficientBalance if the balance (plus any proration credit)
    doesn't cover plan.price -- nothing is changed in that case. Returns
    (subscription, credited_amount) on success.
    """
    _, projected_credit = preview_plan_switch(customer, plan)
    projected_balance = customer.account_balance + projected_credit
    if projected_balance < plan.price:
        raise InsufficientBalance(projected_balance, plan.price)

    subscription, credited = apply_subscription(customer, plan)
    customer.account_balance -= plan.price
    customer.save(update_fields=['account_balance'])
    return subscription, credited



def reconcile_customer_statuses():
    """
    Self-heal Customer.status against subscriptions: anyone holding a live
    (active, unexpired) subscription is 'active', whatever an older expiry,
    an import or a past race left behind. A plain UPDATE -- no router calls
    and no signals -- run after every expiry check. Returns rows fixed.
    """
    from django.utils import timezone
    from apps.customers.models import Customer
    from apps.billing.models import Subscription

    live = Subscription.objects.filter(status='active', expiry_date__gt=timezone.now()).values('customer_id')
    return Customer.objects.filter(id__in=live, is_staff=False).exclude(status='active').update(status='active')


def renews_from_balance(plan):
    """
    Whether a subscription on `plan` may auto-renew from balance at expiry.
    Only plans that cost money: a free plan (KES 0, e.g. a hotspot promo
    voucher) or a promo plan is a one-off -- "the balance covers KES 0" is
    always true, so without this check every promo voucher renewed itself
    for free, day after day. Retired plans don't renew either.
    """
    return bool(plan and plan.is_active and not plan.is_promo and plan.price > 0)


def auto_renew_from_balance(subscription):
    """
    Renew an active subscription that has just run out, paid from the
    customer's account balance, so a subscriber with money on account
    never goes offline at expiry. Called by check_expired_subscriptions
    before it expires anything.

    It renews the plan the subscription is on NOW: an upgrade or downgrade
    made before expiry switches this same row's plan straight away
    (apply_subscription), so the switched-to plan is what gets renewed.
    Nothing happens when the balance doesn't cover the plan, the plan has
    been retired (is_active off), the account is disabled, it's a load-test
    account, or another live subscription for the service already exists
    (renewed or bought separately in the meantime).

    The same row is extended -- no expire-then-create, so the customer is
    never suspended in between -- from its old expiry (keeping the billing
    day), or from now if that is already past by a whole period. It's an
    internal 'balance' transaction (the money was counted as revenue when it
    came in). A router that can't be reached doesn't stop it: activation is
    retried in the background (apps.billing.activation).

    Returns the renewed subscription, or None.
    """
    import random
    import string
    from django.db import transaction as db_transaction
    from apps.billing.activation import deferrable_activation
    from apps.billing.models import Subscription, Transaction
    from apps.customers.models import Customer
    from apps.network.services.network_automation import is_load_test_customer

    plan = subscription.plan
    if not renews_from_balance(plan) or subscription.is_trial:
        return None
    now = timezone.now()
    with deferrable_activation(), db_transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=subscription.customer_id)
        sub = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if sub.status != 'active' or sub.expiry_date > now or sub.plan_id != plan.id:
            return None
        if not customer.is_active or is_load_test_customer(customer) or customer.account_balance < plan.price:
            return None
        if Subscription.objects.filter(customer=customer, status='active', expiry_date__gt=now,
                                       plan__service_type=plan.service_type).exclude(pk=sub.pk).exists():
            return None

        start = sub.expiry_date if plan.expiry_from(sub.expiry_date) > now else now
        start_fresh_usage_period(sub)
        sub.start_date = start
        sub.expiry_date = plan.expiry_from(start)
        sub.save()  # active and unexpired again: the signal re-activates on the router

        customer.account_balance -= plan.price
        customer.save(update_fields=['account_balance'])
        Transaction.objects.create(
            customer=customer, subscription=sub,
            transaction_id='AUTORENEW-' + ''.join(random.choices(string.ascii_uppercase + string.digits, k=10)),
            amount=plan.price, payment_method='balance', status='completed',
            notes=f"{plan.name} renewed automatically from balance at expiry",
        )
        from apps.notifications.tasks import send_auto_renew_notice
        sub_id, customer_id = sub.pk, customer.pk
        db_transaction.on_commit(lambda: send_auto_renew_notice.delay(customer_id, sub_id), robust=True)
    return sub
