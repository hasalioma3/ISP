from rest_framework import serializers
from apps.network.models import Router
from apps.network.services.network_automation import validate_portal_url

class RouterSerializer(serializers.ModelSerializer):
    class Meta:
        model = Router
        fields = '__all__'
        read_only_fields = [
            'id', 'created_at', 'updated_at', 'last_sync', 'provisioned', 'provisioned_at',
            'pre_provision_snapshot', 'pre_provision_snapshot_at', 'last_user_sync',
            'is_online', 'status_checked_at', 'last_seen_at', 'last_error', 'last_health',
            # Changed only through enable/disable_renewal_portal, which set the router up to match.
            'expired_portal_enabled',
            # Set by enable/disable_management_vlan from what was applied.
            'mgmt_vlan_subnet',
        ]
        extra_kwargs = {
            'password': {'write_only': True}
        }

    def _network(self, value, label):
        import ipaddress
        try:
            net = ipaddress.ip_network(value, strict=True)
        except ValueError:
            try:
                start = ipaddress.ip_network(value, strict=False)
            except ValueError:
                raise serializers.ValidationError(f'Enter the {label} network like 10.5.48.0/22.')
            # A /22 starts on a multiple of 4 (10.5.48.0, .52.0...); quietly
            # rounding 10.5.50.0/22 down would move the gateway unnoticed.
            raise serializers.ValidationError(
                f"{value} isn't where a /{start.prefixlen} network starts. Did you mean {start}? "
                f"(Its gateway is then {start[1]}.)")
        if net.version != 4 or not net.is_private:
            raise serializers.ValidationError(f'The {label} network must be private IPv4 (e.g. 10.x.x.x).')
        if not 16 <= net.prefixlen <= 29:
            raise serializers.ValidationError(f'Use a {label} network between /16 and /29.')
        return net

    def validate_hotspot_subnet(self, value):
        self._network(value, 'hotspot')
        return value

    def validate_pppoe_subnet(self, value):
        self._network(value, 'PPPoE')
        return value

    def validate(self, attrs):
        import ipaddress
        from django.conf import settings
        attrs = super().validate(attrs)
        hotspot = attrs.get('hotspot_subnet', getattr(self.instance, 'hotspot_subnet', None))
        pppoe = attrs.get('pppoe_subnet', getattr(self.instance, 'pppoe_subnet', None))
        try:
            nets = {'hotspot': ipaddress.ip_network(hotspot, strict=False) if hotspot else None,
                    'PPPoE': ipaddress.ip_network(pppoe, strict=False) if pppoe else None}
            expired = ipaddress.ip_network(settings.MIKROTIK_EXPIRED_SUBNET, strict=False)
        except ValueError:
            return attrs
        if nets['hotspot'] and nets['PPPoE'] and nets['hotspot'].overlaps(nets['PPPoE']):
            raise serializers.ValidationError({'hotspot_subnet': f"{hotspot} overlaps the PPPoE network {pppoe}."})
        for label, net in nets.items():
            if net and net.overlaps(expired):
                raise serializers.ValidationError({f"{'hotspot' if label == 'hotspot' else 'pppoe'}_subnet":
                                                   f'{net} overlaps the renewal-portal network {expired}.'})
        return attrs

    def validate_portal_url(self, value):
        if value:
            error = validate_portal_url(value)
            if error:
                raise serializers.ValidationError(error)
        return value
