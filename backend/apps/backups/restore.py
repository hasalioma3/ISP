"""
Restoring a backup from the web page, and the restore guide.

The guide (restore_guide) goes into every archive as RESTORE.md, is kept
next to the archives as HOW-TO-RESTORE.md, and can be downloaded from
Settings -> Backups. It's written for whoever has to bring the system back,
possibly on an empty machine, so it carries this server's own details
(where the copies are, whether a passphrase is needed).

A restore from the page (start_restore) runs as a separate process,
`manage.py restore_job <token>`, not inside the web request (it takes
minutes, and pg_restore replaces the very tables the request would be
using) and not on Celery (the workers are paused for it). Its progress
lives in files under BACKUP_DIR/restore/<token>/ rather than in the
database, because the database is what's being replaced: the page polls
it with the unguessable token, which also keeps working after the restore
has swapped the staff accounts underneath the browser's login.

While it runs:
  - a flag file puts the API in maintenance mode (MaintenanceMiddleware),
    so nothing writes into tables mid-restore;
  - the Celery workers stop taking tasks (cancel_consumer), so usage
    polling, reminders and FUP don't either; they resume afterwards;
  - the restore itself is the restore_backup command (the same one used
    from the shell), followed by migrate, so an archive made by an older
    version of the app ends up on this version's schema.
"""
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger('backups')

# A restore that hasn't finished in this long is treated as dead (the
# container restarted mid-run): the API comes out of maintenance mode.
STALE_AFTER = 3 * 3600
QUEUE = 'celery'


# ------------------------------------------------------------------ the guide

def restore_guide(cfg=None, manifest=None):
    """Markdown guide for restoring a backup of THIS system."""
    from apps.backups.models import BackupSettings
    from apps.backups.nas import is_configured
    cfg = cfg or BackupSettings.load()
    encrypted = bool(cfg.encryption_passphrase)
    where = ['- On the server itself, in the `isp_backup_volume` Docker volume (`/backups` inside the containers).']
    if cfg.gdrive_refresh_token:
        where.append(f'- Google Drive, folder **{cfg.gdrive_folder_name or "ISP Billing backups"}**.')
    if is_configured(cfg):
        nas = cfg.nas_quickconnect_id and f'QuickConnect ID **{cfg.nas_quickconnect_id}**' or f'**{cfg.nas_url}**'
        where.append(f'- Synology NAS ({nas}), folder **{cfg.nas_folder}** (download it in File Station).')
    this = ''
    if manifest:
        counts = manifest.get('contents', {}).get('counts', {})
        this = (f"\n## This backup\n\n- Made: {manifest.get('created_at')}\n- Company: {manifest.get('tenant')}\n"
                + ''.join(f'- {k.replace("_", " ").title()}: {v}\n' for k, v in counts.items()))
    passphrase = (
        "**These backups are encrypted** (`.tar.gz.enc`). You need the backup passphrase set in Settings → Backups → "
        "Encryption. Without it the file cannot be opened by anyone, including us. Keep it in a password manager, "
        "not only on this server."
        if encrypted else
        "These backups are **not encrypted** (`.tar.gz`), so no passphrase is needed. They also leave out the "
        "server's secret keys and the WhatsApp login. After restoring you will need the original `.env.prod` "
        "(see step 5), or SMS/email/router passwords stored in the app will read as blank."
    )
    return f"""# How to restore the ISP billing system from a backup

Generated {timezone.localtime():%d %b %Y %H:%M} by {settings_site_name()}.
{this}
## What a backup contains

- `database/`: every customer, plan, payment, voucher, router, setting and log.
- `media/`: uploaded logos, receipts and attachments.
- `routers/<name>/`: each MikroTik's configuration (`.rsc` export, binary `.backup`, settings).
- `secrets/env`: the server's keys (encrypted backups only): `SECRET_KEY`, `NOTIFICATIONS_ENCRYPTION_KEY`, M-Pesa keys.
- `secrets/whatsapp/`: the WhatsApp login (encrypted backups only).
- `manifest.json`: when it was made and what's inside.

{passphrase}

## Where the backups are

{chr(10).join(where)}

Take the newest file whose status was OK (or "partial", which means it's complete except for a router that
couldn't be reached).

## Restoring from the web page (recommended)

1. **Get a server running.** On the same server, skip to step 2. On a new machine (Raspberry Pi 5 or any Linux
   box with Docker), set `PI_HOST` at the top of `deploy_fresh.sh` to the new machine's IP and run it from
   the project folder on the Mac:

       ./deploy_fresh.sh

   When it asks, create an admin user. This account is only used to get in. The restore replaces it with
   your real staff accounts.
2. Open `https://<server-ip>` in a browser, sign in as that admin, and go to **Settings → Backups**.
3. Under **Restore from a backup**, click **Upload a backup file** and choose the `.tar.gz.enc` / `.tar.gz` file.
   Enter the passphrase (leave it blank on the same server: the saved one is used). Type `RESTORE` to confirm.
4. Wait. The page shows each step: upload, decrypt, database, files, update. While it runs the system is in
   maintenance mode, so the customer portal and payments pause for a few minutes. When it says **Restore
   complete**, sign in again with your usual staff account from the backup.
5. **Only on a new machine, or when the keys changed:** put the original keys back. The restore saves them in
   a folder on the server (the page shows its exact name). From the project folder on the server:

       docker compose cp backend:/backups/restore/<id>/<name>-extracted/secrets/env ./env.from-backup

   Copy `SECRET_KEY`, `NOTIFICATIONS_ENCRYPTION_KEY`, the `MPESA_*` values and `MPESA_C2B_SECRET` from
   `env.from-backup` into `.env.prod`, then:

       docker compose up -d
       rm env.from-backup

   Then delete the extracted folder: it holds passwords. The page has a button for it.
6. **WhatsApp:** to keep the same linked WhatsApp number without scanning again, copy
   `secrets/whatsapp/` from the same folder into the `isp_whatsapp_session` volume, then
   `docker compose restart whatsapp_service`. Or just re-link the phone in Settings → Notifications.
7. **If the server's address or domain changed:** point your domain / port-forward at it, update the hotspot
   login page and walled garden on the routers (Network → Sync Hotspot Login Page), and re-register the M-Pesa
   URLs:

       docker compose exec backend python manage.py register_c2b_urls

8. **Routers** keep their own configuration and normally need nothing. Only if a router itself was replaced
   or reset: open Winbox → Files, upload its `.backup` from `routers/<name>/` and use *Restore*, or paste
   the `.rsc` export into a terminal.

## Restoring from the command line (no browser, or a very large file)

From the project folder on the server:

    docker compose stop celery_worker celery_beat
    docker compose cp isp-backup-XXXX.tar.gz.enc backend:/backups/
    docker compose exec backend python manage.py restore_backup /backups/isp-backup-XXXX.tar.gz.enc --passphrase '...'
    docker compose exec backend python manage.py migrate
    docker compose up -d

Then do steps 5 to 8 above. Here the extracted folder is next to the archive, in `/backups/`.

## If something goes wrong

- **"Wrong passphrase, or the file is damaged":** check the passphrase, and that the file finished downloading
  (compare its size with the backup list).
- **Upload fails or stops:** use the command line method above. It has no size limit.
- **Restore failed half-way:** nothing is lost: the backup file is unchanged. Fix the cause shown on the page
  and run the restore again. Each run replaces the database completely.
- **Payments, SMS or router actions fail after a restore on a new machine:** the keys from step 5 are missing.
"""


