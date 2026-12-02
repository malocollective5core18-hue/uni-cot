from django.apps import AppConfig
import logging
import re
import sys
import traceback

from django.urls import resolve

logger = logging.getLogger('core.catalogue')


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        from django.core.signals import got_request_exception

        got_request_exception.connect(
            log_unhandled_catalogue_exception,
            dispatch_uid='core.log_unhandled_catalogue_exception',
            weak=False,
        )


def log_unhandled_catalogue_exception(sender, request, **kwargs):
    """Capture the original exception while Django is converting it to a 500."""
    context = getattr(request, '_catalogue_diagnostic_context', None)
    if context is None:
        return

    exception = kwargs.get('exception') or sys.exc_info()[1]
    if exception is None:
        return

    tenant = getattr(request, 'tenant', None)
    context['tenant_id'] = getattr(tenant, 'id', None)
    context['tenant_schema'] = getattr(tenant, 'schema_name', None)
    try:
        service_user = request.session.get('service_user') or {}
    except Exception:
        service_user = {}
    context['owner_id'] = service_user.get('owner_id')
    context['service_user_type'] = service_user.get('user_type')
    match = getattr(request, 'resolver_match', None)
    if match is None:
        try:
            match = resolve(request.path_info)
        except Exception:
            match = None
    if match is not None:
        context['resolved_url'] = getattr(match, 'view_name', None)

    frames = traceback.extract_tb(exception.__traceback__)
    stack = '\n'.join(
        f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
        for frame in frames
    )
    # Parser/storage/serialization messages can contain workbook or provider
    # data. Keep useful dispatch/middleware messages (including TypeError text)
    # but never log those data-processing messages.
    if context['stage'] in {
        'middleware_chain', 'tenant_resolution', 'tenant_resolved',
        'tenant_schema_activation', 'view_dispatch', 'owner_authorization',
        'tenant_state_lookup',
    }:
        message = str(exception)
        message = re.sub(r'https?://[^\s\]\[<>"\']+', '[url redacted]', message, flags=re.I)
        message = re.sub(
            r'(?i)(token|secret|password|signature|api[_-]?key)=([^&\s]+)',
            r'\1=[redacted]', message,
        )
        message = message[:1000]
    else:
        message = '[message omitted for data safety]'
    context['exception_type'] = type(exception).__name__
    logger.error(
        'CATALOGUE_UNHANDLED_EXCEPTION error_id=%s client_request_id=%s '
        'stage=%s path=%s method=%s resolved_url=%s tenant_id=%s '
        'tenant_schema=%s service_user_type=%s owner_id=%s exception_type=%s exception_message=%s\n%s',
        context['error_id'], context['client_request_id'] or '-', context['stage'],
        context['path'], context['method'], context['resolved_url'] or '-',
        context['tenant_id'] if context['tenant_id'] is not None else '-',
        context['tenant_schema'] or '-', context['service_user_type'] or '-', context['owner_id'] or '-',
        context['exception_type'], message, stack,
    )
