from django.conf import settings
from rest_framework import status, viewsets
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.http import Http404
import logging
import uuid

from apps.payments.models import PaymentRequest, PaymentCallback, C2BPayment
from apps.payments.serializers import (
    PaymentRequestSerializer, InitiatePaymentSerializer, PaymentCallbackSerializer
)
from apps.payments.services.mpesa_service import mpesa_service
from apps.payments.services.payment_processor import payment_processor
from apps.billing.models import BillingPlan
from apps.customers.permissions import RoleAllowed

logger = logging.getLogger('mpesa')


def start_stk_push(customer, plan, phone_number, use_balance=False):
    """
    Record a PaymentRequest and send the STK prompt for `plan` to
    `phone_number`. On payment, the M-Pesa callback (PaymentProcessor)
    finds this request and activates the plan for `customer`. Shared by the
    self-service checkout and the admin's bulk "Send STK reminder".

    A switch from a different active plan is charged only the top-up (see
    billing.services.quote_plan_purchase), never the full price. When the
    old plan's credit covers the whole new plan there is nothing to charge
    and M-Pesa can't send a KES 0 prompt: result is then
    {'success': False, 'no_payment_needed': True, ...} and payment_request
    is None -- callers point the customer at "switch from balance".
    Returns (payment_request, result) where result is mpesa_service's dict.
    """
    from apps.billing.services import quote_plan_purchase

    quote = quote_plan_purchase(customer, plan, use_balance=use_balance)
    amount = quote['amount_due']
    if amount <= 0:
        covered_by = (f"Your {quote['current_plan'].name} credit (KES {quote['credit']})" if quote['current_plan']
                      else f"Your account balance (KES {customer.account_balance})")
        return None, {
            'success': False,
            'no_payment_needed': True,
            'error': f"{covered_by} covers {plan.name}; pay from your balance instead -- no payment needed.",
        }
    desc = f"{plan.name} subscription" if not quote['current_plan'] else f"Switch to {plan.name}"
    payment_request = PaymentRequest.objects.create(
        customer=customer,
        plan=plan,
        phone_number=phone_number,
        amount=amount,
        switch_from_plan=quote['current_plan'],
        switch_credit=quote['credit'],
        account_reference=customer.username,
        transaction_desc=desc,
        status='initiated'
    )
    result = mpesa_service.initiate_stk_push(
        phone_number=phone_number,
        amount=amount,
        account_reference=customer.username,
        transaction_desc=desc
    )
    if result['success']:
        data = result['data']
        payment_request.merchant_request_id = data.get('MerchantRequestID')
        payment_request.checkout_request_id = data.get('CheckoutRequestID')
        payment_request.response_code = data.get('ResponseCode')
        payment_request.response_description = data.get('ResponseDescription')
        payment_request.customer_message = data.get('CustomerMessage')
        payment_request.status = 'pending'
    else:
        payment_request.status = 'failed'
        payment_request.response_description = result.get('error')
    payment_request.save()
    return payment_request, result


