"""
Load tests of a router (services/loadtest.py). Superadmin only: a test
creates customers and plans and puts real load on a router.
"""
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from apps.network.models import LoadTest, Router
from apps.network.services import loadtest


class IsSuperuser(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_superuser)


class LoadTestSerializer(serializers.ModelSerializer):
    class Meta:
        model = LoadTest
        fields = ['id', 'router', 'router_name', 'params', 'status', 'log', 'timeline', 'summary', 'error',
                  'created_at', 'started_at', 'finished_at']


class LoadTestListSerializer(serializers.ModelSerializer):
    class Meta:
        model = LoadTest
        fields = ['id', 'router', 'router_name', 'params', 'status', 'summary', 'error', 'created_at',
                  'started_at', 'finished_at']


def _expire_abandoned():
    """A test whose worker died (restart, crash) would block every new one
    forever: one still "active" well past its own length is marked failed.
    Its accounts are left for "Clean up test accounts"."""
    from datetime import timedelta
    from django.utils import timezone
    for test in LoadTest.objects.filter(status__in=LoadTest.ACTIVE):
        began = test.started_at or test.created_at
        if timezone.now() - began > timedelta(minutes=test.params.get('minutes', 60) + 45):
            test.status = 'failed'
            test.error = (test.error or '') + ' Abandoned: its worker stopped reporting.'
            test.finished_at = timezone.now()
            test.save(update_fields=['status', 'error', 'finished_at'])


class LoadTestViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = LoadTest.objects.all()
    permission_classes = [IsSuperuser]
    pagination_class = None

    def get_serializer_class(self):
        return LoadTestListSerializer if self.action == 'list' else LoadTestSerializer

    def get_queryset(self):
        return super().get_queryset()[:30] if self.action == 'list' else super().get_queryset()

    def create(self, request):
        from apps.network.tasks import run_load_test
        router = Router.objects.filter(pk=request.data.get('router'), is_active=True).first()
        if router is None:
            return Response({'error': 'Pick an active router.'}, status=status.HTTP_400_BAD_REQUEST)
        _expire_abandoned()
        if LoadTest.objects.filter(status__in=LoadTest.ACTIVE).exists():
            return Response({'error': 'A load test is already running.'}, status=status.HTTP_409_CONFLICT)
        params, error = loadtest.clean_params(request.data)
        if error:
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)
        test = LoadTest.objects.create(router=router, router_name=router.name, params=params,
                                       created_by=request.user)
        run_load_test.delay(test.pk)
        return Response(LoadTestSerializer(test).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def stop(self, request, pk=None):
        updated = LoadTest.objects.filter(pk=pk, status__in=('queued', 'preparing', 'running')).update(
            status='stopping')
        if not updated:
            return Response({'error': 'That test is not running.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'status': 'stopping'})

    @action(detail=False, methods=['get'])
    def agent(self, request):
        return Response(loadtest.agent_health())

    @action(detail=False, methods=['get', 'put'], url_path='agent-settings')
    def agent_settings(self, request):
        """The agent's address and token. The token is write-only: a blank
        one on save keeps the stored token."""
        from urllib.parse import urlparse
        from apps.network.models import LoadTestAgentSettings
        row = LoadTestAgentSettings.load()
        if request.method == 'PUT':
            url = (request.data.get('url') or '').strip().rstrip('/')
            parsed = urlparse(url)
            if url and (parsed.scheme not in ('http', 'https') or not parsed.netloc):
                return Response({'error': 'Enter the address like http://192.168.56.50:8765'},
                                status=status.HTTP_400_BAD_REQUEST)
            row.url = url
            if request.data.get('token'):
                row.token = request.data['token'].strip()
            row.save()
        url, token = loadtest.agent_config()
        return Response({'url': row.url, 'token_set': bool(row.token),
                         'from_environment': not row.url and bool(url)})

    @action(detail=False, methods=['post'])
    def cleanup(self, request):
        """Remove every load-test account and plan (e.g. after a crash).
        Refused while a test runs."""
        _expire_abandoned()
        if LoadTest.objects.filter(status__in=LoadTest.ACTIVE).exists():
            return Response({'error': 'A load test is running; stop it first.'}, status=status.HTTP_409_CONFLICT)
        messages = []
        loadtest.cleanup(step=messages.append)
        return Response({'success': messages})
