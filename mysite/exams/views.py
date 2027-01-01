import hashlib
import logging
import re
import time
import traceback
from pathlib import Path
from uuid import uuid4

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import DatabaseError, transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context

from core.models import TenantTimetableState
from core.permissions import is_public_founder_staff_request
from .models import FounderExamTimetableSource
from .services import (
    ExamCohortAmbiguous,
    ExamCohortNotFound,
    ExamGrid,
    ExamGridCell,
    ExamGridDay,
    ExamTimetableError,
    build_exam_grid_pdf,
    build_exam_pdf,
    _cohort_identity,
    exam_sources_metadata,
    extract_exam_timetable,
    normalize_cohort,
    validate_exam_workbook,
    validate_grid_against_source,
    validate_rendered_exam_pdf,
)


logger = logging.getLogger(__name__)
pdf_logger = logging.getLogger('mysite.exams.pdf')
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
EXAM_TYPES = {key for key, _label in FounderExamTimetableSource.TYPE_CHOICES}
EXAM_LABELS = dict(FounderExamTimetableSource.TYPE_CHOICES)


def _demo_test1_timetable():
    """Return the fixed BAE (65) Test 1 sample, independent of tenant storage."""
    times = (
        '07:00-08:00', '08:00-08:30', '08:30-09:30', '09:30-10:00',
        '10:00-11:00', '11:00-11:30', '11:30-12:30', '12:30-13:00',
        '13:00-14:00', '14:00-14:30', '14:30-15:30', '15:30-16:00',
        '16:00-17:00', '17:00-17:30', '17:30-18:30',
    )
    empty = [ExamGridCell() for _ in times]

    def sample_day(label, exams=()):
        cells = list(empty)
        for index, course, venue in exams:
            cells[index] = ExamGridCell(course=course, venue=venue)
        return ExamGridDay(label, tuple(cells))

    return ExamGrid(
        title='NATIONAL INSTITUTE OF TRANSPORT',
        cohort='BAE (65)',
        time_slots=times,
        days=(
            sample_day('Monday 05/01/2026', (
                (6, 'AEU 08102 Engine Management', 'LR 02&03 BL 14 (72)+LR 04 B14 (30)'),
                (8, 'AEU 08103 Engineering Management', 'LR 02&03 BL 14 (72)+LR 04 B14 (30)'),
            )),
            sample_day('Tuesday 06/01/2026', (
                (2, 'GSU 08106T Law for Engineers', 'LR 02&03 BL 14 (72)+LR 04 B14 (30)'),
                (6, 'AEU 08104 Environmental & Safety Engineering', 'LR 02&03 BL 14 (72)+LR 04 B14 (30)'),
            )),
            sample_day('Wednesday 07/01/2026'),
            sample_day('Thursday 08/01/2026'),
            sample_day('Friday 09/01/2026', (
                (14, 'AEU 08101 Automobile Design & Development', 'LR 02&03 BL 14 (72)+LR 04 B14 (30)'),
            )),
            sample_day('Saturday 10/01/2026'),
            sample_day('Sunday 11/01/2026'),
            sample_day('Monday 12/01/2026'),
            sample_day('Tuesday 13/01/2026'),
        ),
        subtitle='FIRST SEMESTER &nbsp;&nbsp;&nbsp; TEST I &nbsp;&nbsp;&nbsp; YEAR 2025/2026',
    )


@require_http_methods(['GET'])
def api_demo_exam_timetable_pdf(request, exam_type, *args, **kwargs):
    """Return the fixed BAE (65) sample without tenant or database reads."""
    if exam_type != 'test1':
        return JsonResponse({'success': False, 'error': 'Only the Test 01 demo preview is available.'}, status=404)
    try:
        pdf_bytes = build_exam_grid_pdf(_demo_test1_timetable(), 'test1', 'SAMPLE PREVIEW')
    except Exception:
        logger.exception('Could not render the public Test 01 sample PDF')
        return JsonResponse({'success': False, 'error': 'The Test 01 sample PDF is temporarily unavailable.'}, status=503)
    return _pdf_download_response(
        pdf_bytes, 'DEMO_TEST01_BAE65_SAMPLE.pdf', cache_control='public, max-age=3600',
    )


def _delete_storage_file(storage, name):
    if not name:
        return
    try:
        storage.delete(name)
    except Exception:
        logger.exception('Failed to remove a superseded examination workbook from storage')