@api_view(['POST'])
@permission_classes([AllowAny])
def initiate_payment(request):
    """
    Initiate M-Pesa STK Push payment
    Supports both Authenticated users and Guest checkout
    """
    serializer = InitiatePaymentSerializer(data=request.data)
    
    if not serializer.is_valid():
        logger.error(f"Validation Error: {serializer.errors}")
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    plan_id = serializer.validated_data['plan_id']
    phone_number = serializer.validated_data['phone_number']
    mac_address = serializer.validated_data.get('mac_address')
    
    # Get billing plan
    try:
        plan = BillingPlan.objects.get(id=plan_id, is_active=True)
    except BillingPlan.DoesNotExist:
        return Response({
            'error': 'Billing plan not found'
        }, status=status.HTTP_404_NOT_FOUND)

    # Static IP plans require a technician to configure the fixed IP on the
    # customer's device first, so they can't be bought through self-service.
    if plan.service_type == 'static':
        return Response({
            'error': 'This plan requires setup by our team. Please contact support.'
        }, status=status.HTTP_400_BAD_REQUEST)

    # Determine Customer
    #
    # A hotspot plan bought while logged in as an existing PPPoE-only
    # customer must NOT reuse that customer record -- network_automation's
    # enable_hotspot check requires customer.service_type in
    # ['hotspot', 'both'], so activation would silently no-op for a
    # service_type='pppoe' customer even though the payment succeeded.
    # Fall through to the device-specific guest flow instead, which gets/
    # creates a proper hotspot account, leaving the PPPoE customer's own
    # record untouched.
    reuse_authenticated_user = (
        request.user.is_authenticated
        and not (plan.service_type == 'hotspot' and request.user.service_type == 'pppoe')
    )
    if reuse_authenticated_user:
        customer = request.user
    else:
        # GUEST FLOW
        from apps.customers.models import Customer
        import re

        # Generate unique username based on Phone + MAC suffix
        if mac_address:
            # Clean MAC: remove colons/dashes, take last 4 chars
            clean_mac = re.sub(r'[^a-zA-Z0-9]', '', mac_address).upper()
            mac_suffix = clean_mac[-4:] if len(clean_mac) >= 4 else clean_mac
            target_username = f"{phone_number}_{mac_suffix}"
            logger.info(f"Using device-specific username: {target_username}")
        else:
            target_username = phone_number
            logger.info(f"Using phone number as username: {target_username}")

        try:
            # Check if specific user exists (by username, as phone isn't unique anymore)
            customer = Customer.objects.get(username=target_username)
        except Customer.DoesNotExist:
            # Create New Guest Customer
            try:
                # Use generated target_username and phone_number as password
                customer = Customer.objects.create_user(
                    username=target_username,
                    password=phone_number, # Password is the phone number for ease
                    phone_number=phone_number,
                    service_type='hotspot',
                    status='active',
                    is_verified=True,
                    hotspot_mac_address=mac_address # Ensure MAC is linked
                )
                logger.info(f"Auto-created Guest Customer: {target_username}")
            except Exception as e:
                logger.error(f"Failed to create guest user: {e}")
                return Response({
                    'error': 'Failed to create guest account. Please try logging in.'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            except Exception as e:
                logger.error(f"Failed to create guest user: {e}")
                return Response({
                    'error': 'Failed to create guest account. Please try logging in.'
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # Update customer MAC if provided
    if mac_address:
        customer.hotspot_mac_address = mac_address
        customer.save()
    
    # Only for the signed-in customer's own balance -- a guest has none.
    use_balance = bool(serializer.validated_data.get('use_balance')) and reuse_authenticated_user
    payment_request, result = start_stk_push(customer, plan, phone_number, use_balance=use_balance)

    if result['success']:
        return Response({
            'success': True,
            'message': 'STK Push sent to your phone',
            'payment_request_id': payment_request.id,
            'checkout_request_id': payment_request.checkout_request_id,
            'amount': payment_request.amount,
            'switch_credit': payment_request.switch_credit,
        }, status=status.HTTP_200_OK)
    elif result.get('no_payment_needed'):
        return Response({
            'success': False,
            'no_payment_needed': True,
            'error': result['error'],
        }, status=status.HTTP_400_BAD_REQUEST)
    else:
        error_msg = result.get('error', 'Failed to initiate payment')
        logger.error(f"M-Pesa Initiation Failed: {error_msg}")
        return Response({
            'success': False,
            'error': error_msg
        }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
def reactivate_session(request):
    """
    Let a Hotspot user who already paid (but whose session dropped, or who's
    reconnecting on a device the router doesn't currently recognize)
    reconnect using the M-Pesa code from their original payment instead of
    paying again. Looks up the completed Transaction by receipt number,
    confirms the subscription it paid for is still active, rebinds the
    given MAC to that customer, and pushes them back onto the router.
    """
    from django.utils import timezone
    from apps.billing.models import Transaction, Subscription
    from apps.network.services.network_automation import network_automation

    mpesa_code = (request.data.get('mpesa_code') or '').strip()
    mac_address = request.data.get('mac_address')

    if not mpesa_code:
        return Response({'error': 'M-Pesa code is required'}, status=status.HTTP_400_BAD_REQUEST)

    transaction = Transaction.objects.filter(
        mpesa_receipt_number__iexact=mpesa_code, status='completed'
    ).select_related('customer').order_by('-created_at').first()

    if not transaction:
        return Response({
            'error': 'M-Pesa code not found. Double-check the code from your payment SMS.'
        }, status=status.HTTP_404_NOT_FOUND)

    customer = transaction.customer

    subscription = Subscription.objects.filter(
        customer=customer, status='active', expiry_date__gt=timezone.now()
    ).order_by('-expiry_date').first()

    if not subscription:
        return Response({
            'error': 'The subscription from this payment has expired. Please buy a new plan.'
        }, status=status.HTTP_400_BAD_REQUEST)

    if subscription.plan.service_type not in ['hotspot', 'both']:
        return Response({
            'error': 'This payment was for a PPPoE plan, not Hotspot -- log in via your PPPoE client instead.'
        }, status=status.HTTP_400_BAD_REQUEST)

    if mac_address:
        customer.hotspot_mac_address = mac_address
        customer.save(update_fields=['hotspot_mac_address'])

    try:
        network_automation.activate_customer(customer, subscription.plan)
    except Exception as e:
        logger.error(f"Reactivation failed for {customer.username}: {e}")
        return Response({
            'error': f"Could not reactivate your session: {e}"
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    return Response({
        'success': True,
        'message': f'Session reactivated! You are on {subscription.plan.name}.',
        'username': customer.hotspot_username or customer.username,
        'password': customer.hotspot_password or customer.username,
    })


@csrf_exempt
@api_view(['POST'])
@permission_classes([AllowAny])
def mpesa_callback(request):
    """
    M-Pesa payment callback endpoint
    This endpoint receives payment notifications from Safaricom
    """
    logger.info(f"Received M-Pesa callback: {request.data}")
    
    try:
        # Process the callback
        result = payment_processor.process_callback(request.data)
        
        return Response({
            'ResultCode': 0,
            'ResultDesc': 'Success'
        })
    
    except Exception as e:
        logger.error(f"Error processing callback: {str(e)}", exc_info=True)
        return Response({
            'ResultCode': 1,
            'ResultDesc': 'Failed'
        })


def _check_c2b_token(token):
    """
    Safaricom's C2B webhooks can't send custom auth headers, so the shared
    secret lives in the URL path itself. A wrong/missing token 404s rather
    than 403s, so the endpoint's existence isn't confirmed to a prober.
    """
    if not settings.MPESA_C2B_SECRET or token != settings.MPESA_C2B_SECRET:
        raise Http404


@csrf_exempt
@api_view(['POST'])
@permission_classes([AllowAny])
def c2b_validation(request, token):
    """
    Safaricom calls this before completing a C2B payment. We always accept
    -- the money is moving regardless of what we say here, and rejecting a
    legitimate customer's payment over an account-number typo is worse than
    just recording an unmatched payment for manual review later.
    """
    _check_c2b_token(token)
    logger.info(f"C2B validation request: {request.data}")
    return Response({'ResultCode': 0, 'ResultDesc': 'Accepted'})


@csrf_exempt
@api_view(['POST'])
@permission_classes([AllowAny])
def c2b_confirmation(request, token):
    """
    Safaricom calls this after a C2B payment has completed. Always ack with
    ResultCode 0 -- the payment already happened on their side; failing to
    acknowledge just causes Safaricom to retry the same completed payment.
    """
    _check_c2b_token(token)
    logger.info(f"C2B confirmation: {request.data}")

    try:
        payment_processor.process_c2b_confirmation(request.data)
    except Exception as e:
        logger.error(f"Error processing C2B confirmation: {e}", exc_info=True)

    return Response({'ResultCode': 0, 'ResultDesc': 'Success'})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def payment_status(request, payment_request_id):
    """
    Check payment status
    """
    try:
        payment_request = PaymentRequest.objects.get(
            id=payment_request_id,
            customer=request.user
        )
        
        serializer = PaymentRequestSerializer(payment_request)
        return Response(serializer.data)
    
    except PaymentRequest.DoesNotExist:
        return Response({
            'error': 'Payment request not found'
        }, status=status.HTTP_404_NOT_FOUND)


class PaymentRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """
    View payment requests
    """
    serializer_class = PaymentRequestSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return PaymentRequest.objects.filter(customer=self.request.user)


def _phone_to_link(data, payment):
    """(number in 07... form, slot) to save on assign, (None, None) when not
    asked, or an error Response."""
    from apps.payments.services.phone_hash import local_phone, normalize_phone, number_matches_msisdn

    number = (data.get('link_phone') or '').strip()
    if not number:
        return None, None
    slot = data.get('phone_slot') or 'secondary'
    if slot not in ('primary', 'secondary'):
        return Response({'error': 'phone_slot must be primary or secondary.'}, status=status.HTTP_400_BAD_REQUEST), None
    full = normalize_phone(number)
    if not (full.isdigit() and len(full) == 12):
        return Response({'error': 'Enter a valid phone number to link, e.g. 0712345678.'},
                        status=status.HTTP_400_BAD_REQUEST), None
    if not number_matches_msisdn(number, payment.msisdn):
        return Response({'error': f"{local_phone(number)} isn't the number that made this payment (it doesn't match "
                                  f"what M-Pesa sent). Check the number with the customer, or assign without "
                                  f"linking it."}, status=status.HTTP_400_BAD_REQUEST), None
    return local_phone(number), slot


def _link_phone(customer, number, slot):
    """Save `number` as the customer's primary/secondary phone; returns a
    sentence for the success message. Called inside the assign transaction."""
    from apps.payments.services.phone_hash import hash_phone
    h = hash_phone(number)
    if h in (customer.phone_hash, customer.secondary_phone_hash):
        return f"{number} was already on {customer.username}'s account"
    if slot == 'primary' or not customer.phone_number:
        # The old primary number is kept as the secondary rather than lost,
        # unless that would push out an existing secondary.
        if customer.phone_number and not customer.secondary_phone_number:
            customer.secondary_phone_number = customer.phone_number
        customer.phone_number = number
        slot = 'primary'
    else:
        customer.secondary_phone_number = number
    customer.save(update_fields=['phone_number', 'phone_hash', 'secondary_phone_number', 'secondary_phone_hash'])
    return f"{number} saved as their {slot} phone; payments from it now match automatically"



@api_view(['POST'])
@permission_classes([RoleAllowed('admin')])
def assign_c2b_payment(request, payment_id):
    """
    Assign an open till (C2B) payment to a subscriber -- POST
    {customer_id, plan_id?}. Works for every payment that hasn't activated
    a plan yet: unmatched payers, payments credited to a balance (including
    to the wrong person), "Activation failed" ones, and ones held back
    waiting for an STK callback.

    The money is only ever counted once: if it already sits in someone's
    balance it's moved (refused if they've spent it); otherwise it's
    credited now. With plan_id, it then pays for that plan straight away
    (purchase_plan: renew/switch/create); without, it stays as balance.

    Optional {link_phone, phone_slot: 'primary'|'secondary'} saves the
    paying number to the customer, so their next till payment from it is
    matched automatically. Safaricom only sends a hash of the payer's
    number, so staff type the number (asked from the customer) and it is
    checked against that hash first -- a typo or someone else's number is
    refused rather than linked, and the hash is never reversed.
    """
    from decimal import Decimal
    from django.db import transaction as db_transaction
    from apps.customers.models import Customer
    from apps.billing.models import Transaction
    from apps.billing.services import purchase_plan
    from apps.notifications.tasks import send_payment_confirmation_sms

    payment = C2BPayment.objects.filter(id=payment_id).first()
    if not payment:
        return Response({'error': 'Payment not found'}, status=status.HTTP_404_NOT_FOUND)
    customer = Customer.objects.filter(id=request.data.get('customer_id'), is_staff=False).first()
    if not customer:
        return Response({'error': 'Choose a subscriber to assign this payment to.'}, status=status.HTTP_400_BAD_REQUEST)
    plan = None
    if request.data.get('plan_id'):
        plan = BillingPlan.objects.filter(id=request.data.get('plan_id'), is_active=True).first()
        if not plan:
            return Response({'error': 'That plan is not available.'}, status=status.HTTP_400_BAD_REQUEST)
        if plan.service_type == 'static':
            return Response({'error': 'Static IP plans are assigned with Recharge on the subscriber.'},
                            status=status.HTTP_400_BAD_REQUEST)

    link_phone, phone_slot = _phone_to_link(request.data, payment)
    if isinstance(link_phone, Response):
        return link_phone

    from apps.billing.activation import deferrable_activation, deferred_note
    amount = Decimal(payment.amount)
    try:
        # The money has arrived: the plan is recorded even if a router can't
        # be reached right now, and switched on there as soon as it answers.
        with deferrable_activation() as deferred, db_transaction.atomic():
            payment = C2BPayment.objects.select_for_update().get(pk=payment.pk)
            # Same rules the Payments list uses to decide whether to offer Assign.
            from apps.payments.services import c2b_state
            state, txn, used_sub = c2b_state.resolve(payment)
            if state == 'utilized':
                plan_name = used_sub.plan.name if used_sub is not None and used_sub.plan_id else 'a plan'
                return Response({'error': f'This payment has already paid for {plan_name}.'},
                                status=status.HTTP_400_BAD_REQUEST)

            # Where the money is now: an existing Transaction without a plan
            # means it was credited to that customer's balance.
            to_credit = amount
            if txn:
                holder = Customer.objects.select_for_update().get(pk=txn.customer_id)
                if holder.pk != customer.pk:
                    if holder.account_balance < amount:
                        return Response({
                            'error': f"{holder.username} has already spent part of this payment from their balance "
                                     f"(KES {holder.account_balance} left), so it can't be moved."
                        }, status=status.HTTP_400_BAD_REQUEST)
                    holder.account_balance -= amount
                    holder.save(update_fields=['account_balance'])
                    txn.customer = customer
                else:
                    to_credit = Decimal('0')  # already in this subscriber's balance
            else:
                txn = Transaction(
                    customer=customer, transaction_id=payment.transaction_id, amount=amount, currency='KES',
                    payment_method='mpesa', mpesa_receipt_number=payment.transaction_id,
                    mpesa_phone_number=payment.msisdn, mpesa_transaction_date=payment.transaction_time,
                    status='completed',
                )

            customer = Customer.objects.select_for_update().get(pk=customer.pk)
            subscription = None
            if plan:
                subscription, _, applied = purchase_plan(customer, plan, to_credit)
                if not applied:
                    db_transaction.set_rollback(True)
                    return Response({
                        'error': f"KES {customer.account_balance} isn't enough for {plan.name} (KES {plan.price}). "
                                 f"Assign without a plan to keep it as balance."
                    }, status=status.HTTP_400_BAD_REQUEST)
            else:
                customer.account_balance += to_credit
                customer.save(update_fields=['account_balance'])

            what = f"activated {plan.name}" if plan else f"credited KES {amount} to balance"
            txn.subscription = subscription
            txn.notes = f"Till payment assigned to {customer.username} by {request.user.username}; {what}"
            txn.save()
            payment.matched_customer = customer
            payment.linked_transaction = txn
            payment.subscription = subscription
            payment.status = 'activated' if subscription else 'matched_no_plan'
            payment.notes = f"Assigned to {customer.username} by {request.user.username}; {what}"
            payment.save(update_fields=['matched_customer', 'linked_transaction', 'subscription', 'status', 'notes'])
            linked = _link_phone(customer, link_phone, phone_slot) if link_phone else ''

            event = 'payment_confirmation' if subscription else 'balance_credit'
            sub_id = subscription.id if subscription else None
            customer_id = customer.id
            db_transaction.on_commit(
                lambda: send_payment_confirmation_sms.delay(customer_id, event, str(amount), sub_id), robust=True)
    except Exception as e:
        logger.error(f"Assigning C2B payment {payment.transaction_id} failed: {e}", exc_info=True)
        return Response({'error': f'Could not assign the payment: {e}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    customer.refresh_from_db()
    return Response({
        'success': True,
        'message': f"{payment.transaction_id} assigned to {customer.username}: "
                   + (f"{plan.name} activated" if plan else f"KES {amount} credited to their balance")
                   + (f". {linked}" if linked else '')
                   + deferred_note(deferred),
        'account_balance': customer.account_balance,
    })
