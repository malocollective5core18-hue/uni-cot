from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        from .timetable_diagnostics import connect_catalogue_exception_logging

        connect_catalogue_exception_logging()