def _validate_upload(upload):
    if not upload:
        raise ExamTimetableError('Choose an .xlsx examination timetable.')
    filename = Path((upload.name or '').replace('\\', '/')).name
    if Path(filename).suffix.lower() != '.xlsx':
        raise ExamTimetableError('Only .xlsx workbooks are supported. Legacy .xls files are not supported.')
    if upload.size > MAX_UPLOAD_BYTES:
        raise ExamTimetableError('Examination workbooks must be 25 MB or smaller.')
    contents = upload.read(MAX_UPLOAD_BYTES + 1)
    if len(contents) > MAX_UPLOAD_BYTES:
        raise ExamTimetableError('Examination workbooks must be 25 MB or smaller.')
    if not contents.startswith(b'PK\x03\x04'):
        raise ExamTimetableError('The uploaded file is not a valid .xlsx workbook.')
    return filename, contents


def _validate_workbook_for_upload(contents, exam_type):
    digest = hashlib.sha256(contents).hexdigest()
    cache_key = f'exam-upload-validation:v1:{exam_type}:{digest}'
    try:
        cached = cache.get(cache_key)
    except Exception:
        cached = None
    if isinstance(cached, dict) and cached.get('status') in {'GREEN', 'AMBER', 'RED'}:
        summary = dict(cached)
    else:
        summary = validate_exam_workbook(contents, exam_type)
        try:
            cache.set(cache_key, summary, timeout=600)
        except Exception:
            pass
    summary['sha256'] = digest
    return summary


def _store_new_source_file(source_type, filename, contents, uploaded_by_id, expected_sha256=None):
    field = FounderExamTimetableSource._meta.get_field('file')
    storage = field.storage
    path = f'system/exam_timetables/{source_type}-{uuid4().hex}.xlsx'
    stored_name = storage.save(path, ContentFile(contents))
    old_name = None
    try:
        with transaction.atomic():
            source, _created = FounderExamTimetableSource.objects.select_for_update().get_or_create(
                type=source_type,
            )
            old_name = source.file.name if source.file else None
            previous_version = source.version
            source.file.name = stored_name
            source.original_filename = filename[:255]
            source.version = previous_version + 1
            source.uploaded_by_id = uploaded_by_id
            source.uploaded_at = timezone.now()
            source.save(update_fields=('file', 'original_filename', 'version', 'uploaded_by_id', 'uploaded_at'))
            if expected_sha256:
                try:
                    with storage.open(stored_name, 'rb') as stored_file:
                        stored_bytes = stored_file.read(MAX_UPLOAD_BYTES + 1)
                except Exception as exc:
                    raise ExamTimetableError(
                        'The uploaded workbook could not be verified in storage; the previous timetable was preserved.'
                    ) from exc
                if (
                    len(stored_bytes) > MAX_UPLOAD_BYTES
                    or hashlib.sha256(stored_bytes).hexdigest() != expected_sha256
                ):
                    raise ExamTimetableError(
                        'The stored workbook failed its integrity check; the previous timetable was preserved.'
                    )
        transaction.on_commit(lambda: _delete_storage_file(storage, old_name))
    except Exception:
        _delete_storage_file(storage, stored_name)
        raise
    return source


def _delete_source(source_type):
    with transaction.atomic():
        source = FounderExamTimetableSource.objects.select_for_update().filter(type=source_type).first()
        if not source:
            return None
        old_name = source.file.name if source.file else None
        if not old_name:
            return source
        storage = source.file.storage
        source.file = ''
        source.original_filename = ''
        source.uploaded_by_id = None
        source.version += 1
        source.uploaded_at = timezone.now()
        source.save(update_fields=('file', 'original_filename', 'version', 'uploaded_by_id', 'uploaded_at'))
    transaction.on_commit(lambda: _delete_storage_file(storage, old_name))
    return source


