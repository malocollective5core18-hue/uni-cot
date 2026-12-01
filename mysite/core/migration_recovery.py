"""Validated adoption of timetable tables left behind by interrupted migrations."""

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


def _normalize_default(default):
    """Normalize PostgreSQL's displayed default expression for allowlist checks."""
    if default is None:
        return None
    value = default.strip().lower()
    while value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    value = re.sub(
        r"::(?:smallint|integer|bigint|jsonb|character varying|text|timestamp with time zone)",
        "",
        value,
    ).strip()
    if re.fullmatch(r"'[-+]?\d+'", value):
        value = value[1:-1]
    elif re.fullmatch(r"'\{\}'", value):
        value = "{}"
    return value


def _compatible_default(field, actual_default):
    """Accept no server default or a narrowly recognized equivalent of model default."""
    actual = _normalize_default(actual_default)
    if actual is None:
        return True

    if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
        return actual in {"now()", "current_timestamp", "transaction_timestamp()"}

    if not field.has_default():
        return False

    model_default = field.get_default()
    if isinstance(model_default, dict):
        expected = "{}"
    elif isinstance(model_default, (int, float)) and not isinstance(model_default, bool):
        expected = str(model_default)
    else:
        return False
    return actual == expected


def _positive_check_minimum(expression, column):
    """Return the enforced integer lower bound for a simple positive-field CHECK."""
    normalized = _normalize_check(expression)
    match = re.fullmatch(rf"{re.escape(column.lower())}(>=|>|=)(-?\d+)", normalized)
    if not match:
        return None
    operator, raw_value = match.groups()
    value = int(raw_value)
    if operator == ">=":
        return value
    if operator == ">":
        return value + 1
    return value if column == "id" and value == 1 else None


def _validate_checks(table_name, model, check_definitions):
    """Validate required positive checks while allowing known, safe strengthening."""
    requirements = {}
    allowed_minima = {}
    for field in model._meta.local_fields:
        if field.get_internal_type() not in {
            "PositiveSmallIntegerField", "PositiveIntegerField", "PositiveBigIntegerField",
        }:
            continue
        column = field.column.lower()
        requirements[column] = 0
        minima = {0}
        if field.has_default() and isinstance(field.get_default(), int):
            minima.add(field.get_default())
        allowed_minima[column] = minima

    if not requirements:
        return [] if not check_definitions else [
            f"{table_name}: unexpected check constraints {check_definitions}"
        ]

    errors = []
    covered = set()
    rejected = []
    for definition in check_definitions:
        normalized = _normalize_check(definition)
        column = next(
            (candidate for candidate in requirements if normalized.startswith(candidate)),
            None,
        )
        if column is None:
            rejected.append(definition)
            continue
        minimum = _positive_check_minimum(definition, column)
        if minimum not in allowed_minima[column]:
            rejected.append(definition)
            continue
        covered.add(column)

    missing = sorted(set(requirements) - covered)
    if rejected or missing:
        errors.append(
            f"{table_name}: check constraints differ; expected checks enforcing "
            f"minimums {requirements} (or approved stricter defaults), "
            f"found {check_definitions}; missing coverage {missing}; "
            f"unrecognized/weaker checks {rejected}"
        )
    return errors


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
        if not _compatible_default(field, description.default):
            errors.append(
                f"{table_name}.{column}: unexpected or incompatible database default "
                f"{description.default!r}"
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
        actual_checks = [row[0] for row in cursor.fetchall()]
    errors.extend(_validate_checks(table_name, model, actual_checks))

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


def _migration_state_models(*, loader=None, applied_migrations=None):
    """Return the timetable models at 0007 or the supplied applied state."""
    loader = loader or MigrationLoader(None, load=True)
    nodes = [MIGRATION] if applied_migrations is None else sorted(applied_migrations)
    state = loader.project_state(nodes)
    try:
        return [state.apps.get_model("core", model_name) for model_name in TABLE_MODELS]
    except LookupError as error:
        raise TimetableSchemaMismatch(
            f"The applied migration state no longer contains a required timetable model: {error}"
        ) from error


def _migration_plan(loader, node):
    try:
        return set(loader.graph.forwards_plan(node))
    except KeyError as error:
        raise TimetableSchemaMismatch(
            f"Migration {node[0]}.{node[1]} is missing from the repository migration graph."
        ) from error


def _describe_migrations(nodes):
    return ", ".join(f"{app}.{name}" for app, name in sorted(nodes))


def _migration_nodes(applied_migrations):
    """Normalize MigrationRecorder's mapping of applied nodes to a set."""
    return set(applied_migrations)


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
        has_migration_table = _schema_has_table(
            schema_name, recorder.Migration._meta.db_table,
        )
        if not has_migration_table:
            historical_models = _migration_state_models()
            tables_present = {
                model._meta.db_table: _table_exists(schema_name, model._meta.db_table)
                for model in historical_models
            }
            if any(tables_present.values()):
                raise TimetableSchemaMismatch(
                    f"Schema {schema_name!r} has timetable tables but no "
                    "django_migrations history; refusing to infer migration state."
                )
            return "fresh"

        applied = _migration_nodes(recorder.applied_migrations())
        loader = MigrationLoader(None, load=True)
        historical_models = _migration_state_models(loader=loader)
        tables_present = {
            model._meta.db_table: _table_exists(schema_name, model._meta.db_table)
            for model in historical_models
        }
        migration_applied = MIGRATION in applied
        required_history = _migration_plan(loader, MIGRATION)
        required_history.discard(MIGRATION)
        later_applied = {
            node for node in applied
            if node != MIGRATION
            and node in loader.graph.nodes
            and MIGRATION in _migration_plan(loader, node)
        }
        if not migration_applied and later_applied:
            raise TimetableSchemaMismatch(
                f"Schema {schema_name!r} records later timetable migration(s) "
                f"{_describe_migrations(later_applied)} without core.0007; "
                "refusing to infer or reconstruct migration history."
            )

        missing_dependencies = required_history - applied
        if migration_applied:
            for node in later_applied:
                missing_dependencies.update(_migration_plan(loader, node) - applied - {node})
            if missing_dependencies:
                raise TimetableSchemaMismatch(
                    f"Schema {schema_name!r} records timetable migrations without "
                    f"their required predecessor history: {_describe_migrations(missing_dependencies)}."
                )
            models = _migration_state_models(loader=loader, applied_migrations=applied)
        else:
            if missing_dependencies:
                if any(tables_present.values()):
                    raise TimetableSchemaMismatch(
                        f"Schema {schema_name!r} has timetable tables without the "
                        f"required predecessor migration history: {_describe_migrations(missing_dependencies)}."
                    )
                return "not-ready"
            if not any(tables_present.values()):
                return "fresh"
            models = historical_models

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
