# CLAUDE.md

ISP billing and network-automation system for a Kenyan ISP. Customers pay through M-Pesa (STK Push or C2B paybill/till), and the system turns their service on or off on MikroTik routers (PPPoE, Hotspot, Static IP). It also handles vouchers, FUP and data caps, and SMS/WhatsApp/Telegram notifications. Customer routers are managed over TR-069 through GenieACS (see `tr069` below).

## Layout

- `backend/` is the Django 4.2 + DRF project. The settings package is `isp_billing/` (settings, `celery.py`, urls). Apps live in `apps/`.
- `frontend/` is React 18 + Vite + TypeScript + Tailwind, with Radix UI, TanStack Query, Zustand and axios. The `@` alias points to `src/`. The UI follows the "Savanna" design in `design/HANDOFF.md` (renders in `design/renders/`): tokens live in `src/index.css` (shadcn HSL vars plus `--sv-*`) and `tailwind.config.js` (`sunset`, `ok`/`warn`/`bad`, `chip`, `mpesa`, `band`, ...); reusable pieces are in `src/components/savanna/` (Recharts wrappers in `savanna/charts.tsx`, kept out of the barrel so the captive portal never imports them). Pages put their title in the green header band with `<ShellHeader>`. Fonts are self-hosted via `@fontsource`; never load fonts, CSS or scripts from a CDN. Every page except `/portal` is lazy-loaded in `App.tsx`.
- `nginx/default.conf` is baked into the frontend image. It serves the SPA and proxies `/api/`, `/django-admin/`, `/static/` and `/media/` to the backend.
- `whatsapp-service/` is a Node Baileys sidecar. It is internal only and reached at `http://whatsapp_service:3000`. It is send-only (history sync, presence and link previews are off) and reconnects with exponential backoff; it's built with `npm ci`, so change Baileys by updating `package-lock.json`.
- `loadtest-agent/` is the load-test agent (stdlib Python, runs as root on a separate Linux machine cabled to a router's hotspot port). It plays N PPPoE/hotspot customers in network namespaces for the superadmin **Load Test** page (`network/services/loadtest.py`, `LoadTest` model, `run_load_test` task). Test plans/customers are named `loadtest-` (`LOADTEST_PREFIX`), are activated only on the router under test (`is_load_test_customer`), and are removed after every test.
- Root shell scripts handle deploy and tenant provisioning (see below). `debug_mt.py`, `teststk2.py`, `add_walled_garden.py`, `backend/test_mk.py` and `backend/test_mpesa.py` are ad-hoc scripts, not a test suite.

## Backend apps (`backend/apps/`)

| App | Mounted at | Purpose |
|---|---|---|
| `customers` | `/api/customers/` | `Customer` is the custom `AUTH_USER_MODEL` (subscribers and staff in one table). Staff `role` is admin, technician or sales; gate endpoints with `RoleAllowed(...)` from `customers/permissions.py`, and remember superusers always pass. |
| `billing` | `/api/billing/` | `BillingPlan` (service_type `pppoe`/`hotspot`/`static`), `Subscription`, `Transaction`, `UsageRecord`, `VoucherBatch`/`Voucher`. Purchase and switch logic is in `billing/services.py` (`purchase_plan`, `apply_subscription`, `purchase_plan_from_balance`). |
| `payments` | `/api/payments/` | `PaymentRequest` (STK), `PaymentCallback`, `C2BPayment`. The code is in `services/mpesa_service.py` (Daraja API) and `services/payment_processor.py` (callback to credit to activate). C2B URLs carry `MPESA_C2B_SECRET` in the path (`_check_c2b_token`). Management command: `register_c2b_urls`. |
| `network` | `/api/network/` | `Router`, `PPPoESecret`, `HotspotUser`, `ActiveSession`. `services/mikrotik_service.py` is the low-level RouterOS API wrapper (`routeros-api`). `services/network_automation.py` holds the `network_automation` singleton, which covers activate/suspend, FUP, profile/user sync, router provisioning, the hotspot login page, WAN management access and the radio management VLAN (`plan_management_vlan` picks VLAN ID/subnet from the router's live layout). Router changes are tagged with a comment prefix (`WAN_MGMT_COMMENT_PREFIX`, `MGMT_VLAN_COMMENT_PREFIX`) so re-runs update in place and "disable" removes only what the app added. Static-IP usage is read from each customer's simple-queue counters, with the baseline kept in `StaticQueueCounter` (not `ActiveSession`). Router reachability (`Router.is_online`/`last_seen_at`/`last_health`) is written by the usage poll and live health reads (`services/router_status.py`); page requests must not contact a router that `known_offline()` reports, and connects use the short `MIKROTIK_CONNECT_TIMEOUT`. |
| `notifications` | `/api/notifications/` | SMS (Africa's Talking), WhatsApp (sidecar or AT), Telegram. Credentials are stored **encrypted in the DB** (`NotificationSettings`, using `NOTIFICATIONS_ENCRYPTION_KEY`), not in env. |
| `audit` | `/api/audit/` | Append-only `AuditLog` of every model create/update/delete (old/new values, secrets masked), sign-ins and staff requests, written by signals plus `AuditMiddleware`; superadmins only. High-volume telemetry models are excluded (`EXCLUDED_MODELS` in `audit/signals.py`); `QuerySet.update()`/`bulk_create()` aren't captured. Purged after `AUDIT_RETENTION_DAYS` (365). |
| `backups` | `/api/backups/` | Scheduled/manual backups (DB, router `.rsc`/`.backup` via API+FTP, media, and env + WhatsApp login only when encrypted) to the `isp_backup_volume`, Google Drive (device-flow OAuth, `drive.file` scope, resumable upload) and/or a Synology NAS (`backups/nas.py`: by QuickConnect ID via File Station API with direct-then-relay resolution, or direct WebDAV). `restore_backup`, `backup_now`, `migration_check` commands; `./migrate_host.sh` moves hosts (see DEPLOY.md). Superadmins only. |
| `tr069` | `/api/tr069/` | Customer routers (CPEs) over TR-069 via the GenieACS services in `docker-compose.yml` (`genieacs_mongo`, `genieacs_cwmp` on published port 7547, `genieacs_nbi` internal only at `ACS_NBI_URL` with no auth, `genieacs_fs` on 7567). `sync_cpe_devices` (every 5 min) mirrors devices into `CPEDevice` and links an unlinked device to the customer whose PPPoE login it dials with. `services/pppoe.py` `push_pppoe` writes the customer's PPPoE login to the device's internet WAN (TR-098 or TR-181). It runs on linking, from the CPE page, and is queued when `update_pppoe_credentials` changes a login. |
| `analytics`, `accounting`, `inventory`, `sitesettings` | `/api/<name>/` (sitesettings is at `/api/settings/`) | Dashboards/reports, expenses, stock, and branding/site config. |

### How the pieces connect

- **Signals do the network work.** Saving a `Subscription` (`customers/signals.py`) calls `network_automation.activate_customer` or suspends the customer, and keeps `Customer.status` in sync. Saving a `BillingPlan` or changing its routers (`billing/signals.py`) queues `sync_plan_to_routers` on commit. Tests must patch these (for example `apps.billing.signals.sync_plan_to_routers.delay` and `...network_automation.activate_customer`) or they will try to reach a router.
- **The payment flow:** STK Push creates a `PaymentRequest`. The M-Pesa callback goes to `PaymentProcessor.process_callback`, which creates a `Transaction` and calls `purchase_plan`. That creates the `Subscription`, whose signal activates the customer on MikroTik, and then a confirmation SMS is sent.
- **Celery beat** (`isp_billing/celery.py`, using `DatabaseScheduler`) runs these tasks:
  - expiry checks, every minute
  - data-limit and FUP enforcement, every minute
  - usage polling, every `USAGE_POLL_SECONDS` (default 15s)
  - pending-payment cleanup, every 30 minutes
  - expiry reminders, daily at 08:00

  A `beat_init` hook forces the usage-poll interval into the DB row.
- **MikroTik provisioning conventions** are set in `settings.py`:
  - ether1 is the WAN.
  - ether2 is the management port and is never touched (`MIKROTIK_MANAGEMENT_PORTS`).
  - Every other physical port the router has (ether3 and up, SFP, Wi-Fi) is bridged into `hotspot_bridge`, read from the router at provision time (`provision_bridge_ports`).
  - The "default" profiles are throttled to `1M/1M`.
- REST defaults: JWT auth (SimpleJWT, Bearer), `IsAuthenticated` unless the view overrides it, `PageNumberPagination` with 20 per page. `TIME_ZONE` is `Africa/Nairobi`.

## Commands

The main way to run the app locally is Docker, served at `https://192.168.88.254`:
```bash
docker compose up -d --build
docker compose exec backend python manage.py migrate
docker compose exec backend python manage.py test                 # all tests
docker compose exec backend python manage.py test apps.network.tests.FupEnforcementTests
```
- `./deploy_local.sh [--with-workers]` starts a sandbox stack from `.env.local`. It refuses to run unless `MPESA_ENVIRONMENT=sandbox`. Workers are opt-in because their tasks contact real routers.
- To work without Docker: `cd backend && venv/bin/python manage.py runserver` (and `... test`). Without `DATABASE_URL` the DB falls back to SQLite.
- Frontend: `cd frontend && npm run dev` (port 80; proxies `/api` to `127.0.0.1:8000`), `npm run build` (`tsc && vite build`), `npm run lint`. **The root `tsconfig.json` has no files, so plain `tsc` checks nothing**; typecheck with `npx tsc -p tsconfig.app.json --noEmit` (about 8 older Recharts formatter-typing errors remain in pages not yet restyled).
- `makemigrations` per app, for example `venv/bin/python3 manage.py makemigrations billing`.

**Migrations do not run in the container entrypoint.** This is on purpose: backend, celery_worker and celery_beat share one image and would race each other. They run once, from the deploy scripts. Always run migrations explicitly after `up`.

## Deploy and multi-tenancy

See `DEPLOY.md`. Code is developed on the Mac and deployed to a Raspberry Pi 5 production host (user `pi`, `~/ISP`; the IP is `PI_HOST` in the scripts).
- `./deploy_update.sh` covers the normal case. It rsyncs, backs up the DB to `~/isp_backups/`, builds with the cache, runs `up -d`, then migrates.
- `./deploy_fresh.sh` is only for a new host or a broken Docker state.
- `./provision_company.sh <slug> "<Name>" <port>` and `./deprovision_company.sh` manage extra tenants. Each tenant runs its own app containers from `docker-compose.company.yml` with `companies/<slug>.env`. All tenants share one Postgres and one Redis (one DB, and one Redis index, per tenant) over the external `isp_shared_network`.
- Compose volumes are `external: true`. They must exist before `up`, and the deploy scripts create them.
- Env files: `.env.prod` (the default `ISP_ENV_FILE`), `.env.local`, and `companies/*.env`. All of these are gitignored; only `.env.local.example` and `companies/.env.template` are tracked. Never commit secrets.

## Conventions and gotchas

- Code comments in this repo are long and explain *why*. Match that style when you change non-obvious behavior.
- `backend/apps/network/tests.py` is indented with tabs. Keep the indentation of whichever file you are editing.
- The Docker networks have fixed subnets (`172.28.0.0/24`, `172.29.0.0/24`) because UISP runs on the same Pi and hard-codes `172.18.251.0/24`; don't drop the `ipam` blocks. Docker can't change an existing network's subnet, so changing them means `docker compose down` + `up` on the Pi.
- Never publish a port for `whatsapp_service`. Network isolation is its only access control.
- Removing an entry from `beat_schedule` doesn't remove it from `DatabaseScheduler`'s table; delete the `PeriodicTask` row in a data migration too (see `network/migrations/0009_remove_cpe_sync_schedule.py`).
- Changes that touch the real network (Pi, VPS, MikroTik) should be prepared as commands for the user to run, not run directly.
- `backend/logs/isp_billing.log` is tracked and changes constantly. Don't commit its churn.
