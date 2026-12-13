"""Runs a restore started from Settings -> Backups; see apps.backups.restore."""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Internal: run the background restore job started from the web page.'

    def add_arguments(self, parser):
        parser.add_argument('token')

    def handle(self, token, **opts):
        from apps.backups.restore import run_job
        run_job(token)