def settings_site_name():
    try:
        from apps.sitesettings.models import SiteSettings
        return SiteSettings.load().company_name or 'the ISP billing system'
    except Exception:
        return 'the ISP billing system'


def write_guide_file():
    """HOW-TO-RESTORE.md next to the archives, refreshed every backup."""
    from apps.backups.runner import backup_dir
    try:
        (backup_dir() / 'HOW-TO-RESTORE.md').write_text(restore_guide())
    except Exception:
        logger.exception('Could not write HOW-TO-RESTORE.md')


# --------------------------------------------------------- maintenance flag

def _flag():
    return Path(settings.BACKUP_DIR) / '.restore-in-progress'


def restore_in_progress():
    """The running restore's token, or None. Cheap: one stat per API request."""
    flag = _flag()
    try:
        st = flag.stat()
    except OSError:
        return None
    if time.time() - st.st_mtime > STALE_AFTER:
        return None
    try:
        return flag.read_text().strip() or None
    except OSError:
        return None


# ------------------------------------------------------------------- jobs

def jobs_dir():
    path = Path(settings.BACKUP_DIR) / 'restore'
    path.mkdir(parents=True, exist_ok=True)
    return path


def job_dir(token):
    if not token or not all(c.isalnum() or c in '-_' for c in token):
        return None
    path = jobs_dir() / token
    return path if path.is_dir() else None


def _write_status(folder, **fields):
    path = folder / 'status.json'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    data.update(fields, updated_at=timezone.now().isoformat())
    tmp = folder / 'status.json.tmp'
    tmp.write_text(json.dumps(data, default=str))
    tmp.replace(path)
    return data


def read_status(token):
    folder = job_dir(token)
    if not folder:
        return None
    try:
        data = json.loads((folder / 'status.json').read_text())
    except (OSError, ValueError):
        return None
    try:
        log = (folder / 'log.txt').read_text()[-6000:]
    except OSError:
        log = ''
    if data.get('state') == 'running' and restore_in_progress() != token:
        # The process died without writing its end state (container restart).
        data.update(state='failed', error='The restore stopped unexpectedly (the server restarted). Run it again.')
    return {**data, 'log': log}


