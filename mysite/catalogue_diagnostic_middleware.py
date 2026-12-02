"""Track catalogue requests before tenant and session middleware execute."""

import re
import uuid

from django.utils import timezone


CATALOGUE_PATH = re.compile(r'/api/timetable/catalogue/?$')
CLIENT_REQUEST_ID = re.compile(r'^[A-Za-z0-9._:-]{8,80}$')


class CatalogueDiagnosticMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if CATALOGUE_PATH.search(request.path or ''):
            supplied = str(request.headers.get('X-Client-Request-ID', '') or '').strip()
            client_request_id = (
                supplied if CLIENT_REQUEST_ID.fullmatch(supplied)
                else f'UNI-TT-CLIENT-{uuid.uuid4().hex[:20].upper()}'
            )
            request._catalogue_diagnostic_context = {
                'error_id': f"UNI-TT-{timezone.now():%Y%m%d}-{uuid.uuid4().hex.upper()}",
                'client_request_id': client_request_id,
                'stage': 'middleware_chain',
                'path': request.path,
                'method': request.method,
                'tenant_id': None,
                'tenant_schema': None,
                'owner_id': None,
                'resolved_url': None,
            }
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        context = getattr(request, '_catalogue_diagnostic_context', None)
        if context is None:
            return None
        match = getattr(request, 'resolver_match', None)
        context['stage'] = 'view_dispatch'
        context['resolved_url'] = getattr(match, 'view_name', None)
        return None
