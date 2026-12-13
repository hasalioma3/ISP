from rest_framework import serializers

from .models import Expense, OtherIncome


class ExpenseSerializer(serializers.ModelSerializer):
    recorded_by_username = serializers.CharField(source='recorded_by.username', read_only=True, default=None)
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    charged_customer_username = serializers.CharField(source='charged_customer.username', read_only=True, default=None)
    charged_customer_name = serializers.SerializerMethodField()

    class Meta:
        model = Expense
        fields = '__all__'
        # The charge moves money in a customer's balance, so it only
        # changes through the charge/uncharge actions, never a plain edit.
        read_only_fields = ['recorded_by', 'created_at', 'updated_at',
                            'charged_customer', 'charged_amount', 'charge_transaction']

    def get_charged_customer_name(self, obj):
        c = obj.charged_customer
        return (c.get_full_name() or c.username) if c else None


class OtherIncomeSerializer(serializers.ModelSerializer):
    recorded_by_username = serializers.CharField(source='recorded_by.username', read_only=True, default=None)
    category_display = serializers.CharField(source='get_category_display', read_only=True)

    class Meta:
        model = OtherIncome
        fields = '__all__'
        read_only_fields = ['recorded_by', 'created_at', 'updated_at']
