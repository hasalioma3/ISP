"""
Charging an expense to a customer's account.

A customer often pays for equipment and service in one go -- KES 5,000 via
M-Pesa for a router (3,000) plus a month of internet (2,000). That payment
matches no plan's price, so it lands in their account_balance (wallet
model, see apps.billing.services). The plan is then bought from balance,
and the router is settled by charging its Expense to the customer: the
charge is taken out of the same balance.

The charge is recorded as a completed Transaction with payment_method
'balance' -- the profit dashboard already excludes those (the KES 5,000 was
counted as revenue when it arrived), and loyalty/auto-invoicing ignore
them, so nothing is counted twice. It also puts "Router charged to
account" in the customer's own payment history next to the payment it
used up.
"""
import random
import string
from decimal import Decimal

from django.db import transaction as db_transaction

from apps.billing.models import Transaction
from apps.customers.models import Customer


class ChargeError(Exception):
    pass


def _ref():
    return 'CHG-' + ''.join(random.choices(string.ascii_uppercase + string.digits, k=10))


def charge_expense_to_customer(expense, customer, amount=None, by=None):
    """
    Take `amount` (default: the expense's own amount) out of `customer`'s
    balance and link the expense to them. The balance must cover it: a
    negative balance would quietly swallow their next payment (purchase_plan
    only applies a plan once balance covers its price), so record the
    payment first. Returns the Transaction.
    """
    amount = Decimal(str(amount if amount not in (None, '') else expense.amount))
    if amount <= 0:
        raise ChargeError('The amount to charge must be more than zero.')
    with db_transaction.atomic():
        expense = type(expense).objects.select_for_update().get(pk=expense.pk)
        if expense.charge_transaction_id:
            raise ChargeError(f'This expense is already charged to {expense.charged_customer}. Remove that charge first.')
        customer = Customer.objects.select_for_update().get(pk=customer.pk)
        if customer.account_balance < amount:
            raise ChargeError(
                f"{customer.get_full_name() or customer.username} has KES {customer.account_balance} in their balance, "
                f"KES {amount} needed. Record their payment first, then charge the expense."
            )
        customer.account_balance -= amount
        customer.save(update_fields=['account_balance'])
        txn = Transaction.objects.create(
            customer=customer,
            transaction_id=_ref(),
            amount=amount,
            payment_method='balance',
            status='completed',
            notes=(f"{expense.get_category_display()}: {expense.description} -- charged to account"
                   + (f" by {by.username}" if by else '')),
        )
        expense.charged_customer = customer
        expense.charged_amount = amount
        expense.charge_transaction = txn
        expense.save(update_fields=['charged_customer', 'charged_amount', 'charge_transaction', 'updated_at'])
    return txn


def remove_expense_charge(expense, by=None):
    """
    Undo a charge: the amount goes back into the customer's balance and the
    charge Transaction is marked cancelled (kept, so the history shows both).
    """
    with db_transaction.atomic():
        expense = type(expense).objects.select_for_update().get(pk=expense.pk)
        txn = expense.charge_transaction
        if not txn:
            raise ChargeError('This expense is not charged to anyone.')
        customer = Customer.objects.select_for_update().get(pk=txn.customer_id)
        customer.account_balance += txn.amount
        customer.save(update_fields=['account_balance'])
        txn.status = 'cancelled'
        txn.notes = (txn.notes + f"\nCharge removed{' by ' + by.username if by else ''}; KES {txn.amount} returned to balance.").strip()
        txn.save(update_fields=['status', 'notes', 'updated_at'])
        expense.charged_customer = None
        expense.charged_amount = None
        expense.charge_transaction = None
        expense.save(update_fields=['charged_customer', 'charged_amount', 'charge_transaction', 'updated_at'])
    return customer
