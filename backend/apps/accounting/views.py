from datetime import timedelta

from django.db.models import Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import Transaction
from apps.customers.permissions import RoleAllowed

from .models import Expense, OtherIncome
from .serializers import ExpenseSerializer, OtherIncomeSerializer


class ExpenseViewSet(viewsets.ModelViewSet):
    """Expense CRUD -- same income-visibility convention as IncomeReportView (admin/sales, not technician)."""
    serializer_class = ExpenseSerializer
    permission_classes = [RoleAllowed('admin', 'sales')]
    queryset = Expense.objects.all()
    filterset_fields = ['category']
    search_fields = ['description', 'notes']
    ordering_fields = ['date', 'amount', 'created_at']

    def get_queryset(self):
        qs = super().get_queryset().select_related('recorded_by', 'charged_customer')
        customer = self.request.query_params.get('charged_customer')
        if customer:
            qs = qs.filter(charged_customer_id=customer)
        return qs

    def perform_create(self, serializer):
        serializer.save(recorded_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        if self.get_object().charge_transaction_id:
            return Response({'error': "This expense is charged to a customer's account. Remove the charge first "
                                      "(that returns the money to their balance), then delete it."},
                            status=status.HTTP_400_BAD_REQUEST)
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def charge(self, request, pk=None):
        """POST {customer_id, amount?} -- charge this expense to a customer's account (from their balance)."""
        from apps.customers.models import Customer
        from .services import ChargeError, charge_expense_to_customer

        expense = self.get_object()
        customer = Customer.objects.filter(pk=request.data.get('customer_id'), is_staff=False).first()
        if not customer:
            return Response({'error': 'Choose a customer.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            charge_expense_to_customer(expense, customer, request.data.get('amount'), by=request.user)
        except ChargeError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except (ValueError, ArithmeticError):
            return Response({'error': 'Enter a valid amount.'}, status=status.HTTP_400_BAD_REQUEST)
        expense.refresh_from_db()
        customer.refresh_from_db()
        return Response({**self.get_serializer(expense).data, 'account_balance': customer.account_balance})

    @action(detail=True, methods=['post'])
    def uncharge(self, request, pk=None):
        """Remove the customer charge: the amount goes back into their balance."""
        from .services import ChargeError, remove_expense_charge

        expense = self.get_object()
        try:
            customer = remove_expense_charge(expense, by=request.user)
        except ChargeError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        expense.refresh_from_db()
        return Response({**self.get_serializer(expense).data, 'account_balance': customer.account_balance})


class OtherIncomeViewSet(viewsets.ModelViewSet):
    """Other-income CRUD -- same income-visibility convention as IncomeReportView (admin/sales, not technician)."""
    serializer_class = OtherIncomeSerializer
    permission_classes = [RoleAllowed('admin', 'sales')]
    queryset = OtherIncome.objects.all()
    filterset_fields = ['category']
    search_fields = ['description', 'notes']
    ordering_fields = ['date', 'amount', 'created_at']

    def perform_create(self, serializer):
        serializer.save(recorded_by=self.request.user)


def _parse_date_range(request):
    """Same start_date/end_date query-param parsing as IncomeReportView, for a consistent date picker UX."""
    # Without dates: the current calendar month in Nairobi time, like the
    # page's default. (It was the last 30 days from timezone.now(), whose
    # .date() is the UTC day -- just after midnight in Nairobi that's still
    # yesterday, so today's expenses fell outside the range.)
    today = timezone.localdate()
    tz = timezone.get_current_timezone()
    start_date = timezone.make_aware(timezone.datetime.combine(today.replace(day=1), timezone.datetime.min.time()), tz)
    next_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    end_date = timezone.make_aware(timezone.datetime.combine(next_month, timezone.datetime.min.time()), tz) \
        - timedelta(microseconds=1)

    start_date_str = request.query_params.get('start_date')
    end_date_str = request.query_params.get('end_date')

    if start_date_str:
        try:
            parsed = timezone.datetime.fromisoformat(start_date_str)
            start_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
            start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
        except (ValueError, TypeError):
            pass
    if end_date_str:
        try:
            parsed = timezone.datetime.fromisoformat(end_date_str)
            end_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
            # A date-only string parses to midnight -- as a range's upper
            # bound that excludes the entire day it names, since almost
            # every transaction happens after 00:00. Push it to the last
            # instant of that day instead.
            end_date = end_date.replace(hour=23, minute=59, second=59, microsecond=999999)
        except (ValueError, TypeError):
            pass

    return start_date, end_date


class ProfitDashboardView(APIView):
    """
    Revenue (real customer payments) + other income - expenses, over a
    date range, with a daily series for charting and an expense category
    breakdown.
    """
    permission_classes = [RoleAllowed('admin', 'sales')]

    def get(self, request):
        start_date, end_date = _parse_date_range(request)
        start_day, end_day = timezone.localtime(start_date).date(), timezone.localtime(end_date).date()

        # 'balance' Transactions are an internal reallocation of money
        # already counted as revenue when it first came in (STK/C2B/cash),
        # not new cash -- e.g. a plan switch paid from existing balance.
        # Counting them too would double-count that money.
        revenue_qs = Transaction.objects.filter(
            status='completed', created_at__range=(start_date, end_date)
        ).exclude(payment_method='balance')
        other_income_qs = OtherIncome.objects.filter(date__range=(start_day, end_day))
        expense_qs = Expense.objects.filter(date__range=(start_day, end_day))

        revenue_total = float(revenue_qs.aggregate(total=Sum('amount'))['total'] or 0)
        other_income_total = float(other_income_qs.aggregate(total=Sum('amount'))['total'] or 0)
        expense_total = float(expense_qs.aggregate(total=Sum('amount'))['total'] or 0)
        total_income = revenue_total + other_income_total

        daily_revenue = {
            r['date']: float(r['total'])
            for r in revenue_qs.annotate(date=TruncDate('created_at')).values('date').annotate(total=Sum('amount'))
        }
        daily_other_income = {
            r['date']: float(r['total'])
            for r in other_income_qs.values('date').annotate(total=Sum('amount'))
        }
        daily_expenses = {
            r['date']: float(r['total'])
            for r in expense_qs.values('date').annotate(total=Sum('amount'))
        }

        all_dates = sorted(set(daily_revenue) | set(daily_other_income) | set(daily_expenses))
        daily_series = []
        for d in all_dates:
            income = daily_revenue.get(d, 0) + daily_other_income.get(d, 0)
            exp = daily_expenses.get(d, 0)
            daily_series.append({
                'date': d,
                'income': round(income, 2),
                'expenses': round(exp, 2),
                'profit': round(income - exp, 2),
            })

        expense_by_category = [
            {
                'category': e['category'],
                'label': dict(Expense.CATEGORY_CHOICES).get(e['category'], e['category']),
                'total': float(e['total']),
            }
            for e in expense_qs.values('category').annotate(total=Sum('amount')).order_by('-total')
        ]

        from apps.analytics.exports import Section, export_format, export_response
        fmt = export_format(request)
        if fmt:
            return export_response(
                fmt,
                filename=f'profit_{start_day}_{end_day}',
                title='Profit & loss',
                subtitle=f"{start_day:%d %b %Y} to {end_day:%d %b %Y} · customer payments exclude balance re-use",
                summary=[
                    ('Customer revenue', f"KES {revenue_total:,.2f}"),
                    ('Other income', f"KES {other_income_total:,.2f}"),
                    ('Expenses', f"KES {expense_total:,.2f}"),
                    ('Profit', f"KES {total_income - expense_total:,.2f}"),
                ],
                # Itemized: every payment, other-income entry and expense
                # in the period, so the export can be checked line by line
                # against M-Pesa statements and receipts (the per-day sums
                # are what the chart on the page is for).
                sections=[
                    Section(['Date', 'Receipt', 'Customer', 'Plan', 'Method', 'Amount (KES)'],
                            [[t.created_at, t.mpesa_receipt_number or t.transaction_id, t.customer.username,
                              t.subscription.plan.name if t.subscription and t.subscription.plan_id else '',
                              t.get_payment_method_display(), float(t.amount)]
                             for t in revenue_qs.select_related('customer', 'subscription__plan').order_by('created_at')],
                            heading='Customer payments', numeric=(5,)),
                    Section(['Date', 'Category', 'Description', 'Notes', 'Amount (KES)'],
                            [[i.date, i.get_category_display(), i.description, i.notes, float(i.amount)]
                             for i in other_income_qs.order_by('date', 'pk')],
                            heading='Other income', numeric=(4,)),
                    Section(['Date', 'Category', 'Description', 'Charged to', 'Notes', 'Amount (KES)'],
                            [[e.date, e.get_category_display(), e.description,
                              e.charged_customer.username if e.charged_customer_id else '', e.notes, float(e.amount)]
                             for e in expense_qs.select_related('charged_customer').order_by('date', 'pk')],
                            heading='Expenses', numeric=(5,)),
                    Section(['Category', 'Expenses (KES)'],
                            [[c['label'], c['total']] for c in expense_by_category],
                            heading='Expenses by category', numeric=(1,)),
                ],
            )

        return Response({
            'start_date': start_day,
            'end_date': end_day,
            'revenue': round(revenue_total, 2),
            'other_income': round(other_income_total, 2),
            'total_income': round(total_income, 2),
            'total_expenses': round(expense_total, 2),
            'profit': round(total_income - expense_total, 2),
            'daily_series': daily_series,
            'expense_by_category': expense_by_category,
        })
