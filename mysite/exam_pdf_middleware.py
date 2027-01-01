"""Attach one diagnostic context to examination PDF requests before routing."""

import re


EXAM_PDF_PATH = re.compile(r'/api/timetable/exam-pdf/(?P<exam_type>test1|test2|ue|supplementary)/')


class ExamPDFDiagnosticMiddleware:
    """Preserve request correlation even when tenant or other middleware fails."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        match = EXAM_PDF_PATH.search(request.path or '')
        if match:
            from exams.views import _exam_pdf_request_context

            request._exam_pdf_diagnostic_context = _exam_pdf_request_context(
                request, match.group('exam_type'),
            )
            request._exam_pdf_diagnostic_context['stage'] = 'EXAM_PDF_REQUEST_PIPELINE'
        return self.get_response(request)
