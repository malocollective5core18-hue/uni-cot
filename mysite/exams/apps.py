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
    """Log the original exception for PDF requests that escape any middleware."""
    if not re.search(r'/api/timetable/exam-pdf/(test1|test2|ue|supplementary)/', request.path or ''):
        return

    # Django's got_request_exception signal sends the request but omits the
    # exception argument. The signal is synchronous inside Django's active
    # exception handler, so sys.exc_info() retains the original exception.
    exception = kwargs.get('exception') or sys.exc_info()[1]
    if exception is None:
        return

    from exams.views import _exam_pdf_log_event, _exam_pdf_request_context

    match = re.search(r'/api/timetable/exam-pdf/(test1|test2|ue|supplementary)/', request.path or '')
    context = _exam_pdf_request_context(request, match.group(1))
    context['error_code'] = 'UNHANDLED_EXAM_PDF_SERVER_ERROR'
    _exam_pdf_log_event(context, 'EXAM_PDF_FAILURE', status=500, exception=exception)
