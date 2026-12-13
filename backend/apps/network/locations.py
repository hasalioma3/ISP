"""
Hotspot locations: naming each spot (router + hotspot server) so usage and
sales can be reported per spot. The report itself is
apps.analytics.views.HotspotLocationReportView.
"""
from concurrent.futures import ThreadPoolExecutor

from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.customers.permissions import RoleAllowed
from apps.network.models import AccessPoint, ActiveSession, HotspotLocation, Router


class HotspotLocationSerializer(serializers.ModelSerializer):
    router_name = serializers.CharField(source='router.name', read_only=True)

    class Meta:
        model = HotspotLocation
        fields = ['id', 'router', 'router_name', 'hotspot_server', 'name', 'notes', 'access_point_count',
                  'created_at']
        read_only_fields = ['created_at']

    access_point_count = serializers.IntegerField(source='access_points.count', read_only=True)

    def validate(self, attrs):
        # A blank server is fine: a spot can be told apart by its access
        # points alone (several spots on one router port and server).
        attrs = super().validate(attrs)
        if 'hotspot_server' in attrs:
            attrs['hotspot_server'] = (attrs['hotspot_server'] or '').strip()
        server = attrs.get('hotspot_server', getattr(self.instance, 'hotspot_server', ''))
        router = attrs.get('router', getattr(self.instance, 'router', None))
        if server and router and HotspotLocation.objects.filter(router=router, hotspot_server=server).exclude(
                pk=getattr(self.instance, 'pk', None)).exists():
            raise serializers.ValidationError({'hotspot_server': 'Another spot already uses this hotspot server.'})
        return attrs


class HotspotLocationViewSet(viewsets.ModelViewSet):
    """
    Name hotspot spots. Everyone who can read the report (admin, sales,
    technician) can list them; naming/renaming is admin + technician, as
    it's describing the network.
    """
    queryset = HotspotLocation.objects.select_related('router')
    serializer_class = HotspotLocationSerializer
    pagination_class = None

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [RoleAllowed('admin', 'sales', 'technician')()]
        return [RoleAllowed('admin', 'technician')()]

    @action(detail=False, methods=['get'])
    def servers(self, request):
        """
        Every hotspot server there is to name, per active router: read live
        from the router (skipped for one already known to be offline -- a
        page must not wait on it) and merged with the servers recorded on
        usage, so a spot still shows when its router is down. Each says
        which location, if any, already names it.
        """
        from apps.billing.models import UsageRecord
        from apps.network.services import router_status
        from apps.network.services.mikrotik_service import MikroTikService

        routers = list(Router.objects.filter(is_active=True))
        named = {(l.router_id, l.hotspot_server): l for l in HotspotLocation.objects.all()}

        def live(router):
            if router_status.known_offline(router):
                return router, None
            res = MikroTikService(host=router.ip_address, username=router.username, password=router.password,
                                  port=router.port, use_ssl=router.use_ssl).get_hotspot_servers()
            return router, res.get('servers') if res.get('success') else None

        with ThreadPoolExecutor(max_workers=max(1, min(8, len(routers)))) as pool:
            results = list(pool.map(live, routers))

        seen = {}
        for row in UsageRecord.objects.exclude(hotspot_server='').values('nas_ip_address', 'hotspot_server').distinct():
            seen.setdefault(row['nas_ip_address'], set()).add(row['hotspot_server'])
        for row in ActiveSession.objects.exclude(hotspot_server='').values('router_id', 'hotspot_server').distinct():
            seen.setdefault(('id', row['router_id']), set()).add(row['hotspot_server'])

        out = []
        for router, servers in results:
            by_name = {s['name']: dict(s) for s in servers or [] if s['name']}
            for name in seen.get(router.ip_address, set()) | seen.get(('id', router.pk), set()):
                by_name.setdefault(name, {'name': name, 'interface': '', 'disabled': False})
            for name, s in sorted(by_name.items()):
                loc = named.get((router.pk, name))
                out.append({'router': router.pk, 'router_name': router.name, 'router_reachable': servers is not None,
                            'hotspot_server': name, 'interface': s['interface'], 'disabled': s['disabled'],
                            'location_id': loc.pk if loc else None, 'location_name': loc.name if loc else None,
                            'location_access_points': loc.access_points.count() if loc else 0})
        return Response(out)


class AccessPointSerializer(serializers.ModelSerializer):
    location_name = serializers.CharField(source='location.name', read_only=True)
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    # Write-only: never sent back out. Left out of an edit = unchanged.
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = AccessPoint
        fields = ['id', 'location', 'location_name', 'name', 'kind', 'kind_display', 'ip_address', 'use_https',
                  'username', 'password', 'is_active', 'last_polled_at', 'last_ok_at', 'last_error',
                  'client_count', 'created_at']
        read_only_fields = ['last_polled_at', 'last_ok_at', 'last_error', 'client_count', 'created_at']

    def update(self, instance, validated_data):
        if not validated_data.get('password'):
            validated_data.pop('password', None)
        return super().update(instance, validated_data)


class AccessPointViewSet(viewsets.ModelViewSet):
    """Access points broadcasting the hotspot (admin + technician)."""
    queryset = AccessPoint.objects.select_related('location')
    serializer_class = AccessPointSerializer
    pagination_class = None
    permission_classes = [RoleAllowed('admin', 'technician')]

    @action(detail=True, methods=['post'])
    def test(self, request, pk=None):
        """Poll this unit now: proves the address and login work."""
        from apps.network.services import access_points
        return Response(access_points.poll(self.get_object()))
