# Render Free deployment guide

This project supports a Render free-tier deployment with one web service. The web service remains alive via a monitored keepalive, exposes lightweight health endpoints, and can run the bounded in-process tenant provisioner after its Gunicorn worker forks.

## Required services

1. Web service
   - Runs Django via Gunicorn.
   - Exposes `/healthz/` and `/readyz/`.
   - Uses the same environment variables as the standard app.
   - Must be kept alive by an external monitor such as UptimeRobot or Render's own health checks.

2. In-process provisioner
   - Enabled only with `TENANT_PROVISION_INPROCESS=true`.
   - Starts from Gunicorn's `post_fork` hook, drains due jobs once, then wakes every 120 seconds.
   - Uses a PostgreSQL advisory lock, so only one web worker performs provisioning if the service is scaled later.

## Health endpoints

- `/healthz/` returns plain text `ok` and performs no database or session work.
- `/readyz/` runs a minimal database and cache probe and returns:
  - `200` when both checks succeed.
  - `503` when the database or cache is unavailable.

These endpoints are intentionally lightweight so Render or an external monitor can validate service health without hitting application logic or tenant-specific paths.

## Provisioning tick safety net

The app also supports an optional `/internal/provision-tick/?token=...` endpoint for a manual wake-up trigger when a worker is not yet running or needs a kick after a write. This is not a replacement for the dedicated worker; it is only a backup signal used in an emergency or during a deploy.

Enable it with:

- `PROVISION_TICK_ALLOW_QUERY_TOKEN=true`
- `PROVISION_TICK_TOKEN=<shared-secret>`

The token must be supplied as a URL query parameter. Keep the token private and do not expose it in URLs meant for public logs or screenshots.

## Worker behavior

The in-process fell-back worker is enabled by default when the app is running in a normal web process. It wakes up after a tenant enqueue and polls every 120 seconds when idle.

The Free-tier production contract is:

- Owner registration enqueues a provisioning job.
- Gunicorn's in-process provisioner works the queue when `TENANT_PROVISION_INPROCESS=true`.
- Once the tenant is ready, the owner can access the tenant workspace through the routed path.
- A pending tenant remains intentionally blocked until provisioning succeeds.

This is a Free-tier fallback, not a high-throughput worker architecture. Provisioning remains serialized, and long schema migrations can still consume the one web worker's resources.

## Render-specific notes

- Free-tier services are not a substitute for a production-ready always-on worker.
- Set `DJANGO_TRUSTED_PROXY_IPS=127.0.0.1` for Render.  The app accepts
  `X-Forwarded-For` for rate-limit identity only when the direct connection is
  from this configured proxy peer; do not add public client networks here.
- Keep the web service alive with an external monitor so the app is not silently suspended by a cold start.
- Monitor Postgres expiry, database connectivity, and queue backlog after each deploy.
- Back up tenant data and schema changes outside the free-tier plan if the service is used for real customer workloads.

## Render process commands

The repository Blueprint keeps dependency installation and static collection in
the build phase. Because this service has no Render pre-deploy phase, database
initialization runs serially in `startCommand` before Gunicorn:

```bash
python manage.py reconcile_timetable_migrations &&
python manage.py migrate_schemas --shared --noinput &&
python manage.py bootstrap_render &&
python manage.py migrate_schemas --tenant --noinput &&
python manage.py process_provisioning_jobs --once &&
exec gunicorn mysite.wsgi:application --bind 0.0.0.0:$PORT --workers 1 --timeout 300
```

The order matters: reconciliation inspects the public schema and currently
registered tenant schemas before the shared migration can apply `core.0007`;
shared migrations then create/update the public tenant registry; bootstrap
performs the existing public setup and due-tenant provisioning; the explicit
tenant migration pass updates registered tenant schemas; the bounded queue pass
then runs before Gunicorn. A failed queue pass now returns a non-zero command
status, while individual tenant job failures are recorded and do not block the
web process. `&&` stops startup on any failed synchronous step.

In path-routing mode, `bootstrap_render` stops with a diagnostic if it finds a
legacy `CRTenant` row using `schema_name='public'`. It preserves that row and
does not guess whether its related records are disposable; an operator must
review any such record explicitly before startup can continue.

The service currently remains WSGI. The ASGI application and Channels consumer
exist, but the reviewed realtime report says client reconnect/catch-up and
business-event publishing are incomplete; current browser updates use the
tenant-scoped polling client. Do not change the production worker to ASGI until
the realtime client and event path are complete and the documented load gates
have been measured.


## Startup recovery and Supabase pooler

`render.yaml` has no `preDeployCommand`: its configured Free service runs
recovery, shared migrations, bootstrap, tenant migrations, and a bounded
provisioning queue pass in its start command. This ensures database work runs
after the build, against the deployed database. The request path provides an
additional throttled recovery trigger for due queued/retryable jobs. The actual
Render service may still have different commands until its Blueprint or
dashboard settings are inspected and verified.

### Existing Render service and Blueprint identity

The service details supplied for the current incident identify the existing
service as `uni-cot` in Frankfurt, while this repository Blueprint declares
`uni-cot-web` in Oregon. The supplied service inspection also reports a WSGI
start command. This workspace has no Render service connection, so it cannot
verify whether the existing service is Blueprint-managed or dashboard-managed.
Do not sync this Blueprint or change the resource name/region until the existing
service ID is confirmed as the Blueprint resource. A sync under the wrong
identity could create or alter a different service.

Before a release, inspect the existing service `srv-d7fegvhkh4rs739nmjeg` in the
Render Dashboard. If it is linked to a Blueprint, confirm the linked resource,
repository, branch, and root `render.yaml` path before reviewing any proposed
sync. If dashboard-managed, update only that existing service's commands after
review. Keep its name and Frankfurt region unless the owner separately approves
a service identity/region change.

Render service settings can diverge from this file when the existing service is
dashboard-managed or when a dashboard edit overrides the Blueprint. After this
commit is approved for deployment:

1. In Render, open the existing `uni-cot` service and check whether it is
   Blueprint-managed (the Dashboard marks linked resources and shows the
   associated Blueprint).
2. If it is Blueprint-managed, open that Blueprint's Settings and verify its
   repository, `admin-controller-fix` branch, and root `render.yaml` path. Run a
   Manual Sync (or review the pending Auto Sync) and inspect the proposed change
   for the existing service resource. Confirm the resulting build and start
   commands match the sequence above; do not create a second service or Blueprint.
3. If it is not Blueprint-managed, open `uni-cot` → Settings and set the
   Build Command to `pip install -r requirements.txt && python manage.py
   collectstatic --noinput --clear`. Set its Start Command to the complete
   `&&`-chained sequence above. Save only after reviewing the exact values.
4. Verify the service's configured commands in Settings before triggering a
   deploy. A Git push alone does not prove a dashboard-managed service adopted
   `render.yaml`.

The repository does not have Render API credentials or a Render service
configuration connection, so it cannot determine whether this specific service
is Blueprint-managed or synchronize its Dashboard settings directly. Render's
Blueprint documentation describes existing-resource association and sync
behavior: [Render Blueprints](https://render.com/docs/infrastructure-as-code).

Use a Supabase session-pooler URL on port 5432, or a direct Postgres URL, for
`DATABASE_URL`. Do not use the transaction pooler on port 6543 for tenant web
requests: django-tenants relies on schema selection through PostgreSQL
`search_path`, which transaction pooling does not preserve between
transactions. Set `PROVISIONING_DATABASE_URL` to a session-pooler or direct URL
when tenant DDL/migration commands need a separate connection. The app refuses
schema DDL over port 6543 when no provisioning URL is set.
