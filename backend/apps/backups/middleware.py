"""
Maintenance mode while a backup is being restored (apps.backups.restore).

pg_restore drops and recreates every table, so any request that reads or
writes meanwhile either fails half-way or writes into a table that's about
to be replaced. Every API call except the restore's own progress endpoint
gets a 503 until it finishes; the SPA itself (served by nginx) still loads
and shows the message.
"""
from django.http import JsonResponse

ALLOWED_PREFIX = '/api/backups/restore/'


class MaintenanceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if path.startswith('/api/') and not path.startswith(ALLOWED_PREFIX):
            from apps.backups.restore import restore_in_progress
            if restore_in_progress():
                return JsonResponse(
                    {'error': 'The system is being restored from a backup. Try again in a few minutes.',
                     'maintenance': True},
                    status=503, headers={'Retry-After': '60'},
                )
        return self.get_response(request)
