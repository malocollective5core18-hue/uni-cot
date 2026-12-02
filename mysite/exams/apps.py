import re
import sys

from django.apps import AppConfig


class ExamsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'exams'
    verbose_name = 'Founder examination timetables'

    def ready(self):
        from django.core.signals import got_request_exception

        got_request_exception.connect(
            log_unhandled_exam_pdf_exception,
            dispatch_uid='exams.log_unhandled_exam_pdf_exception',
            weak=False,
        )


def log_unhandled_exam_pdf_exception(sender, request, **kwargs):
    """Record exceptions Django converts to 500 responses outside the view."""
    if not re.search(r'/api/timetable/exam-pdf/(test1|test2|ue)/', request.path or ''):
        return
    exception = kwargs.get('exception') or sys.exc_info()[1]
    if exception is None:
        return

    from exams.views import _exam_pdf_request_context, _log_exam_pdf_exception

    match = re.search(r'/api/timetable/exam-pdf/(test1|test2|ue)/', request.path or '')
    context = _exam_pdf_request_context(request, match.group(1))
    _log_exam_pdf_exception('Unhandled examination PDF request', context, exception)