@require_http_methods(['GET', 'POST', 'DELETE'])
def api_founder_exam_timetable_source(request, exam_type, *args, **kwargs):
    if exam_type not in EXAM_TYPES:
        return JsonResponse({'success': False, 'error': 'Unknown examination timetable type.'}, status=404)
    if not is_public_founder_staff_request(request):
        return JsonResponse({'success': False, 'error': 'Founder access required.'}, status=403)

    try:
        with schema_context('public'):
            if request.method == 'GET':
                return JsonResponse({'success': True, 'data': exam_sources_metadata()[exam_type]})
            if request.method == 'POST':
                filename, contents = _validate_upload(request.FILES.get('file'))
                summary = _validate_workbook_for_upload(contents, exam_type)
                preview_only = str(request.POST.get('preview') or '').strip().lower() in {'1', 'true', 'yes'}
                if summary['status'] == 'RED':
                    codes = {issue.get('code') for issue in summary.get('issues', [])}
                    http_status = 400 if codes & {'WORKBOOK_PARSE_FAILED', 'UNSUPPORTED_LAYOUT'} else 422
                    return JsonResponse({
                        'success': False,
                        'error': summary['summary'],
                        'validation': summary,
                        'preserved': True,
                    }, status=http_status)
                if preview_only:
                    return JsonResponse({
                        'success': True,
                        'preview': True,
                        'validation': summary,
                        'data': exam_sources_metadata()[exam_type],
                    })
                confirm_amber = str(request.POST.get('confirm_amber') or '').strip().lower() in {'1', 'true', 'yes'}
                if summary['status'] == 'AMBER' and not confirm_amber:
                    return JsonResponse({
                        'success': False,
                        'error': summary['summary'],
                        'requires_confirmation': True,
                        'validation': summary,
                        'preserved': True,
                    }, status=409)
                _store_new_source_file(
                    exam_type, filename, contents, request.user.id,
                    expected_sha256=summary.get('sha256'),
                )
                return JsonResponse({
                    'success': True,
                    'data': exam_sources_metadata()[exam_type],
                    'validation': summary,
                })
            _delete_source(exam_type)
            return JsonResponse({'success': True, 'data': exam_sources_metadata()[exam_type]})
    except ExamTimetableError as exc:
        status = 413 if '25 MB' in str(exc) else 400
        return JsonResponse({'success': False, 'error': str(exc)}, status=status)
    except DatabaseError:
        logger.exception('Examination timetable source update failed for type=%s', exam_type)
        return JsonResponse({'success': False, 'error': 'The examination timetable source could not be updated.'}, status=503)
    except Exception:
        logger.exception('Examination timetable storage failed for type=%s', exam_type)
        return JsonResponse({'success': False, 'error': 'The examination timetable source could not be updated.'}, status=503)


def _safe_download_name(cohort, exam_type, version):
    parts = [normalize_cohort(cohort).replace(' ', '_'), exam_type.upper(), f'v{version}']
    stem = re.sub(r'[^A-Za-z0-9_-]+', '_', '_'.join(parts)).strip('_')[:120] or f'{exam_type.upper()}_TIMETABLE'
    return f'{stem}.pdf'


_EXAM_CLIENT_REQUEST_ID_RE = re.compile(
    r'^UNI-EXAM-CLIENT-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
)


def _exam_pdf_request_context(request, exam_type):
    existing = getattr(request, '_exam_pdf_diagnostic_context', None)
    if existing is not None:
        existing['exam_type'] = exam_type
        try:
            existing['tenant_schema'] = getattr(getattr(request, 'tenant', None), 'schema_name', None)
        except Exception:
            pass
        return existing
    try:
        supplied = str(request.headers.get('X-Client-Request-ID', '') or '').strip()
    except Exception:
        supplied = ''
    client_request_id = supplied if _EXAM_CLIENT_REQUEST_ID_RE.fullmatch(supplied) else None
    try:
        tenant_schema = getattr(getattr(request, 'tenant', None), 'schema_name', None)
    except Exception:
        tenant_schema = None
    return {
        'request_id': f'EXAM-PDF-{uuid4()}',
        'client_request_id': client_request_id,
        'stage': 'EXAM_PDF_REQUEST_RECEIVED',
        'tenant_schema': tenant_schema,
        'exam_type': exam_type,
        'source_id': None,
        'source_version': None,
        'started_at': time.monotonic(),
    }


