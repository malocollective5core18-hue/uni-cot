# Timetable migration 0007 recovery

`core.0007_timetable_state_and_shared_source` creates `core_foundertimetablesource`
and `core_tenanttimetablestate`. Production was reported to have these relations
in schemas whose `django_migrations` history stops at `core.0006`. Django therefore
tries to create relations that already exist. This repository review did not connect
to production, so the reported catalog state and the origin of those tables are not
independently verified.

The repository's `render.yaml` start command runs
`reconcile_timetable_migrations` before any call to `migrate_schemas`. The
command checks `public` and registered tenant schemas. It uses the migration graph
and each schema's recorded `django_migrations` history to select the expected
model state:

- If `core.0007` is not recorded, existing tables are validated strictly against
  the historical state at 0007 before safe adoption. Missing dependency history,
  later recorded migrations without 0007, or unknown schema differences stop
  recovery. Only genuinely missing counterpart tables are created, and recording
  0007 is transactional with that creation.
- If `core.0007` is recorded, the validator checks that its migration dependencies
  and any recorded descendant migrations are present, then builds the Django model
  state from the applied migration graph for that schema. Thus a column added by a
  recorded later migration such as `0009_foundertimetablesource_student_sheet_name`
  is expected, while an extra column not represented by applied migrations remains
  an error. A recorded later migration whose physical schema change is missing also
  fails validation.

Both paths compare table columns, PostgreSQL types, nullability, lengths, defaults,
primary keys, check constraints, and unexpected indexes/unique/foreign-key
constraints. Server defaults may be absent or match recognized model defaults;
`auto_now` timestamps accept recognized current-time expressions such as `now()`.
Unknown defaults and constraints stop recovery. Positive-integer checks must enforce
model minimums; approved stricter forms such as singleton `id = 1`, `version >= 1`,
and `revision >= 1` are accepted without changing those constraints. Existing rows
and file references are not rewritten. A schema with no timetable tables is left for
the ordinary migration. Incompatible tables, missing dependency history, or a
`core.0007` record without its graph predecessors stop startup with a diagnostic.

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
python manage.py process_provisioning_jobs --once &&
exec gunicorn mysite.wsgi:application --bind 0.0.0.0:$PORT --workers 1 --timeout 300
```

The build command remains `pip install -r requirements.txt && python manage.py
collectstatic --noinput --clear`; it does not run database migrations. WSGI is
retained because the repository's realtime report says client reconnect/catch-up
and business-event publishing are incomplete. The browser currently uses polling;
the presence of `mysite.asgi` alone is not a reason to switch production workers.
In path-routing mode, `bootstrap_render` now refuses to delete any legacy tenant
registry row with `schema_name='public'`; it stops with the affected record IDs
and requires explicit operator review.

The current service details supplied for the incident identify Render service
`uni-cot` in Frankfurt, while `render.yaml` declares `uni-cot-web` in Oregon.
Render configuration access is unavailable from this workspace, so Blueprint
association cannot be verified. Confirm the existing service's Blueprint link and
resource identity before any sync; do not create a second service or change live
settings as part of this code repair.

For manual migration runs against an environment that may contain pre-existing
timetable tables, run `python manage.py reconcile_timetable_migrations` before
`python manage.py migrate_schemas --shared`. Both are treated as DDL commands by
`manage.py`: they select `PROVISIONING_DATABASE_URL` when configured and reject
the transaction-mode pooler.