def new_job():
    token = secrets.token_urlsafe(24)
    folder = jobs_dir() / token
    folder.mkdir()
    return token, folder


def start_restore(source, token, folder, passphrase='', user=None, delete_source=False):
    """
    Launch the restore of the archive at `source` in the background.
    Returns an error string if another restore is already running.
    """
    if restore_in_progress():
        return 'A restore is already running.'
    if not passphrase:
        from apps.backups.models import BackupSettings
        passphrase = BackupSettings.load().encryption_passphrase or ''
    _write_status(folder, state='running', step='Starting', source=str(source), filename=Path(source).name,
                  delete_source=delete_source, started_at=timezone.now().isoformat(),
                  started_by=getattr(user, 'username', '') or '')
    _flag().write_text(token)
    env = {**os.environ, 'BACKUP_PASSPHRASE': passphrase}
    log = open(folder / 'log.txt', 'ab')
    try:
        subprocess.Popen(
            [sys.executable, 'manage.py', 'restore_job', token],
            cwd=str(settings.BASE_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
    except Exception as e:
        _flag().unlink(missing_ok=True)
        _write_status(folder, state='failed', error=f'Could not start the restore: {e}')
        return str(e)
    finally:
        log.close()
    return None


def _pause_workers():
    try:
        from isp_billing.celery import app
        app.control.cancel_consumer(QUEUE, reply=True, timeout=3)
        return True
    except Exception as e:
        logger.warning('Could not pause the Celery workers: %s', e)
        return False


def _resume_workers():
    try:
        from isp_billing.celery import app
        app.control.add_consumer(QUEUE, reply=True, timeout=3)
    except Exception as e:
        logger.warning('Could not resume the Celery workers: %s', e)


def _drop_other_connections():
    """
    End every other session on this database, so pg_restore's DROP TABLEs
    don't wait forever on a lock held by a worker or a beat scheduler that
    was mid-query. They reconnect by themselves afterwards.
    """
    from django.db import connection
    if connection.vendor != 'postgresql':
        return
    with connection.cursor() as cur:
        cur.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity '
                    'WHERE datname = current_database() AND pid <> pg_backend_pid()')
    connection.close()


class _Log:
    """File-like for call_command(stdout=...) that also notes the current step."""

    def __init__(self, folder):
        self.folder = folder
        self.f = open(folder / 'log.txt', 'a', buffering=1)

    def write(self, text):
        self.f.write(text)

    def flush(self):
        self.f.flush()

    def step(self, name):
        self.f.write(f'\n== {name}\n')
        _write_status(self.folder, step=name)


def run_job(token):
    """The body of `manage.py restore_job` (runs in its own process)."""
    from django.core.management import call_command
    from django.db import connection

    folder = job_dir(token)
    if not folder:
        raise SystemExit(f'No restore job {token}')
    status = json.loads((folder / 'status.json').read_text())
    source = Path(status['source'])
    log = _Log(folder)
    paused = False
    try:
        log.step('Pausing background workers')
        paused = _pause_workers()
        if not paused:
            log.write('Workers could not be paused (not running?); continuing.\n')
        log.step('Disconnecting other database sessions')
        _drop_other_connections()
        log.step('Decrypting and restoring the database and files')
        call_command('restore_backup', str(source), passphrase=os.environ.get('BACKUP_PASSPHRASE', ''),
                     yes=True, stdout=log, stderr=log)
        connection.close()
        log.step('Updating the database to this version')
        call_command('migrate', interactive=False, stdout=log, stderr=log)
        extracted = source.parent / f'{source.name.split(".tar")[0]}-extracted'
        if status.get('delete_source'):
            source.unlink(missing_ok=True)
        _write_status(folder, state='done', step='Restore complete', finished_at=timezone.now().isoformat(),
                      extracted=str(extracted) if extracted.exists() else '')
    except BaseException as e:
        msg = str(e) or e.__class__.__name__
        log.write(f'\nFAILED: {msg}\n')
        _write_status(folder, state='failed', error=msg[:2000], finished_at=timezone.now().isoformat())
        if not isinstance(e, Exception):
            raise
    finally:
        if paused:
            _resume_workers()
        _flag().unlink(missing_ok=True)
        log.f.close()


def remove_extracted(token):
    """Delete the extracted router configs/secrets of a finished restore."""
    data = read_status(token)
    if not data or data.get('state') == 'running':
        return False
    path = data.get('extracted')
    if path and Path(path).is_dir() and Path(settings.BACKUP_DIR).resolve() in Path(path).resolve().parents:
        shutil.rmtree(path, ignore_errors=True)
    _write_status(job_dir(token), extracted='')
    return True
