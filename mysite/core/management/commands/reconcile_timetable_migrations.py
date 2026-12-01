"""Validate timetable tables before Django applies core migration 0007."""

from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django_tenants.utils import get_public_schema_name, schema_context

from core.migration_recovery import (
    TimetableSchemaMismatch,
    _schema_has_table,
    reconcile_timetable_schema,
)
from customers.models import CRTenant


def _schema_exists(schema_name):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s)",
            [schema_name],
        )
        return cursor.fetchone()[0]


class Command(BaseCommand):
    help = (
        "Validate/adopt existing core.0007 timetable tables before normal migrations. "
        "Mismatched tables stop with a diagnostic; no timetable rows are modified."
    )

    def handle(self, *args, **options):
        public_schema = get_public_schema_name()
        schema_names = [public_schema]

        if _schema_has_table(public_schema, CRTenant._meta.db_table):
            with schema_context(public_schema):
                schema_names.extend(
                    CRTenant.objects.exclude(schema_name=public_schema)
                    .order_by("schema_name")
                    .values_list("schema_name", flat=True)
                )

        for schema_name in dict.fromkeys(schema_names):
            if not _schema_exists(schema_name):
                self.stdout.write(f"{schema_name}: no schema; skipped")
                continue
            try:
                result = reconcile_timetable_schema(schema_name)
            except TimetableSchemaMismatch as error:
                raise CommandError(str(error)) from None
            self.stdout.write(f"{schema_name}: {result}")
