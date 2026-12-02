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
    inspect_exam_workbook,
    normalize_cohort,
)


logger = logging.getLogger(__name__)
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
def api_demo_exam_timetable_pdf(request, exam_type):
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
    inspect_exam_workbook(contents)
    return filename, contents


def _store_new_source_file(source_type, filename, contents, uploaded_by_id):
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
            source.file.name = stored_name
            source.original_filename = filename[:255]
            source.version += 1
            source.uploaded_by_id = uploaded_by_id
            source.uploaded_at = timezone.now()
            source.save(update_fields=('file', 'original_filename', 'version', 'uploaded_by_id', 'uploaded_at'))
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
def api_founder_exam_timetable_source(request, exam_type):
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
                _store_new_source_file(exam_type, filename, contents, request.user.id)
                return JsonResponse({'success': True, 'data': exam_sources_metadata()[exam_type]})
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


_EXAM_CLIENT_REQUEST_ID_RE = re.compile(r'[A-Za-z0-9._:-]{1,100}')


def _exam_pdf_request_context(request, exam_type):
    existing = getattr(request, '_exam_pdf_diagnostic_context', None)
    if existing is not None:
        existing['exam_type'] = exam_type
        existing['tenant_schema'] = getattr(getattr(request, 'tenant', None), 'schema_name', None)
        return existing
    supplied = str(request.headers.get('X-Client-Request-ID', '') or '').strip()
    return {
        'error_id': f'UNI-EXAM-{timezone.now():%Y%m%d}-{uuid4().hex.upper()}',
        'client_request_id': supplied if _EXAM_CLIENT_REQUEST_ID_RE.fullmatch(supplied) else None,
        'operation': 'request_middleware',
        'exam_type': exam_type,
        'tenant_schema': getattr(getattr(request, 'tenant', None), 'schema_name', None),
    }


def _exam_pdf_set_operation(request, operation):
    context = _exam_pdf_request_context(request, 'unknown')
    context['operation'] = operation


def _log_exam_pdf_exception(message, context, exception):
    frames = traceback.extract_tb(exception.__traceback__)
    safe_traceback = ['Traceback (most recent call last):']
    safe_traceback.extend(
        f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
        for frame in frames
    )
    safe_traceback.append(f'{type(exception).__name__} (exception message redacted)')
    logger.error('%s: %s\n%s', message, context, '\n'.join(safe_traceback))


def _exam_pdf_diagnostic_response(request, *, schema_name, exam_type, operation,
                                  message, status, exception=None, source_version=None):
    """Return a safe, correlated JSON error and retain the traceback in server logs."""
    request_context = _exam_pdf_request_context(request, exam_type)
    error_id = request_context['error_id']
    client_request_id = request_context['client_request_id']
    request_context.update(operation=operation, tenant_schema=schema_name, source_version=source_version)
    context = {
        'error_id': error_id,
        'client_request_id': client_request_id,
        'operation': operation,
        'tenant_schema': schema_name,
        'exam_type': exam_type,
        'source_version': source_version,
        'exception_type': type(exception).__name__ if exception else None,
    }
    if exception:
        _log_exam_pdf_exception('Examination PDF request failed', context, exception)
    else:
        logger.warning('Examination PDF request failed: %s', context)
    response = JsonResponse({
        'success': False,
        'error': message,
        'error_id': error_id,
        'error_code': 'EXAM_PDF_REQUEST_FAILED',
        'operation': operation,
        'client_request_id': client_request_id,
    }, status=status)
    response['X-Error-ID'] = error_id
    if client_request_id:
        response['X-Client-Request-ID'] = client_request_id
    response['Cache-Control'] = 'private, no-store'
    return response


def _exam_pdf_cache_key(tenant, schema_name, cohort, exam_type, source):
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
    match = re.search(r'/api/timetable/exam-pdf/(test1|test2|ue|supplementary)/', request.path or '')
    context = _exam_pdf_request_context(request, match.group(1) if match else 'unknown')
    return _exam_pdf_diagnostic_response(
        request, schema_name=None, exam_type=context['exam_type'],
        operation=context['operation'],
        message='The examination timetable could not be generated. Share the error ID with support.',
        status=500,
    )