def _exam_pdf_log_event(context, event, *, status='-', exception=None):
    component = {
        'EXAM_PDF_REQUEST_RECEIVED': 'django_request',
        'EXAM_PDF_TENANT_RESOLUTION': 'django_tenants',
        'EXAM_PDF_TENANT_STATE': 'postgres',
        'EXAM_PDF_COHORT_VALIDATION': 'tenant_timetable_state',
        'EXAM_PDF_SCHEMA_SWITCH': 'django_tenants',
        'EXAM_PDF_SOURCE_LOOKUP': 'postgres',
        'EXAM_PDF_STORAGE_OPEN': 'cloudinary_storage',
        'EXAM_PDF_WORKBOOK_READ': 'cloudinary_storage',
        'EXAM_PDF_WORKBOOK_VALIDATION': 'openpyxl',
        'EXAM_PDF_WORKSHEET_SCAN': 'exam_workbook_parser',
        'EXAM_PDF_COURSE_MATCHING': 'exam_workbook_parser',
        'EXAM_PDF_EXAM_EXTRACTION': 'exam_workbook_parser',
        'EXAM_PDF_RENDERING': 'reportlab',
        'EXAM_PDF_CACHE': 'django_cache',
        'EXAM_PDF_RESPONSE': 'django_http',
    }.get(context['stage'], 'exam_pdf_api')
    fields = {
        'request_id': context['request_id'],
        'client_request_id': context['client_request_id'] or '-',
        'stage': context['stage'],
        'component': component,
        'error_code': context.get('error_code') or '-',
        'tenant_schema': context['tenant_schema'] or '-',
        'exam_type': context['exam_type'],
        'source_id': context['source_id'] if context['source_id'] is not None else '-',
        'source_version': context['source_version'] if context['source_version'] is not None else '-',
        'selected_cohort': context.get('selected_cohort') or '-',
        'cache_status': context.get('cache_status') or '-',
        'elapsed_ms': max(0, int((time.monotonic() - context['started_at']) * 1000)),
        'http_status': status,
        'exception_type': type(exception).__name__ if exception else '-',
    }
    message = f'{event} ' + ' '.join(f'{key}={value}' for key, value in fields.items())
    extra = {f'exam_pdf_{key}': value for key, value in fields.items()}
    if exception:
        frames = traceback.extract_tb(exception.__traceback__)
        safe_traceback = ['Traceback (most recent call last):']
        safe_traceback.extend(
            f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
            for frame in frames
        )
        safe_traceback.append(f'{type(exception).__name__} (exception message redacted)')
        pdf_logger.error('%s\n%s', message, '\n'.join(safe_traceback), extra=extra)
    elif event == 'EXAM_PDF_FAILURE':
        pdf_logger.error(message, extra=extra)
    elif event.endswith('_FAILURE'):
        pdf_logger.warning(message, extra=extra)
    else:
        pdf_logger.info(message, extra=extra)


def _exam_pdf_set_stage(context, stage):
    context['stage'] = stage
    _exam_pdf_log_event(context, 'EXAM_PDF_STAGE')


def _exam_pdf_diagnostic_response(request, context, error_code, message, status, exception=None):
    context['error_code'] = error_code
    _exam_pdf_log_event(context, 'EXAM_PDF_FAILURE', status=status, exception=exception)
    diagnostic = {
        'code': error_code,
        'message': message,
        'request_id': context['request_id'],
        'client_request_id': context['client_request_id'],
        'stage': context['stage'],
    }
    response = JsonResponse({
        'success': False,
        'error': message,  # Retain the existing string shape for older clients.
        'error_code': error_code,
        'error_id': context['request_id'],  # Backward-compatible diagnostic alias.
        'request_id': context['request_id'],
        'client_request_id': context['client_request_id'],
        'stage': context['stage'],
        'diagnostic': diagnostic,
    }, status=status)
    response['X-Exam-PDF-Request-ID'] = context['request_id']
    response['X-Error-ID'] = context['request_id']
    if context['client_request_id']:
        response['X-Client-Request-ID'] = context['client_request_id']
    response['Cache-Control'] = 'private, no-store'
    return response


def _exam_pdf_cache_key(tenant, schema_name, cohort, exam_type, source):
    """Build a tenant, cohort, type, and source-version isolated cache key."""
    identity = '\x1f'.join(str(value or '') for value in (
        schema_name,
        getattr(tenant, 'pk', None),
        _cohort_identity(cohort),
        exam_type,
        getattr(source, 'pk', None),
        getattr(source, 'version', None),
        getattr(getattr(source, 'file', None), 'name', None),
    ))
    return 'exam-pdf:v2:' + hashlib.sha256(identity.encode('utf-8')).hexdigest()


def exam_pdf_unhandled_server_error(request):
    """Return a correlated JSON fallback; the exception signal logs the original error."""
    match = re.search(r'/api/timetable/exam-pdf/(test1|test2|ue|supplementary)/', request.path or '')
    context = _exam_pdf_request_context(request, match.group(1) if match else 'unknown')
    return _exam_pdf_diagnostic_response(
        request, context, 'UNHANDLED_EXAM_PDF_SERVER_ERROR',
        'The examination timetable could not be generated. Share the request ID with support.', 500,
    )


