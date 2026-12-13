from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from apps.billing.models import BillingPlan, Subscription, Transaction, UsageRecord
from apps.billing.serializers import (
    BillingPlanSerializer, SubscriptionSerializer,
    TransactionSerializer, UsageRecordSerializer
)
from apps.customers.permissions import RoleAllowed


class BillingPlanViewSet(viewsets.ModelViewSet):
    """
    Billing plans. List/retrieve are public (the captive portal and
    customer app need to show plans to unauthenticated users) and only ever
    return active, non-promo plans for non-staff callers. Create/update/delete
    are admin-only.
    """
    serializer_class = BillingPlanSerializer

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [AllowAny()]
        return [RoleAllowed('admin')()]

    def get_queryset(self):
        user = self.request.user
        if user and user.is_authenticated and user.is_staff:
            return BillingPlan.objects.all()
        return BillingPlan.objects.filter(is_active=True, is_promo=False)

    @action(detail=False, methods=['get'], url_path='csv-template')
    def csv_template(self, request):
        """Downloadable CSV template for bulk-importing billing plans."""
        import csv
        from django.http import HttpResponse

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="billing_plans_template.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'name', 'service_type', 'price', 'duration_value', 'duration_unit',
            'download_speed', 'upload_speed', 'data_limit_gb', 'fup_limit_gb',
            'fup_download_speed', 'fup_upload_speed', 'mikrotik_profile',
            'description', 'is_active',
        ])
        writer.writerow([
            'Home 10Mbps', 'pppoe', '2000', '30', 'days',
            '10', '10', '', '', '', '', 'home-10mb',
            'Standard home package', 'true',
        ])
        return response

    @action(detail=False, methods=['post'], url_path='import-csv')
    def import_csv(self, request):
        """
        Bulk-create billing plans from an uploaded CSV (see csv_template for
        the expected columns). service_type must be one of pppoe/hotspot/
        static; data_limit_gb and is_active are optional (blank = unlimited
        / active). Every row is validated independently -- one bad row
        doesn't block the rest.
        """
        import csv
        import io
        from decimal import Decimal, InvalidOperation
        from django.db.models.functions import Lower, Trim

        csv_file = request.FILES.get('file')
        if not csv_file:
            return Response({'error': 'file is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            decoded = csv_file.read().decode('utf-8-sig')
        except UnicodeDecodeError:
            return Response({'error': 'File must be UTF-8 encoded CSV'}, status=status.HTTP_400_BAD_REQUEST)

        reader = csv.DictReader(io.StringIO(decoded))
        required_cols = {'name', 'service_type', 'price', 'download_speed', 'upload_speed', 'mikrotik_profile'}
        if not required_cols.issubset(set(reader.fieldnames or [])):
            missing = required_cols - set(reader.fieldnames or [])
            return Response(
                {'error': f'CSV is missing required column(s): {", ".join(sorted(missing))}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        valid_service_types = {choice[0] for choice in BillingPlan.SERVICE_TYPE_CHOICES}
        created, errors = [], []
        for i, row in enumerate(reader, start=2):  # row 1 is the header
            name = (row.get('name') or '').strip()
            service_type = (row.get('service_type') or '').strip().lower()
            mikrotik_profile = (row.get('mikrotik_profile') or '').strip()

            if not name or not mikrotik_profile:
                errors.append({'row': i, 'name': name, 'error': 'name and mikrotik_profile are required'})
                continue
            if BillingPlan.objects.annotate(
                normalized_name=Lower(Trim('name'))
            ).filter(normalized_name=name.lower()).exists():
                errors.append({'row': i, 'name': name, 'error': 'a billing plan with this name already exists'})
                continue
            if service_type not in valid_service_types:
                errors.append({'row': i, 'name': name, 'error': f'service_type must be one of {", ".join(sorted(valid_service_types))}'})
                continue

            try:
                price = float((row.get('price') or '').strip())
                download_speed = int((row.get('download_speed') or '').strip())
                upload_speed = int((row.get('upload_speed') or '').strip())
            except ValueError:
                errors.append({'row': i, 'name': name, 'error': 'price/download_speed/upload_speed must be numeric'})
                continue

            data_limit_raw = (row.get('data_limit_gb') or '').strip()
            data_limit_gb = None
            if data_limit_raw:
                try:
                    data_limit_gb = Decimal(data_limit_raw)
                    if not data_limit_gb.is_finite() or data_limit_gb < 0:
                        raise InvalidOperation
                except (InvalidOperation, ValueError):
                    errors.append({'row': i, 'name': name, 'error': 'data_limit_gb must be a non-negative number or blank'})
                    continue

            fup_raw = {
                'fup_limit_gb': (row.get('fup_limit_gb') or '').strip(),
                'fup_download_speed': (row.get('fup_download_speed') or '').strip(),
                'fup_upload_speed': (row.get('fup_upload_speed') or '').strip(),
            }
            fup_values = {key: None for key in fup_raw}
            if any(fup_raw.values()):
                if not all(fup_raw.values()):
                    errors.append({'row': i, 'name': name, 'error': 'FUP limit and both FUP speeds must all be set or all be blank'})
                    continue
                try:
                    fup_values = {key: int(value) for key, value in fup_raw.items()}
                except ValueError:
                    errors.append({'row': i, 'name': name, 'error': 'FUP values must be whole numbers'})
                    continue
                if min(fup_values.values()) < 1:
                    errors.append({'row': i, 'name': name, 'error': 'FUP values must be at least 1'})
                    continue
                if fup_values['fup_download_speed'] > download_speed or fup_values['fup_upload_speed'] > upload_speed:
                    errors.append({'row': i, 'name': name, 'error': 'FUP speeds cannot exceed the plan speeds'})
                    continue
                if data_limit_gb is not None and fup_values['fup_limit_gb'] >= data_limit_gb:
                    errors.append({'row': i, 'name': name, 'error': 'FUP threshold must be below data_limit_gb'})
                    continue

            duration_unit = (row.get('duration_unit') or 'days').strip().lower()
            if duration_unit not in {c[0] for c in BillingPlan.DURATION_UNIT_CHOICES}:
                errors.append({'row': i, 'name': name, 'error': 'duration_unit must be one of minutes/hours/days/months'})
                continue
            duration_raw = (row.get('duration_value') or '').strip()
            try:
                duration_value = int(duration_raw) if duration_raw else 30
            except ValueError:
                errors.append({'row': i, 'name': name, 'error': 'duration_value must be a whole number'})
                continue

            is_active_raw = (row.get('is_active') or 'true').strip().lower()
            is_active = is_active_raw not in {'false', '0', 'no'}

            plan = BillingPlan.objects.create(
                name=name,
                description=(row.get('description') or '').strip(),
                service_type=service_type,
                download_speed=download_speed,
                upload_speed=upload_speed,
                price=price,
                duration_value=duration_value,
                duration_unit=duration_unit,
                duration_days=duration_value if duration_unit == 'days' else 30,
                data_limit_gb=data_limit_gb,
                **fup_values,
                mikrotik_profile=mikrotik_profile,
                is_active=is_active,
            )
            created.append({'row': i, 'name': plan.name, 'id': plan.id})

        return Response({
            'success': True,
            'created_count': len(created),
            'error_count': len(errors),
            'created': created,
            'errors': errors,
        })


class SubscriptionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    View customer subscriptions
    """
    serializer_class = SubscriptionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Subscription.objects.filter(customer=self.request.user)

    @action(detail=False, methods=['get'])
    def current(self, request):
        """
        Get current active subscription
        """
        subscription = Subscription.objects.filter(
            customer=request.user,
            status='active'
        ).first()
    
        if subscription:
            serializer = self.get_serializer(subscription)
            return Response(serializer.data)
    
        return Response({
            'message': 'No active subscription'
        }, status=status.HTTP_404_NOT_FOUND)


class TransactionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    View payment transactions
    """
    serializer_class = TransactionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Transaction.objects.filter(customer=self.request.user)


class UsageRecordViewSet(viewsets.ReadOnlyModelViewSet):
    """
    View usage records
    """
    serializer_class = UsageRecordSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return UsageRecord.objects.filter(customer=self.request.user)

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """This customer's usage: current plan period and all time."""
        from apps.billing.usage_stats import usage_summary
        return Response(usage_summary(request.user))


from rest_framework.views import APIView
from rest_framework.permissions import IsAdminUser
from django.utils import timezone
from datetime import timedelta
from django.db import transaction
import random
import string
from apps.notifications.tasks import send_welcome_notification, send_voucher_notification
from apps.billing.models import Voucher, VoucherBatch
from apps.billing.serializers import (
    VoucherBatchSerializer, VoucherGenerationSerializer, VoucherRedeemSerializer
)


# Voucher codes: 4 letters, typed on a phone at a hotspot, so short and
# unambiguous. I and O are left out (read as 1 and 0); stored uppercase and
# matched case-insensitively. 24^4 = 331,776 possible codes.
VOUCHER_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
VOUCHER_CODE_LENGTH = 4

# A 4-letter code is guessable, and redeem is public, so wrong guesses are
# limited. Hotspot users at one site share the router's public IP, so the
# per-IP limit is generous (it mainly stops someone scripting from outside)
# and the per-device (MAC) limit is the tight one.
REDEEM_FAILURES_PER_MAC = 5
REDEEM_FAILURES_PER_IP = 30
REDEEM_FAILURE_WINDOW = 15 * 60


def _new_voucher_codes(count):
    """`count` unique codes that don't clash with any voucher or username (any case)."""
    import secrets
    from apps.customers.models import Customer

    codes = set()
    attempts = 0
    while len(codes) < count:
        attempts += 1
        if attempts > count * 50:
            raise ValueError('Ran out of free voucher codes; use up or delete old vouchers first.')
        code = ''.join(secrets.choice(VOUCHER_CODE_ALPHABET) for _ in range(VOUCHER_CODE_LENGTH))
        if code in codes:
            continue
        if Voucher.objects.filter(code__iexact=code).exists() or Customer.objects.filter(username__iexact=code).exists():
            continue
        codes.add(code)
    return list(codes)


def _redeem_client_keys(request, mac_address):
    forwarded = (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0].strip()
    ip = forwarded or request.META.get('REMOTE_ADDR', '')
    keys = [(f'voucher-fail:ip:{ip}', REDEEM_FAILURES_PER_IP)]
    if mac_address:
        keys.append((f'voucher-fail:mac:{mac_address}', REDEEM_FAILURES_PER_MAC))
    return keys


def _redeem_blocked(keys):
    from django.core.cache import cache
    return any((cache.get(key) or 0) >= limit for key, limit in keys)


def _record_redeem_failure(keys):
    from django.core.cache import cache
    for key, _ in keys:
        if cache.add(key, 1, REDEEM_FAILURE_WINDOW):
            continue
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, REDEEM_FAILURE_WINDOW)


class VoucherBatchViewSet(viewsets.ReadOnlyModelViewSet):
    """
    List voucher batches
    """
    queryset = VoucherBatch.objects.all()
    serializer_class = VoucherBatchSerializer
    permission_classes = [RoleAllowed('admin', 'sales')]

    @action(detail=False, methods=['get'], url_path='sales-contacts')
    def sales_contacts(self, request):
        """
        Who a batch can be sent to: the sales contacts from Settings ->
        Notifications, plus every active staff account with the Sales role
        (its phone/email). Served here rather than from the notification
        settings so sales staff, who can't read those settings, can use it.
        """
        from apps.customers.models import Customer
        from apps.notifications.models import NotificationSettings
        ns = NotificationSettings.load()
        contacts = []
        for u in Customer.objects.filter(is_staff=True, is_active=True, role='sales').order_by('first_name', 'username'):
            name = u.get_full_name() or u.username
            if u.phone_number:
                contacts.append({'name': name, 'kind': 'phone', 'value': u.phone_number})
            if u.email:
                contacts.append({'name': name, 'kind': 'email', 'value': u.email})
        known = {c['value'].lower() for c in contacts}
        contacts += [{'name': 'Sales contact', 'kind': 'phone', 'value': p} for p in ns.sales_phone_list() if p.lower() not in known]
        contacts += [{'name': 'Sales contact', 'kind': 'email', 'value': e} for e in ns.sales_email_list() if e not in known]
        return Response({'contacts': contacts, 'email_enabled': ns.email_enabled})

    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """
        Hand a batch's unused codes to sales people: {phones: [...],
        emails: [...], channels: ['sms'|'whatsapp']}. Phones get the codes as
        a text on each chosen channel; emails get a table plus a CSV. Used
        and expired codes are left out. Records who it went to on the batch.
        """
        from apps.notifications.admin_emails import send_voucher_batch
        batch = self.get_object()
        phones = [str(p).strip() for p in request.data.get('phones') or [] if str(p).strip()]
        emails = [str(e).strip().lower() for e in request.data.get('emails') or [] if str(e).strip()]
        channels = [c for c in request.data.get('channels') or ['sms'] if c in ('sms', 'whatsapp')]
        if not phones and not emails:
            return Response({'error': 'Choose at least one phone number or email address'}, status=status.HTTP_400_BAD_REQUEST)
        if phones and not channels:
            return Response({'error': 'Choose SMS and/or WhatsApp for the phone numbers'}, status=status.HTTP_400_BAD_REQUEST)
        from apps.payments.services.phone_hash import normalize_phone
        bad = [p for p in phones if not (normalize_phone(p).isdigit() and len(normalize_phone(p)) == 12)]
        if bad:
            return Response({'error': f"Not valid phone number(s): {', '.join(bad)}"}, status=status.HTTP_400_BAD_REQUEST)
        if not batch.vouchers.filter(status='active').exists():
            return Response({'error': 'This batch has no unused vouchers left'}, status=status.HTTP_400_BAD_REQUEST)
        from django.utils import timezone
        batch.sent_to = ', '.join(phones + emails)[:500]
        batch.sent_at = timezone.now()
        batch.save(update_fields=['sent_to', 'sent_at'])
        send_voucher_batch.delay(batch.id, phones, emails, channels, request.user.username)
        return Response({'queued': len(phones) * len(channels) + len(emails)})


class VoucherGenerationView(APIView):
    """
    Generate bulk vouchers (admin/sales only)
    """
    permission_classes = [RoleAllowed('admin', 'sales')]

    def post(self, request):
        serializer = VoucherGenerationSerializer(data=request.data)
        if serializer.is_valid():
            quantity = serializer.validated_data['quantity']
            value = serializer.validated_data.get('value')
            plan_id = serializer.validated_data.get('plan_id')
            note = serializer.validated_data.get('note', '')
        
            plan = None
            if plan_id:
                try:
                    plan = BillingPlan.objects.get(id=plan_id)
                    value = plan.price # Use plan price as value if not explicit
                except BillingPlan.DoesNotExist:
                     return Response({'error': 'Invalid plan ID'}, status=status.HTTP_400_BAD_REQUEST)
        
            # Create Batch
            with transaction.atomic():
                batch = VoucherBatch.objects.create(
                    quantity=quantity,
                    value=value or 0,
                    plan=plan,
                    generated_by=request.user,
                    note=note
                )
            
                vouchers_to_create = []
                try:
                    codes = _new_voucher_codes(quantity)
                except ValueError as e:
                    transaction.set_rollback(True)
                    return Response({'error': str(e)}, status=status.HTTP_409_CONFLICT)

                for code in codes:
                    vouchers_to_create.append(Voucher(
                        batch=batch,
                        code=code,
                        amount=value or 0,
                        plan=plan,
                        status='active'
                    ))
            
                Voucher.objects.bulk_create(vouchers_to_create)
        
            # Superadmins get the generated codes by email.
            from apps.notifications.admin_emails import email_vouchers_generated
            batch_id = batch.id
            transaction.on_commit(lambda: email_vouchers_generated.delay(batch_id), robust=True)

            # Refetch batch to include vouchers in serialization
            batch = VoucherBatch.objects.prefetch_related('vouchers').get(id=batch.id)
        
            return Response(
                VoucherBatchSerializer(batch).data,
                status=status.HTTP_201_CREATED
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class VoucherSendView(APIView):
    """
    Deliver an unused voucher's code to a recipient over SMS/WhatsApp/
    Telegram (admin/sales only) -- sending doesn't consume the voucher,
    only redemption does that.
    """
    permission_classes = [RoleAllowed('admin', 'sales')]

    def post(self, request, voucher_id):
        recipient = (request.data.get('recipient') or '').strip()
        channel = request.data.get('channel')

        if channel not in ('sms', 'whatsapp', 'telegram'):
            return Response({'error': 'channel must be sms, whatsapp, or telegram'}, status=status.HTTP_400_BAD_REQUEST)
        if not recipient:
            return Response({'error': 'recipient is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            voucher = Voucher.objects.get(id=voucher_id)
        except Voucher.DoesNotExist:
            return Response({'error': 'Voucher not found'}, status=status.HTTP_404_NOT_FOUND)

        if voucher.status != 'active':
            return Response({'error': 'This voucher has already been used or expired'}, status=status.HTTP_400_BAD_REQUEST)

        send_voucher_notification.delay(voucher.id, recipient, channel)
        return Response({'success': True, 'message': f'Voucher code queued for delivery via {channel}'})


class VoucherRedeemView(APIView):
    """
    Redeem a voucher code
    """
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = VoucherRedeemSerializer(data=request.data)
        if serializer.is_valid():
            # Not case sensitive: "abcd", "AbCd" and "ABCD" are the same code.
            code = serializer.validated_data['code'].strip().upper()
            mac_address = (serializer.validated_data.get('mac_address') or '').strip().upper().replace('-', ':') or None

            client_keys = _redeem_client_keys(request, mac_address)
            if _redeem_blocked(client_keys):
                return Response(
                    {'error': 'Too many wrong voucher codes. Please wait 15 minutes and try again.'},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )

            voucher = Voucher.objects.select_related('plan').filter(code__iexact=code).first()
            if not voucher:
                _record_redeem_failure(client_keys)
                return Response({'error': 'Invalid voucher code'}, status=status.HTTP_400_BAD_REQUEST)
        
            if voucher.status != 'active':
                return Response({'error': 'Voucher has already been used'}, status=status.HTTP_400_BAD_REQUEST)
        
            if voucher.expiry_date and voucher.expiry_date < timezone.now():
                return Response({'error': 'Voucher has expired'}, status=status.HTTP_400_BAD_REQUEST)

            # Check if voucher has a plan associated (REQUIRED for auto-account creation)
            if not voucher.plan:
                 return Response({'error': 'This voucher is not linked to a plan. Cannot auto-redeem.'}, status=status.HTTP_400_BAD_REQUEST)
        
            # Redeem logic
            with transaction.atomic():
                # Lock voucher row
                voucher = Voucher.objects.select_for_update().get(id=voucher.id)
            
                if voucher.status != 'active':
                     return Response({'error': 'Voucher already used'}, status=status.HTTP_400_BAD_REQUEST)

                if voucher.plan.is_promo:
                    if not mac_address:
                        return Response({'error': 'Device MAC address is required to redeem a promo voucher'}, status=status.HTTP_400_BAD_REQUEST)
                    week_ago = timezone.now() - timedelta(days=7)
                    if Voucher.objects.filter(
                        plan__is_promo=True, used_mac=mac_address, used_at__gte=week_ago
                    ).exists():
                        return Response(
                            {'error': 'This device has already used a promo voucher in the last 7 days'},
                            status=status.HTTP_400_BAD_REQUEST
                        )
            
                # 1. Create Customer
                # Check if user already exists
                from apps.customers.models import Customer
            
                username = voucher.code
                if Customer.objects.filter(username=username).exists():
                     # User exists, append random 3 digits to ensure unique new user record
                     import random
                     suffix = ''.join(random.choices('0123456789', k=3))
                     username = f"{voucher.code}{suffix}"
            
                customer = Customer.objects.create(
                    username=username,
                    # Inherit service type from the plan
                    service_type=voucher.plan.service_type,
                    status='active',
                    phone_number='',
                    first_name='',
                    last_name='',
                )
            
                customer.set_password(voucher.code) # Password = Voucher Code
            
                # Set credentials based on plan service type
                if voucher.plan.service_type in ['pppoe', 'both']:
                    customer.pppoe_username = customer.username
                    customer.pppoe_password = voucher.code
            
                if voucher.plan.service_type in ['hotspot', 'both']:
                    customer.hotspot_username = customer.username
                    customer.hotspot_password = voucher.code
                    if mac_address:
                        customer.hotspot_mac_address = mac_address

                customer.save()
                transaction.on_commit(
                    lambda: send_welcome_notification.delay(customer.id, voucher.code)
                )

                # Logic used to vary if using get_or_create, now significantly simplified for "always create new" logic requested
                created = True
            
                # 2. Update Voucher
                voucher.status = 'used'
                voucher.used_by = customer
                voucher.used_at = timezone.now()
                voucher.used_mac = mac_address or ''
                voucher.save()
            
                # 3. Create Subscription
                from apps.billing.models import Subscription
            
                # Calculate expiry
                expiry_date = voucher.plan.expiry_from(timezone.now())
            
                Subscription.objects.create(
                    customer=customer,
                    plan=voucher.plan,
                    expiry_date=expiry_date,
                    status='active'
                )
            
                # 4. Generate Tokens
                from rest_framework_simplejwt.tokens import RefreshToken
                from apps.customers.serializers import CustomerSerializer

                refresh = RefreshToken.for_user(customer)

            # PPPoE has no "instant login" the way Hotspot does -- there's no
            # captive-portal form that can authenticate a PPPoE session, it
            # requires the customer's own router to dial in with these
            # credentials. The router-side secret is already created/enabled
            # at this point (via the Subscription save above), so the only
            # thing left is making sure the customer actually gets the
            # credentials they need to configure their router -- the portal
            # UI has no other way to show them, since CustomerSerializer's
            # password fields are gated to an authenticated request matching
            # this customer, which this request never is (voucher redemption
            # is anonymous until the tokens above are issued).
            message = f'Voucher redeemed! Subscribed to {voucher.plan.name}.'
            if voucher.plan.service_type in ['pppoe', 'both']:
                message += ' Configure your router with the PPPoE credentials shown to connect.'

            return Response({
                'success': True,
                'message': message,
                'customer': CustomerSerializer(customer).data,
                'credentials': {
                    'portal_username': customer.username,
                    'portal_password': voucher.code,
                    'pppoe_username': customer.pppoe_username,
                    'pppoe_password': customer.pppoe_password,
                    'hotspot_username': customer.hotspot_username,
                    'hotspot_password': customer.hotspot_password,
                },
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                }
            })

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ManualSubscriptionView(APIView):
    """
    Manually create a customer (PPPoE or Hotspot) -- or renew/assign a plan
    to an existing one, by username -- and activate their subscription.
    When a new customer is created, portal login and PPPoE/Hotspot
    credentials (same username/password, matching the self-service
    registration flow) are issued and returned once so the admin can hand
    them to the customer, and (unless `send_login_details` is false) sent
    to the customer's phone and email by send_login_details.

    This is the only way a PPPoE/static customer account is created: public
    self-registration was removed, so every subscriber is set up by staff
    with a phone number on file.

    `plan_id` is optional. The usual flow is register only: staff create
    the account, the customer gets the login details and signs in to the
    portal to buy their plan (STK / paybill), so no money is recorded here.
    With a plan, it is activated now and recorded as a cash payment.
    Who may pass a plan:
      - a NEW customer: admins only. Technicians and sales register the
        account and the customer pays for their own plan, so every new
        customer's first payment goes through M-Pesa, not cash in hand;
      - an EXISTING customer (renew by username): admin and sales;
      - technicians never record a payment here.
    """
    permission_classes = [RoleAllowed('admin', 'sales', 'technician')]

    def post(self, request):
        from apps.customers.models import Customer
        from apps.payments.services.phone_hash import local_phone, normalize_phone

        data = request.data
        username = (data.get('username') or '').strip()
        plan_id = data.get('plan_id')
        password = data.get('password') or ''
        service_type = data.get('service_type') or 'pppoe'
        send_details = str(data.get('send_login_details', True)).lower() not in ('false', '0', 'no', '')

        if not username:
            return Response({'error': 'username is required'}, status=status.HTTP_400_BAD_REQUEST)

        role = 'admin' if request.user.is_superuser else getattr(request.user, 'role', '')
        is_technician = role == 'technician'
        plan = None
        if plan_id not in (None, ''):
            if is_technician:
                return Response({'error': 'Technicians register the account only; the customer buys their plan '
                                          'after logging in with the details they receive.'},
                                status=status.HTTP_403_FORBIDDEN)
            try:
                plan = BillingPlan.objects.get(id=plan_id)
            except (BillingPlan.DoesNotExist, TypeError, ValueError):
                return Response({'error': 'Invalid plan ID'}, status=status.HTTP_400_BAD_REQUEST)

        created_new = False
        customer = Customer.objects.filter(username=username).first()

        if customer and plan is None:
            return Response({'error': f'"{username}" is already registered. Choose another username'
                                      + ('.' if is_technician else ', or pick a plan to renew theirs.')},
                            status=status.HTTP_400_BAD_REQUEST)
        if not customer and plan is not None and role != 'admin':
            return Response({'error': 'A new customer is registered without a plan: they buy it themselves after '
                                      'logging in with the details they receive. Only an admin can activate a '
                                      'plan during registration.'},
                            status=status.HTTP_403_FORBIDDEN)

        if not customer:
            phone_number = (data.get('phone_number') or '').strip()
            if not phone_number:
                return Response({'error': "The customer's phone number is required."},
                                status=status.HTTP_400_BAD_REQUEST)
            full = normalize_phone(phone_number)
            if not (full.isdigit() and len(full) == 12):
                return Response({'error': 'Enter a valid phone number, e.g. 0712345678.'},
                                status=status.HTTP_400_BAD_REQUEST)
            # Stored as 07XXXXXXXX like every other customer record.
            phone_number = local_phone(phone_number)

            if not password:
                password = ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))

            customer = Customer.objects.create(
                username=username,
                email=data.get('email', ''),
                phone_number=phone_number,
                first_name=data.get('first_name', ''),
                last_name=data.get('last_name', ''),
                service_type=service_type,
                status='pending',
                is_verified=True,
            )
            customer.set_password(password)
            if service_type in ['pppoe', 'both']:
                customer.pppoe_username = username
                customer.pppoe_password = password
            if service_type in ['hotspot', 'both']:
                customer.hotspot_username = username
                customer.hotspot_password = password
            if service_type == 'static':
                static_ip = (data.get('static_ip_address') or '').strip()
                if not static_ip:
                    customer.delete()
                    return Response({'error': 'static_ip_address is required for Static IP customers'}, status=status.HTTP_400_BAD_REQUEST)
                customer.static_ip_address = static_ip
            customer.save()
            created_new = True
            if send_details:
                # Replaces the generic welcome for staff-created accounts: it
                # carries the same greeting plus the portal and PPPoE logins.
                from apps.notifications.tasks import send_login_details
                transaction.on_commit(lambda: send_login_details.delay(customer.id, password), robust=True)
        elif plan.service_type == 'static' and not customer.static_ip_address:
            static_ip = (data.get('static_ip_address') or '').strip()
            if not static_ip:
                return Response(
                    {'error': 'static_ip_address is required to assign a Static IP plan to this customer'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            customer.static_ip_address = static_ip
            customer.service_type = 'static'
            customer.save(update_fields=['static_ip_address', 'service_type'])

        if plan is None:
            # Register only: the customer buys their plan themselves.
            return Response({
                'success': True,
                'message': f'{customer.username} registered. They can log in and buy a plan.',
                **self._credentials(customer, password, send_details),
            })

        from apps.billing.activation import deferrable_activation, deferred_note
        from apps.billing.services import apply_subscription
        # Recorded even if a router is unreachable; switched on there as soon
        # as it answers (apps.billing.activation).
        with deferrable_activation() as deferred:
            subscription, credited = apply_subscription(customer, plan)

        manual_txn = Transaction.objects.create(
            customer=customer,
            subscription=subscription,
            transaction_id='MANUAL-' + ''.join(random.choices(string.ascii_uppercase + string.digits, k=10)),
            amount=plan.price,
            payment_method='cash',
            status='completed',
            notes=f"Manual activation by {request.user.username}"
        )
        # Superadmins get an email for every manual activation (Settings -> Notifications).
        from apps.notifications.admin_emails import email_manual_topup
        transaction.on_commit(lambda: email_manual_topup.delay(manual_txn.id), robust=True)

        message = f'Subscription activated for {customer.username}'
        if credited:
            message += f' (KES {credited} left over from the switch, added to their balance)'
        message += deferred_note(deferred)

        response_data = {
            'success': True,
            'message': message,
            'subscription_id': subscription.id,
        }
        if created_new:
            response_data.update(self._credentials(customer, password, send_details))
        return Response(response_data)

    @staticmethod
    def _credentials(customer, password, send_details):
        """The new account's logins (shown once) and where they were sent."""
        return {
            'login_details_sent_to': [x for x in (customer.phone_number, customer.email) if x] if send_details else [],
            'credentials': {
                'portal_username': customer.username,
                'portal_password': password,
                'pppoe_username': customer.pppoe_username,
                'pppoe_password': customer.pppoe_password,
                'hotspot_username': customer.hotspot_username,
                'hotspot_password': customer.hotspot_password,
                'static_ip_address': customer.static_ip_address,
            },
        }


class PurchaseQuoteView(APIView):
    """
    GET ?plan_id= -- what the logged-in customer would be charged for
    `plan` right now: the full price for a first purchase or renewal, or
    only the top-up when switching from a different active plan (price
    minus the unused value left on it; see quote_plan_purchase). The
    checkout shows this before sending the STK prompt, and uses
    `balance_covers` to offer "switch from balance" instead.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.billing.services import is_upgrade_keeping_end_date, quote_plan_purchase

        try:
            plan = BillingPlan.objects.get(id=request.query_params.get('plan_id'), is_active=True)
        except (BillingPlan.DoesNotExist, TypeError, ValueError):
            return Response({'error': 'Invalid plan ID'}, status=status.HTTP_400_BAD_REQUEST)
        use_balance = request.query_params.get('use_balance') in ('1', 'true', 'yes')
        q = quote_plan_purchase(request.user, plan, use_balance=use_balance)
        sub = q['current_subscription']
        balance = request.user.account_balance
        return Response({
            'plan_id': plan.id,
            'price': q['price'],
            'credit': q['credit'],
            'balance_used': q['balance_used'],
            'amount_due': q['amount_due'],
            'is_switch': bool(q['current_plan']),
            # Upgrade: the plan changes now and the current end date stays;
            # `amount_due` is the difference for the days left.
            'keeps_end_date': bool(q['current_plan']) and is_upgrade_keeping_end_date(sub, plan),
            'current_plan': ({'id': q['current_plan'].id, 'name': q['current_plan'].name} if q['current_plan'] else None),
            'current_expiry': sub.expiry_date if sub else None,
            'account_balance': balance,
            # Paying from balance needs price <= balance + credit (purchase_plan_from_balance).
            'balance_covers': balance + q['credit'] >= plan.price,
        })


class PurchaseWithBalanceView(APIView):
    """
    Self-service counterpart to SubscriberViewSet.switch_plan (admin-only):
    a logged-in customer buys/renews/upgrades/downgrades their own
    subscription paid entirely out of their own account_balance, with no
    M-Pesa STK push involved -- see apps.billing.services.purchase_plan_from_balance.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        import random
        import string
        from apps.billing.services import purchase_plan_from_balance, InsufficientBalance

        customer = request.user
        try:
            plan = BillingPlan.objects.get(id=request.data.get('plan_id'), is_active=True)
        except (BillingPlan.DoesNotExist, TypeError, ValueError):
            return Response({'error': 'Invalid plan ID'}, status=status.HTTP_400_BAD_REQUEST)

        if plan.service_type == 'static':
            return Response(
                {'error': 'This plan requires setup by our team. Please contact support.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            subscription, credited = purchase_plan_from_balance(customer, plan)
        except InsufficientBalance as e:
            return Response({
                'error': f"Insufficient balance: KES {e.available} available, KES {e.required} required for {plan.name}."
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response(
                {'error': f'Could not activate this plan: {e}'},
                status=status.HTTP_502_BAD_GATEWAY
            )

        Transaction.objects.create(
            customer=customer,
            subscription=subscription,
            transaction_id='SELFBAL-' + ''.join(random.choices(string.ascii_uppercase + string.digits, k=10)),
            amount=plan.price,
            payment_method='balance',
            status='completed',
            notes=(
                f"Self-service purchase from balance"
                + (f" (net cost KES {plan.price - credited} after the switch credit)" if credited else "")
            ),
        )

        return Response({
            'success': True,
            'message': f'You are now on {plan.name}',
            'account_balance': customer.account_balance,
        })


class PPPoEImportTemplateView(APIView):
    """Downloadable CSV template for bulk-importing PPPoE customers."""
    permission_classes = [RoleAllowed('admin', 'sales')]

    def get(self, request):
        import csv
        from django.http import HttpResponse

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="pppoe_users_template.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'username', 'password', 'first_name', 'last_name', 'phone_number',
            'email', 'plan_name', 'expiry_date',
        ])
        writer.writerow([
            'jdoe', 'SecurePass123', 'John', 'Doe', '0712345678',
            'jdoe@example.com', 'Home 10Mbps', '',
        ])
        return response


class PPPoEBulkImportView(APIView):
    """
    Bulk-create PPPoE customers from an uploaded CSV (see
    PPPoEImportTemplateView for the expected columns). Each row's username/
    password become BOTH the portal login and the PPPoE login, matching
    ManualSubscriptionView's convention for a single manually-created
    customer -- and each row immediately activates on the router the same
    way (via Subscription's post_save signal), so an imported user is fully
    ready to connect, not just a DB row.

    Existing usernames are rejected per-row rather than modified -- this is
    for onboarding customers who don't exist in the system yet, not for
    bulk-editing existing ones. A PPPoE secret of the same name already on
    the router (e.g. from a previous billing system) is different: it's
    overwritten with the imported password/plan (see add_pppoe_secret).

    expiry_date (YYYY-MM-DD) is optional: provide it to preserve a
    customer's real remaining time when migrating them in from elsewhere;
    leave it blank for a fresh full-duration subscription starting today.
    No Transaction is created for imported rows -- these aren't real
    payments taken through this system, and fabricating one would distort
    revenue reports.
    """
    permission_classes = [RoleAllowed('admin', 'sales')]

    def post(self, request):
        import csv
        import io
        from datetime import datetime
        from apps.customers.models import Customer

        csv_file = request.FILES.get('file')
        if not csv_file:
            return Response({'error': 'file is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            decoded = csv_file.read().decode('utf-8-sig')
        except UnicodeDecodeError:
            return Response({'error': 'File must be UTF-8 encoded CSV'}, status=status.HTTP_400_BAD_REQUEST)

        reader = csv.DictReader(io.StringIO(decoded))
        required_cols = {'username', 'password', 'plan_name'}
        if not required_cols.issubset(set(reader.fieldnames or [])):
            missing = required_cols - set(reader.fieldnames or [])
            return Response(
                {'error': f'CSV is missing required column(s): {", ".join(sorted(missing))}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        created, errors = [], []

        from apps.notifications.admin_emails import email_new_pppoe_import, suppress_new_customer_emails
        created_ids = []
        suppress = suppress_new_customer_emails()
        suppress.__enter__()
        try:
            for i, row in enumerate(reader, start=2):  # row 1 is the header
                username = (row.get('username') or '').strip()
                password = (row.get('password') or '').strip()
                phone_number = (row.get('phone_number') or '').strip()
                plan_name = (row.get('plan_name') or '').strip()

                if not username or not password or not plan_name:
                    errors.append({'row': i, 'username': username, 'error': 'username, password and plan_name are required'})
                    continue

                if len(password) < 3:
                    errors.append({'row': i, 'username': username, 'error': 'password must be at least 3 characters'})
                    continue

                if Customer.objects.filter(username=username).exists():
                    errors.append({'row': i, 'username': username, 'error': 'Username already exists'})
                    continue

                plan = BillingPlan.objects.filter(name__iexact=plan_name).first()
                if not plan:
                    errors.append({'row': i, 'username': username, 'error': f'No billing plan named "{plan_name}"'})
                    continue

                expiry_raw = (row.get('expiry_date') or '').strip()
                if expiry_raw:
                    try:
                        expiry_date = timezone.make_aware(datetime.strptime(expiry_raw, '%Y-%m-%d'))
                    except ValueError:
                        errors.append({'row': i, 'username': username, 'error': 'expiry_date must be YYYY-MM-DD'})
                        continue
                else:
                    expiry_date = plan.expiry_from(timezone.now())

                try:
                    with transaction.atomic():
                        customer = Customer.objects.create(
                            username=username,
                            email=(row.get('email') or '').strip(),
                            phone_number=phone_number,
                            first_name=(row.get('first_name') or '').strip(),
                            last_name=(row.get('last_name') or '').strip(),
                            service_type='pppoe',
                            status='pending',
                            is_verified=True,
                            pppoe_username=username,
                            pppoe_password=password,
                        )
                        customer.set_password(password)
                        customer.save()

                        Subscription.objects.create(
                            customer=customer,
                            plan=plan,
                            expiry_date=expiry_date,
                            status='active',
                        )
                    created.append({'row': i, 'username': username})
                    created_ids.append(customer.id)
                except Exception as e:
                    errors.append({'row': i, 'username': username, 'error': str(e)})
        finally:
            suppress.__exit__(None, None, None)
        if created_ids:
            # One email for the whole import, not one per customer.
            transaction.on_commit(lambda: email_new_pppoe_import.delay(created_ids), robust=True)

        return Response({
            'success': True,
            'created_count': len(created),
            'error_count': len(errors),
            'created': created,
            'errors': errors,
        })


RENEW_FAILURES_PER_IP = 20
RENEW_FAILURE_WINDOW = 15 * 60


class RenewPortalSessionView(APIView):
    """
    POST {token} -- an expired PPPoE customer's router redirects their web
    traffic to /renew?t=<token> (see apps.network.services.renew_portal);
    this trades that token for a renewal pass: a 60-minute access token
    that can only renew, change plan, use loyalty points and pay
    (RENEW_PASS_ENDPOINTS), with no refresh token. It is NOT a sign-in --
    whoever is on the customer's line can see the link -- so it returns no
    account details beyond a first name to greet them with.

    The token only works while the customer is still parked on the portal,
    so it can't be reused once they've renewed. Bad tokens are counted per
    IP and blocked after a burst, like voucher guesses.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        from django.core.cache import cache
        from apps.network.services.renew_portal import RENEW_PASS_MINUTES, customer_for_token, make_renew_pass

        key = f"renew-fail:{request.META.get('REMOTE_ADDR', '')}"
        if (cache.get(key) or 0) >= RENEW_FAILURES_PER_IP:
            return Response({'error': 'Too many attempts. Please sign in with your username and password.'},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)
        customer = customer_for_token(request.data.get('token'))
        if not customer or not customer.is_active:
            if not cache.add(key, 1, RENEW_FAILURE_WINDOW):
                try:
                    cache.incr(key)
                except ValueError:
                    cache.set(key, 1, RENEW_FAILURE_WINDOW)
            return Response({'error': 'This renewal link has expired. Please sign in with your username and password.'},
                            status=status.HTTP_401_UNAUTHORIZED)
        return Response({
            'pass': make_renew_pass(customer),
            'expires_in': RENEW_PASS_MINUTES * 60,
            'first_name': customer.first_name or customer.username,
        })


class RenewSummaryView(APIView):
    """
    GET -- what the renewal page needs about the signed-in customer: the
    plan they had last (preselected for a one-tap renewal), when it ended,
    whether they're still within it, and whether they're parked on the
    renewal portal right now.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.network.models import PPPoESecret
        customer = request.user
        last = (Subscription.objects.filter(customer=customer).select_related('plan')
                .order_by('-expiry_date').first())
        active = bool(last and last.status == 'active' and last.expiry_date > timezone.now())
        return Response({
            'last_plan': ({'id': last.plan.id, 'name': last.plan.name, 'price': last.plan.price,
                           'is_active': last.plan.is_active} if last else None),
            'last_expiry': last.expiry_date if last else None,
            'is_active': active,
            'parked': PPPoESecret.objects.filter(customer=customer, portal_address__isnull=False).exists(),
            'account_balance': customer.account_balance,
            'phone_number': customer.phone_number,
            'service_type': customer.service_type,
        })
