from rest_framework import serializers

from .models import CPEDevice


class CPEDeviceSerializer(serializers.ModelSerializer):
    customer_username = serializers.CharField(source='customer.username', read_only=True, default=None)
    customer_full_name = serializers.CharField(source='customer.full_name', read_only=True, default=None)
    brand_display = serializers.CharField(source='get_brand_display', read_only=True)
    # The login a push would give the device (never the password). None
    # when the customer has no PPPoE account on a router, so the page can
    # say so instead of offering a push that would be refused.
    customer_pppoe_login = serializers.SerializerMethodField()

    class Meta:
        model = CPEDevice
        fields = [
            'id', 'customer', 'customer_username', 'customer_full_name',
            'genieacs_device_id', 'serial_number', 'brand', 'brand_display',
            'manufacturer', 'model_name', 'software_version', 'mac_address',
            'wifi_ssid', 'pppoe_username', 'customer_pppoe_login', 'pppoe_pushed_at', 'pppoe_push_error',
            'last_inform', 'is_online', 'notes',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'genieacs_device_id', 'manufacturer', 'model_name', 'software_version',
            'mac_address', 'wifi_ssid', 'pppoe_username', 'pppoe_pushed_at', 'pppoe_push_error',
            'last_inform', 'is_online',
            'created_at', 'updated_at',
        ]

    def get_customer_pppoe_login(self, obj):
        if not obj.customer_id:
            return None
        from apps.network.models import PPPoESecret
        return (PPPoESecret.objects.filter(customer_id=obj.customer_id)
                .values_list('username', flat=True).first())
