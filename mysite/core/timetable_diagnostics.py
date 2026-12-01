"""Capture the original exception for unhandled owner catalogue requests."""

import logging
import re
import sys
import uuid

from django.core.signals import got_request_exception
from django.utils import timezone


logger = logging.getLogger(__name__)
_CLIENT_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._:-]{8,80}$')
_CATALOGUE_PATH = '/api/timetable/catalogue/'


def log_owner_timetable_catalogue_exception(sender, request, **kwargs):
    """Log a traceback with the same server ID the catalogue 500 handler returns."""
    if _CATALOGUE_PATH not in (getattr(request, 'path', '') or ''):
        return

    exc_info = sys.exc_info()
    exception = exc_info[1]
    if exception is None:
        # Django emits this signal inside its active exception handler. If a
        # custom caller sends it outside that context, leave a clear signal.
        exc_info = None

    created = timezone.now()
    client_request_id = str(request.headers.get('X-Client-Request-ID', '') or '').strip()
    if not _CLIENT_REQUEST_ID_RE.fullmatch(client_request_id):
        client_request_id = f"UNI-TT-CLIENT-{uuid.uuid4().hex[:20].upper()}"

    error_id = getattr(request, '_timetable_error_id', None)
    if not error_id:
        error_id = f"UNI-TT-{created:%Y%m%d}-{uuid.uuid4().hex.upper()}"
        request._timetable_error_id = error_id
    request._timetable_client_request_id = client_request_id
    request._timetable_exception_type = type(exception).__name__ if exception else None

    tenant = getattr(request, 'tenant', None)
    try:
        user = getattr(request, 'session', {}).get('service_user') or {}
        user_id = user.get('owner_id')
    except Exception:
        # Do not let a failed Redis-backed session read hide the original error.
        user_id = None

    context = {
        'error_id': error_id,
        'client_request_id': client_request_id,
        'error_code': 'UNHANDLED_CATALOGUE_SERVER_ERROR',
        'operation': 'course_catalogue_pipeline',
        'path': request.path,
        'tenant_id': getattr(tenant, 'id', None),
        'tenant_schema': getattr(tenant, 'schema_name', None),
        'user_id': user_id,
        'timestamp': created.isoformat(),
        'exception_type': type(exception).__name__ if exception else None,
    }
    logger.error(
        'Unhandled timetable catalogue exception: %s', context,
        exc_info=exc_info,
    )


def connect_catalogue_exception_logging():
    """Connect the receiver explicitly from CoreConfig.ready()."""
    got_request_exception.connect(
        log_owner_timetable_catalogue_exception,
        dispatch_uid='core.log_owner_timetable_catalogue_exception',
        weak=False,
    )