@require_http_methods(['GET'])
def api_tenant_exam_timetable_pdf(request, exam_type):
    _exam_pdf_request_context(request, exam_type)
    started_at = time.monotonic()
    if exam_type not in EXAM_TYPES:
        return JsonResponse({'success': False, 'error': 'Unknown examination timetable type.'}, status=404)
    tenant = getattr(request, 'tenant', None)
    schema_name = getattr(tenant, 'schema_name', None)
    if not schema_name or schema_name in {'public', ''}:
        return JsonResponse({'success': False, 'error': 'A tenant timetable is required.'}, status=400)

    operation = 'tenant_timetable_state'
    _exam_pdf_set_operation(request, operation)
    version = None
    try:
        with schema_context(schema_name):
            tenant_state = TenantTimetableState.objects.filter(pk=1).values('state').first()
        state = tenant_state.get('state') if tenant_state else None
        cohort = state.get('cohort') if isinstance(state, dict) else None
        if not isinstance(cohort, str) or not normalize_cohort(cohort):
            return JsonResponse({'success': False, 'error': 'This tenant has not saved a timetable cohort.'}, status=400)

        operation = 'public_exam_source_lookup'
        _exam_pdf_set_operation(request, operation)
        with schema_context('public'):
            source = FounderExamTimetableSource.objects.filter(type=exam_type).first()
            if not source or not source.file:
                return JsonResponse({'success': False, 'error': f'No {EXAM_LABELS[exam_type]} timetable has been uploaded.'}, status=404)
            version = source.version
            source_id = getattr(source, 'pk', None)
            cache_key = _exam_pdf_cache_key(tenant, schema_name, cohort, exam_type, source)
            operation = 'pdf_cache_lookup'
            _exam_pdf_set_operation(request, operation)
            try:
                cached_pdf = cache.get(cache_key)
                if cached_pdf and (not isinstance(cached_pdf, bytes) or not cached_pdf.startswith(b'%PDF-')):
                    logger.warning('Discarded invalid cached exam PDF source_id=%s type=%s', source_id, exam_type)
                    cached_pdf = None
            except Exception:
                logger.warning(
                    'Exam PDF cache lookup failed type=%s version=%s tenant_schema=%s',
                    exam_type, version, schema_name, exc_info=True,
                )
                cached_pdf = None
            cache_status = 'hit' if cached_pdf else 'miss'
            logger.info(
                'exam_pdf_cache error_id=%s tenant_schema=%s exam_type=%s source_id=%s '
                'source_version=%s cohort=%s cache_status=%s elapsed_ms=%s',
                _exam_pdf_request_context(request, exam_type)['error_id'], schema_name,
                exam_type, source_id, version, _cohort_identity(cohort), cache_status,
                max(0, int((time.monotonic() - started_at) * 1000)),
            )
            workbook_bytes = None
            if not cached_pdf:
                try:
                    operation = 'private_workbook_read'
                    _exam_pdf_set_operation(request, operation)
                    with source.file.open('rb') as stored_file:
                        workbook_bytes = stored_file.read(MAX_UPLOAD_BYTES + 1)
                except Exception as exc:
                    return _exam_pdf_diagnostic_response(
                        request, schema_name=schema_name, exam_type=exam_type,
                        operation=operation, message='The examination timetable file is unavailable.',
                        status=503, exception=exc, source_version=version,
                    )

        if cached_pdf:
            pdf_bytes = cached_pdf
        else:
            if not isinstance(workbook_bytes, bytes):
                return JsonResponse({'success': False, 'error': 'The examination timetable file could not be validated.'}, status=422)
            if len(workbook_bytes) > MAX_UPLOAD_BYTES:
                return JsonResponse({'success': False, 'error': 'The examination timetable file is too large to process.'}, status=422)
            try:
                operation = 'workbook_parse_and_pdf_render'
                _exam_pdf_set_operation(request, operation)
                timetable = extract_exam_timetable(workbook_bytes, cohort)
                if isinstance(timetable, ExamGrid):
                    pdf_bytes = build_exam_grid_pdf(timetable, exam_type, version)
                else:
                    pdf_bytes = build_exam_pdf(timetable, cohort, exam_type, version)
            except ExamCohortNotFound as exc:
                return JsonResponse({'success': False, 'error': str(exc)}, status=404)
            except ExamCohortAmbiguous as exc:
                logger.warning('Ambiguous exam cohort match type=%s cohort=%r: %s', exam_type, cohort, exc)
                return JsonResponse({'success': False, 'error': str(exc)}, status=409)
            except ExamTimetableError as exc:
                return JsonResponse({'success': False, 'error': str(exc)}, status=422)
            except Exception as exc:
                return _exam_pdf_diagnostic_response(
                    request, schema_name=schema_name, exam_type=exam_type,
                    operation=operation,
                    message='The examination timetable could not be processed.',
                    status=500, exception=exc, source_version=version,
                )
            try:
                cache.set(cache_key, pdf_bytes, timeout=300)
            except Exception:
                logger.warning(
                    'Could not cache generated exam PDF type=%s version=%s tenant_schema=%s',
                    exam_type, version, schema_name, exc_info=True,
                )
        response = _pdf_download_response(
            pdf_bytes,
            _safe_download_name(cohort, exam_type, version),
            headers={
                'X-Exam-Source-Version': str(version),
                'X-Error-ID': _exam_pdf_request_context(request, exam_type)['error_id'],
            },
        )
        context = _exam_pdf_request_context(request, exam_type)
        context.update(
            operation='pdf_response', tenant_schema=schema_name,
            source_id=source_id, source_version=version,
            cohort=_cohort_identity(cohort), cache_status=cache_status,
            elapsed_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            http_status=200,
        )
        logger.info('exam_pdf_complete %s', context)
        return response
    except DatabaseError as exc:
        return _exam_pdf_diagnostic_response(
            request, schema_name=schema_name, exam_type=exam_type,
            operation=operation, message='The examination timetable is temporarily unavailable.',
            status=503, exception=exc, source_version=version,
        )
    except Exception as exc:
        return _exam_pdf_diagnostic_response(
            request, schema_name=schema_name, exam_type=exam_type,
            operation=operation, message='The examination timetable could not be downloaded.',
            status=500, exception=exc, source_version=version,
        )


def _pdf_download_response(pdf_bytes, filename, *, cache_control='private, no-store', headers=None):
    """Build the standard attachment response for generated examination PDFs."""
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = cache_control
    for name, value in (headers or {}).items():
        response[name] = value
    return response
