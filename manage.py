#!/usr/bin/env python special file
"""Django's command-line utility for administrative tasks."""
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit


def main():
    """Run administrative tasks."""
    project_root = Path(__file__).resolve().parent
    django_root = project_root / 'mysite'
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    if str(django_root) not in sys.path:
        sys.path.insert(1, str(django_root))
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    ddl_commands = {
        "migrate_schemas",
        "reconcile_timetable_migrations",
        "process_provisioning_jobs",
        "provision_tenants",
    }
    if command in ddl_commands:
        import logging
        logger = logging.getLogger(__name__)
        provisioning_url = os.getenv("PROVISIONING_DATABASE_URL")
        database_url = provisioning_url or os.getenv("DATABASE_URL", "")
        if urlsplit(database_url).port == 6543:
            logger.warning(
                "DDL command %s was requested with a transaction-mode database URL (port 6543); "
                "set PROVISIONING_DATABASE_URL to a Supabase session-pooler (5432) or direct URL. "
                "No DDL will be attempted over transaction mode.",
                command,
            )
            raise SystemExit(2)
        if provisioning_url:
            os.environ["DATABASE_URL"] = provisioning_url

    if 'test' in sys.argv[1:]:
        os.environ['DJANGO_SETTINGS_MODULE'] = 'mysite.settings_test'
    else:
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
