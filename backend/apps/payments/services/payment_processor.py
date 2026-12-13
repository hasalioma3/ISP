"""
Payment Processing Service
Handles payment callback processing and account crediting
"""

import logging
from decimal import Decimal
from datetime import timedelta
from django.utils import timezone
from django.db import transaction as db_transaction
from apps.payments.models import PaymentRequest, PaymentCallback, C2BPayment
from apps.billing.models import Transaction, BillingPlan
from apps.billing.services import purchase_plan
from apps.customers.models import Customer
from apps.network.services.network_automation import network_automation
from apps.payments.services.phone_hash import is_msisdn_hash
from apps.notifications.tasks import send_payment_confirmation_sms, send_payment_failed_notification

logger = logging.getLogger('mpesa')


# Every post-commit hook here is robust=True: the hooks only send SMS
# confirmations, and a broker hiccup when queueing one used to propagate
# out of the committed `with atomic()` block into the C2B `except` branch,
# stamping a fully activated payment 'error' / "Activation failed".
class PaymentProcessor:
    """
    Process M-Pesa payment callbacks and activate services
    """
    
    def process_callback(self, callback_data):
        """
        Process M-Pesa callback and activate network access
        
        Args:
            callback_data: Raw callback data from M-Pesa
            
        Returns:
            dict: Processing result
        """
        try:
            # Extract callback information
            body = callback_data.get('Body', {}).get('stkCallback', {})
            
            merchant_request_id = body.get('MerchantRequestID')
            checkout_request_id = body.get('CheckoutRequestID')
            result_code = str(body.get('ResultCode', ''))
            result_desc = body.get('ResultDesc', '')
            
            logger.info(f"Processing callback for {merchant_request_id}, result: {result_code}")
            
            # Find the payment request
            try:
                payment_request = PaymentRequest.objects.get(
                    checkout_request_id=checkout_request_id
                )
            except PaymentRequest.DoesNotExist:
                logger.error(f"Payment request not found for checkout ID: {checkout_request_id}")
                return {
                    'success': False,
                    'error': 'Payment request not found'
                }
            
            # Create callback record
            callback_metadata = body.get('CallbackMetadata', {}).get('Item', [])
            callback_dict = {item['Name']: item.get('Value') for item in callback_metadata}
            
            payment_callback = PaymentCallback.objects.create(
                payment_request=payment_request,
                merchant_request_id=merchant_request_id,
                checkout_request_id=checkout_request_id,
                result_code=result_code,
                result_desc=result_desc,
                mpesa_receipt_number=callback_dict.get('MpesaReceiptNumber'),
                transaction_date=self._parse_mpesa_date(callback_dict.get('TransactionDate')),
                phone_number=callback_dict.get('PhoneNumber'),
                amount=callback_dict.get('Amount'),
                raw_data=callback_data
            )
            
            # Check if payment was successful
            if result_code == '0':
                # Payment successful
                with db_transaction.atomic():
                    self._process_successful_payment(payment_request, payment_callback)
                
                logger.info(f"Payment processed successfully: {merchant_request_id}")
                return {
                    'success': True,
                    'message': 'Payment processed successfully'
                }
            else:
                # Payment failed
                payment_request.status = 'failed'
                payment_request.save()

                send_payment_failed_notification.delay(
                    payment_request.customer_id, payment_request.plan_id, result_desc
                )

                logger.warning(f"Payment failed: {merchant_request_id}, reason: {result_desc}")
                return {
                    'success': False,
                    'error': result_desc
                }
                
        except Exception as e:
            logger.error(f"Error processing callback: {str(e)}", exc_info=True)
            return {
                'success': False,
                'error': str(e)
            }
    
    @staticmethod
    def _quote_of(payment_request):
        """The (switch_from_plan_id, credit) an STK prompt was priced with, or None."""
        if payment_request and payment_request.switch_from_plan_id and payment_request.switch_credit:
            return (payment_request.switch_from_plan_id, payment_request.switch_credit)
        return None

    def _process_successful_payment(self, payment_request, payment_callback):
        """
        Process successful payment: create transaction, update subscription, activate network
        """
        customer = payment_request.customer
        plan = payment_request.plan
        
        # Update payment request status
        payment_request.status = 'completed'
        payment_request.save()

        # The till's C2B confirmation for this same M-Pesa code can land
        # first (see process_c2b_confirmation). If it already created the
        # Transaction, the money is accounted for -- don't credit it twice.
        already = Transaction.objects.filter(transaction_id=payment_callback.mpesa_receipt_number).first()
        if already:
            payment_callback.processed = True
            payment_callback.processed_at = timezone.now()
            payment_callback.save()
            logger.info(f"STK {payment_callback.mpesa_receipt_number}: already processed via its C2B confirmation")
            return

        # Create transaction record
        transaction = Transaction.objects.create(
            customer=customer,
            transaction_id=payment_callback.mpesa_receipt_number,
            amount=payment_callback.amount,
            currency='KES',
            payment_method='mpesa',
            mpesa_receipt_number=payment_callback.mpesa_receipt_number,
            mpesa_phone_number=payment_callback.phone_number,
            mpesa_transaction_date=payment_callback.transaction_date,
            status='completed'
        )
        
        # Wallet model: credit the payment to account_balance first, then
        # spend plan.price out of it to renew/switch/create the customer's
        # one active subscription for this service_type (see
        # apps.billing.services -- never creates a second concurrently-
        # active row; a plan switch also prorates the old plan's unused
        # value into balance). For a switch the prompt was only the top-up
        # (plan.price minus that credit, see start_stk_push); the quote it
        # was priced with is passed so the few shillings the credit decayed
        # while the customer approved the prompt don't leave it unapplied.
        # `applied` should always be True here -- handled defensively.
        from apps.billing.activation import deferrable_activation
        # Paid: recorded even if a router is unreachable (retried in the background).
        with deferrable_activation():
            subscription, switch_credited, applied = purchase_plan(
                customer, plan, Decimal(str(payment_callback.amount)), quote=self._quote_of(payment_request))
        if switch_credited:
            logger.info(f"Prorated KES {switch_credited} credited to {customer.username}'s balance from a plan switch")
        if not applied:
            logger.warning(
                f"STK payment for {customer.username} credited KES {payment_callback.amount} to balance "
                f"but didn't cover {plan.name} (KES {plan.price}) -- left unapplied, balance={customer.account_balance}"
            )
            # SMS deferred to on_commit -- this whole method runs inside the
            # atomic() block opened by process_callback, so a worker must
            # never pick this up before the balance credit is committed.
            db_transaction.on_commit(
                lambda: send_payment_confirmation_sms.delay(
                    customer.id, 'balance_credit', str(payment_callback.amount), None
                ), robust=True
            )

        # Link transaction to subscription (if the plan was actually applied)
        transaction.subscription = subscription
        transaction.save()

        # Mark callback as processed
        payment_callback.processed = True
        payment_callback.processed_at = timezone.now()
        payment_callback.save()

        # Link the till's C2B record for this code (recorded as
        # 'awaiting_stk', or arriving later and linking itself).
        for c2b in C2BPayment.objects.filter(transaction_id=transaction.transaction_id):
            self._link_c2b_to_transaction(c2b, transaction)

        if applied:
            # Update customer status
            customer.status = 'active'
            customer.save()

            # Activate network access -- apply_subscription's own save()
            # already triggers this via signal, but keep the explicit call
            # for its independent error handling/logging below.
            try:
                network_automation.activate_customer(customer, plan)
                logger.info(f"Network access activated for {customer.username}")
            except Exception as e:
                logger.error(f"Failed to activate network for {customer.username}: {str(e)}")
                # Don't fail the payment processing if network activation fails --
                # this can be retried manually

            db_transaction.on_commit(
                lambda: send_payment_confirmation_sms.delay(
                    customer.id, 'payment_confirmation', str(payment_callback.amount), subscription.id
                ), robust=True
            )

    def process_c2b_confirmation(self, data):
        """
        Process a Safaricom C2B Confirmation callback -- a customer paid the
        Buy Goods till directly from their M-Pesa menu (not through the
        portal/STK push). The money has already moved by the time this
        arrives, so we always record it; matching to a customer and
        auto-activation are best-effort on top of that.

        Matching: Safaricom hashes the paying MSISDN on C2B confirmations
        (SHA-256 of 254XXXXXXXXX, data-minimization rollout complete since
        2026-03-24) rather than sending the real number, so we match by
        hashing our own customers' numbers the same way and comparing --
        see apps.payments.services.phone_hash. We never attempt to reverse
        Safaricom's hash: for a non-customer payer that's someone else's
        personal data we'd be reconstructing without consent, which is the
        merchant's liability to avoid under the Data Protection Act 2019.
        Falls back to BillRefNumber against Customer.username, though that's
        rarely populated -- this shortcode is a Buy Goods till, and the
        standard "Buy Goods" M-Pesa flow never prompts for an account number
        at all. Auto-activation only fires if the paid amount exactly
        matches an active plan's price for a matched customer.
        """
        trans_id = data.get('TransID')

        # Safaricom retries confirmations that don't get a clean response --
        # if we've already recorded this TransID, just acknowledge it again
        # rather than double-processing (and hitting the unique constraint).
        existing = C2BPayment.objects.filter(transaction_id=trans_id).first()
        if existing:
            return {'success': True, 'message': 'Already processed', 'payment': existing}

        bill_ref_number = (data.get('BillRefNumber') or '').strip()
        msisdn = data.get('MSISDN', '')
        amount = data.get('TransAmount')

        # This shortcode is a Buy Goods till, not a Paybill -- the standard
        # Lipa na M-Pesa "Buy Goods" flow never prompts for an account
        # number at all, so BillRefNumber essentially never carries a real
        # customer identifier here. MSISDN (the paying phone) is the only
        # signal customers actually provide, so it's the primary match --
        # via phone_hash when Safaricom sent a hash (the normal case now),
        # or the older trailing-digits match on the rare occasion a real
        # number still comes through.
        # Either of the customer's numbers counts (primary first): many pay
        # from a second phone, which staff link when assigning a payment.
        from apps.payments.services.phone_hash import customers_for_msisdn
        customer = customers_for_msisdn(msisdn).first() if msisdn else None
        if not customer and bill_ref_number:
            customer = Customer.objects.filter(username__iexact=bill_ref_number).first()

        payment = C2BPayment.objects.create(
            transaction_id=trans_id,
            transaction_type=data.get('TransactionType', ''),
            transaction_time=self._parse_mpesa_date(data.get('TransTime')),
            amount=amount,
            business_short_code=data.get('BusinessShortCode', ''),
            bill_ref_number=bill_ref_number,
            invoice_number=data.get('InvoiceNumber', ''),
            org_account_balance=data.get('OrgAccountBalance', ''),
            third_party_trans_id=data.get('ThirdPartyTransID', ''),
            msisdn=msisdn,
            first_name=data.get('FirstName', ''),
            middle_name=data.get('MiddleName', ''),
            last_name=data.get('LastName', ''),
            matched_customer=customer,
            raw_data=data,
            status='unmatched',
        )

        # Paying a Buy Goods till through the portal's STK prompt makes
        # Safaricom send BOTH an STK callback and this C2B confirmation for
        # the same M-Pesa code. Handling both used to create the Transaction
        # twice ("duplicate key ... transactions_transaction_id_key") and
        # leave this record stuck at "Activation failed" though the STK side
        # had already activated the plan. The STK side knows the exact
        # account and plan bought (a phone can own several hotspot device
        # accounts), so it always wins:
        stk_transaction = Transaction.objects.filter(transaction_id=trans_id).select_related('customer').first()
        if stk_transaction:
            # (a) STK callback came first: just link to what it did.
            self._link_c2b_to_transaction(payment, stk_transaction)
            logger.info(f"C2B payment {trans_id}: already processed by its STK callback, linked")
            return {'success': True, 'message': 'Already processed via STK', 'payment': payment}

        pending = self._pending_stk_request(msisdn, amount)
        if pending:
            # (b) STK callback still on its way: let it activate; it links
            # this record when it lands (cleanup_pending_payments applies
            # it here instead if the STK request times out).
            payment.matched_customer = pending.customer
            payment.status = 'awaiting_stk'
            payment.notes = f"Waiting for the STK callback of payment request {pending.id}"
            payment.save(update_fields=['matched_customer', 'status', 'notes'])
            logger.info(f"C2B payment {trans_id}: waiting for STK request {pending.id} to activate")
            return {'success': True, 'message': 'Waiting for STK callback', 'payment': payment}

        if not customer:
            logger.warning(
                f"C2B payment {trans_id}: no customer matched for "
                f"BillRefNumber={bill_ref_number!r} MSISDN={msisdn}"
            )
            return {'success': True, 'message': 'Recorded, no customer match', 'payment': payment}
        return self.apply_c2b_payment(payment, customer)

    @staticmethod
    def _link_c2b_to_transaction(payment, txn):
        payment.matched_customer = txn.customer
        payment.linked_transaction = txn
        payment.subscription_id = txn.subscription_id
        payment.status = 'activated' if txn.subscription_id else 'matched_no_plan'
        payment.notes = 'Paid through the portal (STK push); processed by its STK callback.'
        payment.save(update_fields=['matched_customer', 'linked_transaction', 'subscription', 'status', 'notes'])

    @staticmethod
    def _pending_stk_request(msisdn, amount, window_minutes=15):
        """An STK request still awaiting its callback, for this phone and amount."""
        from datetime import timedelta
        from apps.payments.services.phone_hash import hash_phone

        if not msisdn:
            return None
        candidates = PaymentRequest.objects.filter(
            status__in=['initiated', 'pending'], amount=Decimal(str(amount)),
            created_at__gte=timezone.now() - timedelta(minutes=window_minutes),
        ).select_related('customer').order_by('-created_at')
        hashed = is_msisdn_hash(msisdn)
        for request in candidates:
            if hashed and hash_phone(request.phone_number) == msisdn.lower():
                return request
            if not hashed and request.phone_number and request.phone_number[-9:] == msisdn[-9:]:
                return request
        return None

    def apply_c2b_payment(self, payment, customer, payment_request=None):
        """
        Credit/activate a recorded C2B payment for `customer`: activate the
        plan whose price matches the amount, else credit the balance.
        `payment_request` is the timed-out STK prompt this till payment
        answered (cleanup_pending_payments): its plan is used instead of
        matching by amount, because a switch prompt was only the top-up and
        matches no plan's price. Also
        called by cleanup_pending_payments for an 'awaiting_stk' payment
        whose STK request timed out.
        """
        trans_id = payment.transaction_id
        msisdn = payment.msisdn
        amount = payment.amount
        if not customer:
            return {'success': True, 'message': 'Recorded, no customer match', 'payment': payment}
        payment.matched_customer = customer

        # Hotspot payers are left for an admin to assign (Payments -> Assign).
        # A direct till payment from a hotspot user is ambiguous twice over:
        # one phone often owns several device accounts (0720001333_ED57,
        # _AAAA, ...), and a small amount like KES 5 happens to equal some
        # hotspot plan's price, so auto-matching activated plans nobody
        # chose. The phone's account is kept as a hint; nothing is credited.
        if customer.service_type == 'hotspot':
            payment.status = 'review'
            payment.notes = (f"Hotspot payer (phone matches {customer.username}); "
                             f"not applied automatically -- assign it from the Payments page")
            payment.save(update_fields=['matched_customer', 'status', 'notes'])
            logger.info(f"C2B payment {trans_id}: hotspot payer {customer.username}, left for manual assignment")
            return {'success': True, 'message': 'Recorded, needs manual assignment', 'payment': payment}

        # Only PPPoE plans are matched by amount. Static IP plans need a
        # technician to configure the fixed IP first, and hotspot plans are
        # never auto-applied to a till payment (see above) -- a PPPoE
        # customer paying KES 5 must not land on a 5-shilling hotspot plan.
        quote = None
        if payment_request and payment_request.plan.service_type == 'pppoe' and payment_request.plan.is_active:
            plan = payment_request.plan
            quote = self._quote_of(payment_request)
        else:
            plan = BillingPlan.objects.filter(price=amount, is_active=True, service_type='pppoe').first()
        if not plan:
            # Wallet model: no plan costs exactly this amount, but the
            # money still moved -- credit it to account_balance rather than
            # leaving it stuck with nothing to show for it. It's spendable
            # later via a top-up/switch once it (plus any future payment)
            # covers a plan's price.
            with db_transaction.atomic():
                customer.account_balance += Decimal(str(amount))
                customer.save(update_fields=['account_balance'])

                transaction = Transaction.objects.create(
                    customer=customer,
                    transaction_id=trans_id,
                    amount=amount,
                    currency='KES',
                    payment_method='mpesa',
                    mpesa_receipt_number=trans_id,
                    mpesa_phone_number=msisdn,
                    mpesa_transaction_date=payment.transaction_time,
                    status='completed',
                    notes=f"C2B payment credited to {customer.username}'s balance (no plan costs KES {amount})",
                )

                payment.linked_transaction = transaction
                payment.status = 'matched_no_plan'
                payment.notes = f"Matched {customer.username}; KES {amount} credited to balance (no plan costs this amount)"
                payment.save(update_fields=['linked_transaction', 'status', 'notes'])

                db_transaction.on_commit(
                    lambda: send_payment_confirmation_sms.delay(customer.id, 'balance_credit', str(amount), None), robust=True
                )

            logger.info(f"C2B payment {trans_id}: KES {amount} credited to {customer.username}'s balance, no plan matched")
            return {'success': True, 'message': 'Recorded, credited to balance', 'payment': payment}

        # Note: Subscription.save() below triggers sync_subscription_on_save
        # (apps/billing/signals.py), which itself calls
        # network_automation.activate_customer and raises on failure -- same
        # as ManualSubscriptionView/topup, no separate activation call here.
        from apps.billing.activation import deferrable_activation, deferred_note
        try:
            # Paid: recorded even if a router is unreachable; it's switched
            # on there by a background retry (apps.billing.activation).
            with deferrable_activation() as deferred, db_transaction.atomic():
                transaction = Transaction.objects.create(
                    customer=customer,
                    transaction_id=trans_id,
                    amount=amount,
                    currency='KES',
                    payment_method='mpesa',
                    mpesa_receipt_number=trans_id,
                    mpesa_phone_number=msisdn,
                    mpesa_transaction_date=payment.transaction_time,
                    status='completed'
                )

                # Wallet model: credit this payment to account_balance, then
                # spend plan.price out of it (see purchase_plan). amount was
                # matched to exactly plan.price above (or is the top-up its
                # STK prompt quoted), so this should always have enough to
                # apply -- handled defensively regardless.
                subscription, switch_credited, applied = purchase_plan(customer, plan, Decimal(str(amount)), quote=quote)
                if switch_credited:
                    logger.info(f"Prorated KES {switch_credited} credited to {customer.username}'s balance from a plan switch")

                transaction.subscription = subscription
                transaction.save()

                payment.subscription = subscription
                payment.linked_transaction = transaction

                if applied:
                    customer.status = 'active'
                    customer.save()
                    payment.status = 'activated'
                    if deferred:
                        payment.notes = f"Activated {plan.name}.{deferred_note(deferred)}"[:500]
                    db_transaction.on_commit(
                        lambda: send_payment_confirmation_sms.delay(
                            customer.id, 'payment_confirmation', str(amount), subscription.id
                        ), robust=True
                    )
                else:
                    payment.status = 'matched_no_plan'
                    payment.notes = f"Matched {customer.username}; KES {amount} credited to balance but didn't cover {plan.name}"
                    db_transaction.on_commit(
                        lambda: send_payment_confirmation_sms.delay(customer.id, 'balance_credit', str(amount), None), robust=True
                    )
                payment.save()
        except Exception as e:
            payment.status = 'error'
            payment.notes = f"Matched {customer.username}/{plan.name} but failed to activate: {e}"
            payment.save(update_fields=['status', 'notes'])
            logger.error(f"C2B payment {trans_id}: activation failed: {e}", exc_info=True)
            return {'success': True, 'message': 'Recorded, activation failed', 'payment': payment}

        logger.info(f"C2B payment {trans_id}: activated {customer.username} on {plan.name}")
        return {'success': True, 'message': 'Payment matched and activated', 'payment': payment}

    def _parse_mpesa_date(self, date_value):
        """
        Parse M-Pesa date format (YYYYMMDDHHmmss) to datetime
        """
        if not date_value:
            return None
        
        try:
            from datetime import datetime
            date_str = str(date_value)
            naive = datetime.strptime(date_str, '%Y%m%d%H%M%S')
            return timezone.make_aware(naive)
        except:
            return None


# Singleton instance
payment_processor = PaymentProcessor()
