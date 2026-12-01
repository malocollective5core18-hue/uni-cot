"""Validated adoption of timetable tables left behind by interrupted migrations."""

from collections import Counter
import re

from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder


MIGRATION = ("core", "0007_timetable_state_and_shared_source")
PREVIOUS_MIGRATION = ("core", "0006_usergroup_assignment_mode")
TABLE_MODELS = ("FounderTimetableSource", "TenantTimetableState")


class TimetableSchemaMismatch(RuntimeError):
    """An existing timetable table differs from migration 0007's schema."""


def _table_exists(schema_name, table_name):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_class AS table_object
                JOIN pg_catalog.pg_namespace AS schema_object
                  ON schema_object.oid = table_object.relnamespace
                WHERE schema_object.nspname = %s
                  AND table_object.relname = %s
            )
            """,
            [schema_name, table_name],
        )
        return cursor.fetchone()[0]


def _schema_has_table(schema_name, table_name):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = %s AND table_name = %s
            )
            """,
            [schema_name, table_name],
        )
        return cursor.fetchone()[0]


def _normalize_check(expression):
    expression = re.sub(r"^CHECK\s*", "", expression.strip(), flags=re.IGNORECASE)
    return re.sub(r'[\s"()]', "", expression).lower()


def _validate_table(schema_name, model):
    table_name = model._meta.db_table
    if not _table_exists(schema_name, table_name):
        return [f"{table_name}: missing"]

    errors = []
    expected_fields = {field.column: field for field in model._meta.local_fields}
    with connection.cursor() as cursor:
        descriptions = connection.introspection.get_table_description(cursor, table_name)
        constraints = connection.introspection.get_constraints(cursor, table_name)

    actual_fields = {description.name: description for description in descriptions}
    missing_columns = sorted(set(expected_fields) - set(actual_fields))
    extra_columns = sorted(set(actual_fields) - set(expected_fields))
    if missing_columns:
        errors.append(f"{table_name}: missing columns {missing_columns}")
    if extra_columns:
        errors.append(f"{table_name}: unexpected columns {extra_columns}")

    type_aliases = {
        "FileField": "CharField",
        "PositiveSmallIntegerField": "SmallIntegerField",
        "PositiveIntegerField": "IntegerField",
    }
    for column, field in expected_fields.items():
        description = actual_fields.get(column)
        if description is None:
            continue
        actual_type = connection.introspection.get_field_type(
            description.type_code, description,
        )
        expected_type = type_aliases.get(field.get_internal_type(), field.get_internal_type())
        if actual_type != expected_type:
            errors.append(
                f"{table_name}.{column}: expected type {expected_type}, found {actual_type}"
            )
        if bool(description.null_ok) != bool(field.null):
            errors.append(
                f"{table_name}.{column}: expected null={field.null}, "
                f"found null={description.null_ok}"
            )
        if field.max_length is not None and description.internal_size != field.max_length:
            errors.append(
                f"{table_name}.{column}: expected max length {field.max_length}, "
                f"found {description.internal_size}"
            )
        if description.default is not None:
            errors.append(
                f"{table_name}.{column}: unexpected database default {description.default!r}"
            )

    primary_keys = [
        item for item in constraints.values() if item.get("primary_key")
    ]
    expected_primary_key = [field.column for field in model._meta.local_fields if field.primary_key]
    if len(primary_keys) != 1 or primary_keys[0].get("columns") != expected_primary_key:
        errors.append(
            f"{table_name}: expected primary key on {expected_primary_key}, "
            f"found {[item.get('columns') for item in primary_keys]}"
        )

    expected_checks = Counter(
        _normalize_check(check)
        for field in model._meta.local_fields
        if (check := field.db_check(connection)) is not None
    )
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT pg_get_constraintdef(constraint_object.oid)
            FROM pg_catalog.pg_constraint AS constraint_object
            JOIN pg_catalog.pg_class AS table_object
              ON table_object.oid = constraint_object.conrelid
            JOIN pg_catalog.pg_namespace AS schema_object
              ON schema_object.oid = table_object.relnamespace
            WHERE schema_object.nspname = %s
              AND table_object.relname = %s
              AND constraint_object.contype = 'c'
            """,
            [schema_name, table_name],
        )
        actual_checks = Counter(_normalize_check(row[0]) for row in cursor.fetchall())
    if actual_checks != expected_checks:
        errors.append(
            f"{table_name}: check constraints differ; expected "
            f"{sorted(expected_checks.elements())}, found {sorted(actual_checks.elements())}"
        )

    non_primary_indexes_or_constraints = [
        name for name, item in constraints.items()
        if not item.get("primary_key")
        and (item.get("index") or item.get("unique") or item.get("foreign_key"))
    ]
    if non_primary_indexes_or_constraints:
        errors.append(
            f"{table_name}: unexpected indexes or constraints "
            f"{sorted(non_primary_indexes_or_constraints)}"
        )
    return errors


def _migration_state_models():
    loader = MigrationLoader(None, load=True)
    state = loader.project_state([MIGRATION])
    return [state.apps.get_model("core", model_name) for model_name in TABLE_MODELS]


def reconcile_timetable_schema(schema_name):
    """Validate/adopt existing 0007 tables, creating only missing counterparts.

    Migration 0007 contains only CreateModel operations for these two tables.
    When a prior deployment left correctly shaped tables but did not record the
    migration, adoption records 0007 only after validating every existing table
    and creating any missing table inside the same transaction.
    """
    original_schema = connection.schema_name
    original_include_public = connection.include_public_schema
    connection.set_schema(schema_name, include_public=False)
    try:
        recorder = MigrationRecorder(connection)
        models = _migration_state_models()
        tables_present = {
            model._meta.db_table: _table_exists(schema_name, model._meta.db_table)
            for model in models
        }
        has_migration_table = _schema_has_table(
            schema_name, recorder.Migration._meta.db_table,
        )
        if not has_migration_table:
            if any(tables_present.values()):
                raise TimetableSchemaMismatch(
                    f"Schema {schema_name!r} has timetable tables but no "
                    "django_migrations history; refusing to infer migration state."
                )
            return "fresh"

        applied = recorder.applied_migrations()
        migration_applied = MIGRATION in applied
        previous_migration_applied = PREVIOUS_MIGRATION in applied

        if migration_applied and not previous_migration_applied:
            raise TimetableSchemaMismatch(
                f"Schema {schema_name!r} records core.0007 without its "
                "core.0006 predecessor; refusing to infer migration state."
            )

        if not migration_applied and not previous_migration_applied:
            if any(tables_present.values()):
                raise TimetableSchemaMismatch(
                    f"Schema {schema_name!r} has timetable tables without the "
                    "core.0006 predecessor history; refusing to adopt them."
                )
            return "not-ready"
        if not migration_applied and not any(tables_present.values()):
            return "fresh"

        mismatches = [
            error
            for model in models
            if tables_present[model._meta.db_table]
            for error in _validate_table(schema_name, model)
        ]
        if migration_applied:
            mismatches.extend(
                f"{table_name}: migration is recorded but the table is missing"
                for table_name, exists in tables_present.items() if not exists
            )
        if mismatches:
            raise TimetableSchemaMismatch(
                f"Schema {schema_name!r} does not match core migration 0007: "
                + "; ".join(mismatches)
            )
        if migration_applied:
            return "already-applied"

        with transaction.atomic(using=connection.alias):
            with connection.schema_editor() as schema_editor:
                for model in models:
                    if not tables_present[model._meta.db_table]:
                        schema_editor.create_model(model)
            recorder.record_applied(*MIGRATION)
        return "adopted"
    finally:
        connection.set_schema(original_schema, include_public=original_include_public)
