# Timetable migration 0007 recovery

`core.0007_timetable_state_and_shared_source` creates `core_foundertimetablesource`
and `core_tenanttimetablestate`. Production was reported to have these relations
in schemas whose `django_migrations` history stops at `core.0006`. Django therefore
tries to create relations that already exist. This repository review did not connect
to production, so the reported catalog state and the origin of those tables are not
independently verified.

The Render startup command now runs `reconcile_timetable_migrations` before
`migrate_schemas --shared`. The command checks `public` and registered tenant
schemas. For a schema whose recorded history includes `core.0006`, it compares
existing timetable table columns, PostgreSQL types, nullability, lengths, defaults,
primary keys, check constraints, and unexpected indexes/unique/foreign-key
constraints against the historical model state at `core.0007`. If all existing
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

1. Review and merge the code change through the normal branch workflow. No production
   database command or deployment was run as part of this repair.
2. Let the application start command run `reconcile_timetable_migrations` first.
   Confirm each public/tenant schema reports `fresh`, `adopted`, or
   `already-applied` before `migrate_schemas --shared` proceeds.
3. If reconciliation stops on a mismatch, retain the diagnostic and have an
   operator inspect that schema's exact columns and constraints. Resolve the drift
   with an approved, schema-specific plan; do not bypass the check.
4. After the shared migration succeeds and the service is healthy, verify the
   affected public/tenant timetable read and write paths through the normal release
   verification process.

For manual migration runs against an environment that may contain pre-existing
timetable tables, run `python manage.py reconcile_timetable_migrations` before
`python manage.py migrate_schemas --shared`. Both are treated as DDL commands by
`manage.py`: they select `PROVISIONING_DATABASE_URL` when configured and reject
the transaction-mode pooler.
