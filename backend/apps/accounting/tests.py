from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounting.models import Expense
from apps.billing.models import Transaction
from apps.customers.models import Customer


class ExpenseChargeToCustomerTests(TestCase):
    """A router bought together with a plan in one payment is charged to the customer's balance."""

    def setUp(self):
        for target in ('apps.customers.signals.network_automation.activate_customer',):
            p = patch(target)
            self.addCleanup(p.stop)
            p.start()
        self.client = APIClient()
        self.admin = Customer.objects.create(username='boss', is_staff=True, role='admin')
        self.client.force_authenticate(self.admin)
        self.customer = Customer.objects.create(username='bob', service_type='pppoe', account_balance=Decimal('3000'))
        self.expense = Expense.objects.create(category='equipment', description='TP-Link router',
                                              amount=Decimal('2500'), date=timezone.localdate())

    def url(self, what):
        return f'/api/accounting/expenses/{self.expense.pk}/{what}/'

    def test_charge_takes_amount_from_balance_and_is_not_revenue(self):
        res = self.client.post(self.url('charge'), {'customer_id': self.customer.pk, 'amount': '2800'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['charged_customer_username'], 'bob')
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.account_balance, Decimal('200'))
        txn = Transaction.objects.get(customer=self.customer)
        self.assertEqual((txn.payment_method, txn.status, txn.amount), ('balance', 'completed', Decimal('2800')))
        dash = self.client.get('/api/accounting/dashboard/').data
        self.assertEqual(float(dash['revenue']), 0)
        self.assertEqual(float(dash['total_expenses']), 2500)

    def test_defaults_to_expense_amount_and_refuses_when_balance_short(self):
        self.customer.account_balance = Decimal('1000')
        self.customer.save(update_fields=['account_balance'])
        res = self.client.post(self.url('charge'), {'customer_id': self.customer.pk}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Record their payment first', res.data['error'])
        self.assertFalse(Transaction.objects.exists())

    def test_uncharge_returns_money_and_delete_is_blocked_while_charged(self):
        self.client.post(self.url('charge'), {'customer_id': self.customer.pk}, format='json')
        self.assertEqual(self.client.delete(f'/api/accounting/expenses/{self.expense.pk}/').status_code, 400)
        # A plain edit can't move the charge.
        self.client.patch(f'/api/accounting/expenses/{self.expense.pk}/', {'charged_amount': '1'}, format='json')
        self.expense.refresh_from_db()
        self.assertEqual(self.expense.charged_amount, Decimal('2500'))
        self.assertEqual(self.client.post(self.url('charge'), {'customer_id': self.customer.pk}, format='json').status_code, 400)
        res = self.client.post(self.url('uncharge'))
        self.assertEqual(res.status_code, 200, res.data)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.account_balance, Decimal('3000'))
        self.assertEqual(Transaction.objects.get().status, 'cancelled')
        self.assertEqual(self.client.delete(f'/api/accounting/expenses/{self.expense.pk}/').status_code, 204)

    def test_technicians_cannot_charge(self):
        self.client.force_authenticate(Customer.objects.create(username='tech', is_staff=True, role='technician'))
        res = self.client.post(self.url('charge'), {'customer_id': self.customer.pk}, format='json')
        self.assertEqual(res.status_code, 403)


class ProfitExportTests(TestCase):
    """The P&L export lists each payment, other income and expense, not daily sums."""

    def test_export_is_itemized(self):
        from apps.accounting.models import OtherIncome
        client = APIClient()
        client.force_authenticate(Customer.objects.create(username='boss', is_staff=True, role='admin'))
        payer = Customer.objects.create(username='amina', service_type='hotspot')
        today = timezone.localdate()
        Transaction.objects.create(customer=payer, transaction_id='T1', mpesa_receipt_number='UL3RH4FK76',
                                   amount=Decimal('50'), payment_method='mpesa', status='completed')
        Transaction.objects.create(customer=payer, transaction_id='T2', amount=Decimal('30'),
                                   payment_method='balance', status='completed')
        OtherIncome.objects.create(category='other', description='Router sale', amount=Decimal('1500'), date=today)
        Expense.objects.create(category='equipment', description='Cable roll', amount=Decimal('4200'), date=today)
        res = client.get('/api/accounting/dashboard/', {'start_date': today.replace(day=1).isoformat(),
                                                        'end_date': today.isoformat(), 'export': 'csv'})
        body = res.content.decode()
        for expected in ('Customer payments', 'UL3RH4FK76', 'amina', 'Router sale', 'Cable roll', 'Expenses by category'):
            self.assertIn(expected, body)
        self.assertNotIn('T2', body)  # balance re-use isn't new money
        self.assertNotIn('By day', body)