@require_http_methods(['GET'])
def api_tenant_exam_timetable_pdf(request, exam_type, *args, **kwargs):
    context = _exam_pdf_request_context(request, exam_type)
    _exam_pdf_log_event(context, 'EXAM_PDF_REQUEST_RECEIVED')
    if exam_type not in EXAM_TYPES:
        return _exam_pdf_diagnostic_response(
            request, context, 'EXAM_PDF_INVALID_TYPE', 'Unknown examination timetable type.', 404,
        )

    _exam_pdf_set_stage(context, 'EXAM_PDF_TENANT_RESOLUTION')
    try:
        tenant = getattr(request, 'tenant', None)
        schema_name = getattr(tenant, 'schema_name', None)
    except Exception as exc:
        return _exam_pdf_diagnostic_response(
            request, context, 'EXAM_PDF_TENANT_RESOLUTION_FAILED',
            'The tenant timetable could not be resolved.', 500, exc,
        )
    context['tenant_schema'] = schema_name
    if not schema_name or schema_name in {'public', ''}:
        return _exam_pdf_diagnostic_response(
            request, context, 'EXAM_PDF_TENANT_REQUIRED', 'A tenant timetable is required.', 400,
        )

    try:
        _exam_pdf_set_stage(context, 'EXAM_PDF_TENANT_STATE')
        with schema_context(schema_name):
            tenant_state = TenantTimetableState.objects.filter(pk=1).values('state').first()
        state = tenant_state.get('state') if tenant_state else None

        _exam_pdf_set_stage(context, 'EXAM_PDF_COHORT_VALIDATION')
        cohort = state.get('cohort') if isinstance(state, dict) else None
        if not isinstance(cohort, str) or not normalize_cohort(cohort):
            return _exam_pdf_diagnostic_response(
                request, context, 'EXAM_PDF_COHORT_MISSING',
                'This tenant has not saved a timetable cohort.', 400,
            )
        context['selected_cohort'] = _cohort_identity(cohort)

        _exam_pdf_set_stage(context, 'EXAM_PDF_SCHEMA_SWITCH')
        _exam_pdf_set_stage(context, 'EXAM_PDF_SOURCE_LOOKUP')
        with schema_context('public'):
            source = FounderExamTimetableSource.objects.filter(type=exam_type).first()
            if not source or not source.file:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_SOURCE_MISSING',
                    f'No {EXAM_LABELS[exam_type]} timetable has been uploaded.', 404,
                )
            context['source_id'] = getattr(source, 'pk', None)
            context['source_version'] = getattr(source, 'version', None)
            cache_key = _exam_pdf_cache_key(tenant, schema_name, cohort, exam_type, source)
            _exam_pdf_set_stage(context, 'EXAM_PDF_CACHE')
            try:
                cached_pdf = cache.get(cache_key)
                if cached_pdf and (not isinstance(cached_pdf, bytes) or not cached_pdf.startswith(b'%PDF-')):
                    _exam_pdf_log_event(context, 'EXAM_PDF_CACHE_FAILURE', status='fallback')
                    cached_pdf = None
            except Exception as exc:
                _exam_pdf_log_event(context, 'EXAM_PDF_CACHE_FAILURE', exception=exc)
                cached_pdf = None

            context['cache_status'] = 'hit' if cached_pdf else 'miss'
            _exam_pdf_log_event(context, 'EXAM_PDF_CACHE_RESULT')
            workbook_bytes = None
            if not cached_pdf:
                try:
                    _exam_pdf_set_stage(context, 'EXAM_PDF_STORAGE_OPEN')
                    stored_file = source.file.open('rb')
                except Exception as exc:
                    return _exam_pdf_diagnostic_response(
                        request, context, 'EXAM_PDF_STORAGE_UNAVAILABLE',
                        'The examination timetable file is temporarily unavailable.', 503, exc,
                    )
                try:
                    _exam_pdf_set_stage(context, 'EXAM_PDF_WORKBOOK_READ')
                    with stored_file as workbook_file:
                        workbook_bytes = workbook_file.read(MAX_UPLOAD_BYTES + 1)
                except Exception as exc:
                    return _exam_pdf_diagnostic_response(
                        request, context, 'EXAM_PDF_WORKBOOK_READ_FAILED',
                        'The examination timetable file could not be read.', 503, exc,
                    )

        if cached_pdf:
            pdf_bytes = cached_pdf
        else:
            _exam_pdf_set_stage(context, 'EXAM_PDF_WORKBOOK_VALIDATION')
            if not isinstance(workbook_bytes, bytes):
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_WORKBOOK_INVALID_BYTES',
                    'The examination timetable file could not be validated.', 422,
                )
            if len(workbook_bytes) > MAX_UPLOAD_BYTES:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_WORKBOOK_TOO_LARGE',
                    'The examination timetable file is too large to process.', 422,
                )
            try:
                timetable = extract_exam_timetable(
                    workbook_bytes, cohort,
                    diagnostic_callback=lambda stage: _exam_pdf_set_stage(context, stage),
                )
                if isinstance(timetable, ExamGrid):
                    _exam_pdf_set_stage(context, 'EXAM_PDF_RENDERING')
                    pdf_bytes = build_exam_grid_pdf(timetable, exam_type, context['source_version'])
                else:
                    _exam_pdf_set_stage(context, 'EXAM_PDF_RENDERING')
                    pdf_bytes = build_exam_pdf(timetable, cohort, exam_type, context['source_version'])
            except ExamCohortNotFound as exc:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_COHORT_NOT_FOUND', str(exc), 404,
                )
            except ExamCohortAmbiguous as exc:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_COHORT_AMBIGUOUS', str(exc), 409,
                )
            except ExamTimetableError as exc:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_WORKBOOK_INVALID', str(exc), 422,
                )
            except Exception as exc:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_GENERATION_FAILED',
                    'The examination timetable could not be generated.', 500, exc,
                )
            if not isinstance(pdf_bytes, bytes) or not pdf_bytes.startswith(b'%PDF-'):
                exc = ValueError('PDF output signature validation failed.')
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_INVALID_OUTPUT',
                    'The examination timetable could not be generated.', 500, exc,
                )
            try:
                integrity_issues = list(validate_rendered_exam_pdf(timetable, pdf_bytes, cohort=cohort))
                if isinstance(timetable, ExamGrid):
                    integrity_issues.extend(
                        validate_grid_against_source(
                            workbook_bytes, timetable, cohort=timetable.cohort,
                        )['issues']
                    )
            except Exception as exc:
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_INTEGRITY_CHECK_FAILED',
                    'The examination timetable could not be verified.', 500, exc,
                )
            integrity_errors = [
                issue for issue in integrity_issues if issue.get('severity') == 'error'
            ]
            if integrity_errors:
                _exam_pdf_log_event(
                    context, 'EXAM_PDF_INTEGRITY_FAILURE', status=500,
                )
                return _exam_pdf_diagnostic_response(
                    request, context, 'EXAM_PDF_INTEGRITY_FAILED',
                    'The examination timetable failed its completeness check and was not returned.', 500,
                )
            _exam_pdf_set_stage(context, 'EXAM_PDF_CACHE')
            try:
                cache.set(cache_key, pdf_bytes, timeout=300)
            except Exception as exc:
                _exam_pdf_log_event(context, 'EXAM_PDF_CACHE_FAILURE', exception=exc)

        _exam_pdf_set_stage(context, 'EXAM_PDF_RESPONSE')
        response = _pdf_download_response(
            pdf_bytes,
            _safe_download_name(cohort, exam_type, context['source_version']),
            headers={
                'X-Exam-Source-Version': str(context['source_version']),
                'X-Exam-PDF-Request-ID': context['request_id'],
                'X-Error-ID': context['request_id'],
                **({'X-Client-Request-ID': context['client_request_id']} if context['client_request_id'] else {}),
            },
        )
        _exam_pdf_log_event(context, 'EXAM_PDF_RESPONSE', status=200)
        return response
    except DatabaseError as exc:
        return _exam_pdf_diagnostic_response(
            request, context, 'EXAM_PDF_DATABASE_UNAVAILABLE',
            'The examination timetable is temporarily unavailable.', 503, exc,
        )
    except Exception as exc:
        return _exam_pdf_diagnostic_response(
            request, context, 'EXAM_PDF_GENERATION_FAILED',
            'The examination timetable could not be generated.', 500, exc,
        )


def _pdf_download_response(pdf_bytes, filename, *, cache_control='private, no-store', headers=None):
    """Construct a consistent PDF attachment response for generated exam documents."""
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = cache_control
    for name, value in (headers or {}).items():
        response[name] = value
    return response
