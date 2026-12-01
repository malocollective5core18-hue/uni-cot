# Timetable migration 0007 recovery

`core.0007_timetable_state_and_shared_source` creates `core_foundertimetablesource`
and `core_tenanttimetablestate`. Production was reported to have these relations
in schemas whose `django_migrations` history stops at `core.0006`. Django therefore
tries to create relations that already exist. This repository review did not connect
to production, so the reported catalog state and the origin of those tables are not
independently verified.

The repository's `render.yaml` start command runs
`reconcile_timetable_migrations` before any call to `migrate_schemas`. The
command checks `public` and registered tenant schemas. For a schema whose
recorded history includes `core.0006`, it compares existing timetable table
columns, PostgreSQL types, nullability, lengths, defaults, primary keys, check
constraints, and unexpected indexes/unique/foreign-key constraints against the
historical model state at `core.0007`. Server defaults may be absent, or match
the model's explicit numeric/JSON defaults; `auto_now` timestamps also accept
recognized current-time expressions such as `now()`. Unknown defaults stop
recovery. Positive-integer checks must enforce the model's minimum values; known
stronger forms such as singleton `id = 1`, `version >= 1`, and `revision >= 1`
are accepted without changing those constraints. Missing/weaker checks and
unrecognized checks stop recovery. If all existing
tables match, it creates any missing counterpart using the historical model and
records `core.0007` in that schema's `django_migrations` table in the same database
transaction. It does not update timetable rows or file references. A schema with no
existing timetable tables is left for the ordinary migration. An incompatible table,
timetable table without migration history, or `core.0007` record without its
`core.0006` predecessor stops startup with a diagnostic.

This is a validated reconciliation because migration 0007 has only two
`CreateModel` operations. It avoids modifying an already released migration and
does not blindly fake it. A mismatch requires an operator to inspect the reported
schema and compare its catalog with the migration before any manual database action.
Do not drop or rename production tables, edit migration history manually, or run
production migrations outside the normal release process without explicit review.

## Deployment sequence

1. Confirm the actual Render `uni-cot-web` Build Command only installs
   dependencies and collects static assets. The start command must match the
   sequence below; a dashboard-managed service may not automatically consume
   `render.yaml` changes.
2. Review and approve the Blueprint sync or Dashboard command update, then
   explicitly approve the deployment. No production database command or
   deployment is run by this runbook.
3. Let startup run reconciliation before `migrate_schemas --shared`. Confirm
   each public/registered tenant schema reports `fresh`, `adopted`, or
   `already-applied` before shared migration continues.
4. If reconciliation stops on a mismatch, retain the diagnostic and have an
   operator inspect that schema's exact columns and constraints. Resolve the drift
   with an approved, schema-specific plan; do not bypass the check.
5. Bootstrap the public tenant state, run tenant-schema migrations, and start
   Gunicorn only after those synchronous steps succeed. Verify public and tenant
   timetable read/write paths and the service health endpoints after release.

The repository start sequence is:

```bash
python manage.py reconcile_timetable_migrations &&
python manage.py migrate_schemas --shared --noinput &&
python manage.py bootstrap_render &&
python manage.py migrate_schemas --tenant --noinput &&
(python manage.py process_provisioning_jobs --once &) &&
exec gunicorn --bind 0.0.0.0:$PORT --workers 1 --worker-class uvicorn.workers.UvicornWorker --timeout 120 --access-logfile - --error-logfile - mysite.asgi:application
```

For manual migration runs against an environment that may contain pre-existing
timetable tables, run `python manage.py reconcile_timetable_migrations` before
`python manage.py migrate_schemas --shared`. Both are treated as DDL commands by
`manage.py`: they select `PROVISIONING_DATABASE_URL` when configured and reject
the transaction-mode pooler.
