"""
Restore a backup archive onto this server:

    docker compose stop celery_worker celery_beat        # nothing writing meanwhile
    docker compose cp isp-backup-....tar.gz.enc backend:/backups/
    docker compose exec backend python manage.py restore_backup /backups/isp-backup-....tar.gz.enc
    docker compose exec backend python manage.py migrate
    docker compose up -d

Restores the database (replacing what's there) and media files. Router
configs, the env file and the WhatsApp login are extracted next to the
archive for you to use by hand: they're applied to other machines (the
routers, the host's .env.prod, the whatsapp volume), not to this
database. The passphrase comes from --passphrase or BACKUP_PASSPHRASE.
"""
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

# Where the current database waits while a backup is restored (see _restore_db).
ASIDE = 'public_before_restore'


def _safe_extract(tar, dest):
    dest = Path(dest).resolve()
    for m in tar.getmembers():
        target = (dest / m.name).resolve()
        if not str(target).startswith(str(dest)) or m.issym() or m.islnk() or m.isdev():
            raise CommandError(f'Refusing unsafe path in archive: {m.name}')
    tar.extractall(dest)


class Command(BaseCommand):
    help = 'Restore the database and media from a backup archive (.tar.gz or .tar.gz.enc).'

    def add_arguments(self, parser):
        parser.add_argument('archive')
        parser.add_argument('--passphrase', default=os.environ.get('BACKUP_PASSPHRASE', ''))
        parser.add_argument('--skip-db', action='store_true')
        parser.add_argument('--skip-media', action='store_true')
        parser.add_argument('--yes', action='store_true', help="Don't ask before replacing the database")

    def handle(self, archive, passphrase, skip_db, skip_media, yes, **opts):
        from apps.backups.crypto import DecryptionError, decrypt_file, is_encrypted
        src = Path(archive)
        if not src.exists():
            raise CommandError(f'{src} not found')
        work = Path(tempfile.mkdtemp(prefix='restore-', dir=src.parent))
        try:
            plain = src
            if is_encrypted(src):
                if not passphrase:
                    raise CommandError('This backup is encrypted: pass --passphrase or set BACKUP_PASSPHRASE')
                plain = work / 'archive.tar.gz'
                self.stdout.write('Decrypting...')
                try:
                    decrypt_file(src, plain, passphrase)
                except DecryptionError as e:
                    raise CommandError(str(e))
            out = work / 'contents'
            out.mkdir()
            with tarfile.open(plain, 'r:gz') as tar:
                _safe_extract(tar, out)
            if plain != src:
                plain.unlink()
            manifest = json.loads((out / 'manifest.json').read_text())
            counts = manifest.get('contents', {}).get('counts', {})
            self.stdout.write(f"Backup from {manifest['created_at']} ({manifest.get('tenant')}): {counts}")

            if not skip_db:
                if not yes and input('Replace this server\'s database with the backup? [y/N] ').lower() != 'y':
                    raise CommandError('Cancelled')
                self._restore_db(out / 'database')
            if not skip_media and (out / 'media').is_dir():
                media = Path(settings.MEDIA_ROOT)
                media.mkdir(parents=True, exist_ok=True)
                shutil.copytree(out / 'media', media, dirs_exist_ok=True)
                self.stdout.write(self.style.SUCCESS(f'Media restored to {media}'))

            keep = src.parent / f'{src.name.split(".tar")[0]}-extracted'
            extras = [p for p in ('routers', 'secrets') if (out / p).exists()]
            if extras:
                shutil.rmtree(keep, ignore_errors=True)
                keep.mkdir()
                for p in extras:
                    shutil.move(str(out / p), str(keep / p))
                self.stdout.write(f'Router configs / secrets extracted to {keep} -- copy what you need, then '
                                  'DELETE that folder (it holds passwords).')
            self.stdout.write(self.style.SUCCESS('Done. Now run: python manage.py migrate'))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _restore_db(self, folder):
        db = settings.DATABASES['default']
        if (folder / 'database.dump').exists():
            if 'postgresql' not in db['ENGINE']:
                raise CommandError('The backup is a PostgreSQL dump but this server uses SQLite')
            # Restore into an EMPTY schema rather than `pg_restore --clean`.
            # --clean only drops the objects that are in the dump, so when
            # this server's database is newer than the backup (a migration
            # since then added e.g. Expense.charge_transaction -> transactions)
            # the newer foreign keys block dropping the old tables
            # ("cannot drop constraint transactions_pkey ... other objects
            # depend on it"), the old tables survive, and the backup's rows
            # get COPY'd on top of them -- duplicates, broken unique indexes.
            # So the current schema is renamed out of the way first and only
            # dropped once the restore has succeeded; on failure it is put
            # back, leaving the server exactly as it was before.
            self._set_aside_schema()
            try:
                self._pg_restore(db, folder / 'database.dump')
            except BaseException:
                self.stdout.write('Restore failed: putting the previous database back.')
                self._schema_sql(f'DROP SCHEMA IF EXISTS public CASCADE; ALTER SCHEMA {ASIDE} RENAME TO public;')
                raise
            self._schema_sql(f'DROP SCHEMA {ASIDE} CASCADE;')
            self.stdout.write(self.style.SUCCESS('Database restored'))
        elif (folder / 'database.sqlite3').exists():
            from django.db import connection
            connection.close()
            shutil.copy2(folder / 'database.sqlite3', db['NAME'])
            self.stdout.write(self.style.SUCCESS('Database restored'))
        else:
            raise CommandError('No database in this archive')

    def _schema_sql(self, sql):
        from django.db import connection
        with connection.cursor() as cur:
            cur.execute(sql)
        # Close so Django never reuses a session whose search_path/cached
        # plans point at the schema that was just renamed or dropped.
        connection.close()

    def _set_aside_schema(self):
        from django.db import connection
        with connection.cursor() as cur:
            cur.execute('SELECT 1 FROM pg_namespace WHERE nspname = %s', [ASIDE])
            leftover = cur.fetchone()
        if leftover:
            # Only a restore that was killed mid-way (power cut, container
            # stopped) leaves this behind -- and then it may hold the only
            # good copy of the data, so don't guess: tell the operator.
            raise CommandError(
                f'A schema named "{ASIDE}" already exists: an earlier restore was interrupted and it holds '
                'the database as it was before that restore. If the site works, drop it '
                f'(DROP SCHEMA {ASIDE} CASCADE;). If not, put it back '
                f'(DROP SCHEMA public CASCADE; ALTER SCHEMA {ASIDE} RENAME TO public;). Then restore again.')
        # CREATE SCHEMA as the app's DB user (who owns the database) gives it
        # the same rights the default public schema gives the database owner.
        self._schema_sql(f'ALTER SCHEMA public RENAME TO {ASIDE}; CREATE SCHEMA public;')

    def _pg_restore(self, db, dump):
        env = {**os.environ, 'PGPASSWORD': db.get('PASSWORD') or ''}
        cmd = ['pg_restore', '--no-owner', '--no-privileges', '--no-password',
               '-h', db.get('HOST') or 'localhost', '-p', str(db.get('PORT') or 5432), '-U', db.get('USER') or '',
               '-d', db['NAME'], str(dump)]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
        # pg_restore exits 1 for harmless warnings (e.g. extension comments); show them but only fail on errors.
        # Also harmless: a newer pg_dump (the image's Debian client is 17) writes
        # session settings an older server doesn't know -- `SET transaction_timeout`
        # against Postgres 15 -- which pg_restore reports as an error, then carries
        # on and restores everything. Its closing "errors ignored on restore: N"
        # summary line is noise once the real lines are filtered. 'schema "public"
        # already exists' covers dumps that create the public schema themselves.
        harmless = ('does not exist', 'unrecognized configuration parameter', 'errors ignored on restore',
                    'schema "public" already exists')
        lines = proc.stderr.splitlines()
        errors = [l for l in lines if 'error' in l.lower() and not any(h in l for h in harmless)]
        for l in lines:
            if l.strip():
                self.stdout.write(f'  {l}')
        if proc.returncode != 0 and errors:
            raise CommandError('pg_restore failed:\n' + '\n'.join(errors[:20]))
