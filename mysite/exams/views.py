import logging
import json
import re
from pathlib import Path
import time as monotonic_time
from uuid import uuid4

from django.core.cache import cache
from django.core.exceptions import RequestDataTooBig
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
    ExamCourseAmbiguous,
    ExamCourseNotFound,
    ExamGrid,
    ExamGridCell,
    ExamGridDay,
    ExamTimetableError,
    build_exam_grid_pdf,
    build_exam_pdf,
    exam_sources_metadata,
    extract_exam_timetable,
    inspect_exam_workbook,
    match_exam_timetable_courses,
    normalize_cohort,
    _cohort_identity,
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
        return _exam_error_response(
            'Only the Test 01 demo preview is available.',
            'EXAM_DEMO_SOURCE_NOT_FOUND', 'demo_source_lookup', 404,
        )
    try:
        pdf_bytes = build_exam_grid_pdf(_demo_test1_timetable(), 'test1', 'SAMPLE PREVIEW')
    except Exception:
        error_id = _new_exam_error_id()
        logger.exception('Could not render the public Test 01 sample PDF error_id=%s', error_id)
        return _exam_error_response(
            'The Test 01 sample PDF is temporarily unavailable.',
            'EXAM_DEMO_PDF_GENERATION_FAILED', 'pdf_generation', 503,
            error_id=error_id,
        )
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="DEMO_TEST01_BAE65_SAMPLE.pdf"'
    response['Cache-Control'] = 'public, max-age=3600'
    return response


def _delete_storage_file(storage, name):
    if not name:
        return
    try:
        storage.delete(name)
    except Exception:
        logger.exception('Failed to remove a superseded examination workbook from storage')


def _validate_upload(upload, metrics=None):
    if not upload:
        raise ExamTimetableError('Choose an .xlsx examination timetable.')
    filename = Path((upload.name or '').replace('\\', '/')).name
    if Path(filename).suffix.lower() != '.xlsx':
        raise ExamTimetableError('Only .xlsx workbooks are supported. Legacy .xls files are not supported.')
    if upload.size > MAX_UPLOAD_BYTES:
        raise ExamTimetableError('Examination workbooks must be 25 MB or smaller.')
    read_started = monotonic_time.perf_counter()
    contents = upload.read(MAX_UPLOAD_BYTES + 1)
    if metrics is not None:
        metrics['bytes_read_ms'] = round((monotonic_time.perf_counter() - read_started) * 1000, 2)
        metrics['upload_size_bytes'] = len(contents)
    if len(contents) > MAX_UPLOAD_BYTES:
        raise ExamTimetableError('Examination workbooks must be 25 MB or smaller.')
    if not contents.startswith(b'PK\x03\x04'):
        raise ExamTimetableError('The uploaded file is not a valid .xlsx workbook.')
    inspection_started = monotonic_time.perf_counter()
    try:
        inspection = inspect_exam_workbook(contents, metrics)
    finally:
        if metrics is not None:
            metrics['workbook_processing_ms'] = round((monotonic_time.perf_counter() - inspection_started) * 1000, 2)
    return filename, contents, inspection


def _store_new_source_file(source_type, filename, contents, uploaded_by_id, metrics=None):
    field = FounderExamTimetableSource._meta.get_field('file')
    storage = field.storage
    path = f'system/exam_timetables/{source_type}-{uuid4().hex}.xlsx'
    storage_started = monotonic_time.perf_counter()
    try:
        stored_name = storage.save(path, ContentFile(contents))
    finally:
        if metrics is not None:
            metrics['storage_upload_ms'] = round((monotonic_time.perf_counter() - storage_started) * 1000, 2)
    old_name = None
    try:
        database_started = monotonic_time.perf_counter()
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
        finally:
            if metrics is not None:
                metrics['database_update_ms'] = round((monotonic_time.perf_counter() - database_started) * 1000, 2)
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


def _new_exam_error_id():
    return f'UNI-EXAM-{uuid4().hex.upper()}'


def _exam_error_response(message, error_code, stage, status, *, error_id=None, details=None):
    error_id = error_id or _new_exam_error_id()
    payload = {
        'success': False,
        'error': message,
        'error_id': error_id,
        'error_code': error_code,
        'stage': stage,
    }
    if details:
        payload['details'] = details
    response = JsonResponse(payload, status=status)
    response['X-Error-ID'] = error_id
    logger.warning('exam_request_error %s', json.dumps({
        'error_id': error_id,
        'error_code': error_code,
        'stage': stage,
        'http_status': status,
    }, sort_keys=True))
    return response


def _upload_error_info(error):
    message = str(error)
    if 'Choose an .xlsx' in message:
        return 'EXAM_FILE_MISSING', 'upload_validation', 400
    if '25 MB' in message:
        return 'EXAM_FILE_TOO_LARGE', 'upload_validation', 413
    if 'expanded workbook' in message.lower():
        return 'EXAM_EXPANDED_WORKBOOK_TOO_LARGE', 'zip_validation', 413
    if 'Only .xlsx' in message:
        return 'EXAM_UNSUPPORTED_FILE_TYPE', 'file_validation', 400
    if 'valid .xlsx' in message or 'damaged or unsupported' in message:
        return 'EXAM_INVALID_XLSX', 'zip_validation', 400
    if 'worksheet' in message.lower() or 'supported examination table' in message:
        return 'EXAM_UNSUPPORTED_WORKBOOK_STRUCTURE', 'workbook_inspection', 400
    if 'cohort' in message.lower():
        return 'EXAM_COHORT_INFORMATION_MISSING', 'cohort_validation', 400
    return 'EXAM_WORKBOOK_VALIDATION_FAILED', 'workbook_inspection', 400


def _log_exam_upload(metrics, *, error_id, source_type, outcome):
    event = {
        'event': 'exam_timetable_upload',
        'error_id': error_id,
        'source_type': source_type,
        'outcome': outcome,
        **metrics,
    }
    logger.info('exam_timetable_upload %s', json.dumps(event, sort_keys=True))


@require_http_methods(['GET', 'POST', 'DELETE'])
def api_founder_exam_timetable_source(request, exam_type, *args, **kwargs):
    request_started = monotonic_time.perf_counter()
    error_id = _new_exam_error_id()
    metrics = {
        'request_content_length_bytes': int(request.META.get('CONTENT_LENGTH') or 0),
        'request_receive_ms': None,
    }
    if exam_type not in EXAM_TYPES:
        return _exam_error_response('Unknown examination timetable type.', 'EXAM_SOURCE_TYPE_UNKNOWN', 'request_validation', 404, error_id=error_id)
    if not is_public_founder_staff_request(request):
        return _exam_error_response('Founder access required.', 'EXAM_FOUNDER_ACCESS_REQUIRED', 'authorization', 403, error_id=error_id)

    try:
        with schema_context('public'):
            if request.method == 'GET':
                return JsonResponse({'success': True, 'data': exam_sources_metadata()[exam_type]})
            if request.method == 'POST':
                metrics['source_type'] = exam_type
                receive_started = monotonic_time.perf_counter()
                upload = request.FILES.get('file')
                metrics['request_receive_ms'] = round((monotonic_time.perf_counter() - receive_started) * 1000, 2)
                metrics['upload_size_bytes'] = getattr(upload, 'size', 0)
                filename, contents, inspection = _validate_upload(upload, metrics)
                metrics['worksheet_count'] = inspection.get('worksheet_count', 0)
                metrics['workbook_format'] = inspection.get('workbook_format', 'unknown')
                _store_new_source_file(exam_type, filename, contents, request.user.id, metrics)
                response_data = exam_sources_metadata()[exam_type]
                metrics['total_request_ms'] = round((monotonic_time.perf_counter() - request_started) * 1000, 2)
                metrics['request_processing_ms'] = metrics['total_request_ms']
                _log_exam_upload(metrics, error_id=error_id, source_type=exam_type, outcome='success')
                return JsonResponse({'success': True, 'data': response_data})
            _delete_source(exam_type)
            return JsonResponse({'success': True, 'data': exam_sources_metadata()[exam_type]})
    except ExamTimetableError as exc:
        code, stage, status = _upload_error_info(exc)
        metrics['total_request_ms'] = round((monotonic_time.perf_counter() - request_started) * 1000, 2)
        _log_exam_upload(metrics, error_id=error_id, source_type=exam_type, outcome=code)
        logger.warning('Examination upload rejected error_id=%s type=%s stage=%s message=%s', error_id, exam_type, stage, exc)
        return _exam_error_response(str(exc), code, stage, status, error_id=error_id, details=str(exc))
    except RequestDataTooBig:
        metrics['total_request_ms'] = round((monotonic_time.perf_counter() - request_started) * 1000, 2)
        _log_exam_upload(metrics, error_id=error_id, source_type=exam_type, outcome='request_too_large')
        return _exam_error_response('Examination workbooks must be 25 MB or smaller.', 'EXAM_FILE_TOO_LARGE', 'request_receive', 413, error_id=error_id)
    except DatabaseError:
        metrics['total_request_ms'] = round((monotonic_time.perf_counter() - request_started) * 1000, 2)
        stage = 'database_read' if request.method == 'GET' else 'database_update'
        code = 'EXAM_DATABASE_READ_FAILED' if request.method == 'GET' else 'EXAM_DATABASE_UPDATE_FAILED'
        message = 'The examination timetable source could not be loaded.' if request.method == 'GET' else 'The examination timetable source could not be saved. The existing source remains available.'
        _log_exam_upload(metrics, error_id=error_id, source_type=exam_type, outcome=code)
        logger.exception('Examination timetable database operation failed error_id=%s type=%s stage=%s', error_id, exam_type, stage)
        return _exam_error_response(message, code, stage, 503, error_id=error_id)
    except Exception:
        metrics['total_request_ms'] = round((monotonic_time.perf_counter() - request_started) * 1000, 2)
        _log_exam_upload(metrics, error_id=error_id, source_type=exam_type, outcome='unexpected_failure')
        logger.exception('Unexpected examination timetable upload failure error_id=%s type=%s', error_id, exam_type)
        return _exam_error_response('The examination timetable source could not be updated.', 'EXAM_STORAGE_UPDATE_FAILED', 'storage_or_database_update', 503, error_id=error_id)


def _safe_download_name(cohort, exam_type, version):
    parts = [normalize_cohort(cohort).replace(' ', '_'), exam_type.upper(), f'v{version}']
    stem = re.sub(r'[^A-Za-z0-9_-]+', '_', '_'.join(parts)).strip('_')[:120] or f'{exam_type.upper()}_TIMETABLE'
    return f'{stem}.pdf'


@require_http_methods(['GET'])
def api_tenant_exam_timetable_pdf(request, exam_type):
    request_started = monotonic_time.perf_counter()
    timings = {}
    error_id = _new_exam_error_id()
    if exam_type not in EXAM_TYPES:
        return _exam_error_response('Unknown examination timetable type.', 'EXAM_SOURCE_TYPE_UNKNOWN', 'request_validation', 404, error_id=error_id)
    tenant = getattr(request, 'tenant', None)
    schema_name = getattr(tenant, 'schema_name', None)
    if not schema_name or schema_name in {'public', ''}:
        return _exam_error_response('A tenant timetable is required.', 'EXAM_TENANT_REQUIRED', 'tenant_resolution', 400, error_id=error_id)

    try:
        state_started = monotonic_time.perf_counter()
        with schema_context(schema_name):
            tenant_state = TenantTimetableState.objects.filter(pk=1).values('state').first()
        timings['tenant_state_lookup_ms'] = round((monotonic_time.perf_counter() - state_started) * 1000, 2)
        state = tenant_state.get('state') if tenant_state else None
        cohort = state.get('cohort') if isinstance(state, dict) else None
        if not isinstance(cohort, str) or not normalize_cohort(cohort):
            return _exam_error_response('This tenant has not saved a timetable cohort.', 'EXAM_COHORT_NOT_CONFIGURED', 'cohort_resolution', 400, error_id=error_id)

        with schema_context('public'):
            source = FounderExamTimetableSource.objects.filter(type=exam_type).first()
            if not source or not source.file:
                return _exam_error_response(f'No {EXAM_LABELS[exam_type]} timetable has been uploaded.', 'EXAM_SOURCE_NOT_FOUND', 'source_lookup', 404, error_id=error_id)
            version = source.version
            try:
                with source.file.open('rb') as stored_file:
                    workbook_bytes = stored_file.read(MAX_UPLOAD_BYTES + 1)
            except Exception:
                logger.exception('Could not read examination source error_id=%s type=%s version=%s', error_id, exam_type, version)
                return _exam_error_response('The examination timetable file is unavailable.', 'EXAM_SOURCE_READ_FAILED', 'storage_read', 503, error_id=error_id)

        catalogue_started = monotonic_time.perf_counter()
        try:
            from core.views import _read_owner_course_catalogue
            catalogue_source, catalogue_index = _read_owner_course_catalogue(request)
        except Exception:
            logger.exception(
                'Could not load authoritative class timetable catalogue error_id=%s tenant_schema=%s',
                error_id, schema_name,
            )
            return _exam_error_response(
                'The class timetable catalogue could not be loaded. Retry shortly or contact support.',
                'EXAM_CLASS_CATALOGUE_UNAVAILABLE', 'class_catalogue_lookup', 503,
                error_id=error_id,
            )
        timings['class_catalogue_lookup_ms'] = round((monotonic_time.perf_counter() - catalogue_started) * 1000, 2)
        if not catalogue_source or not isinstance(catalogue_index, dict):
            return _exam_error_response(
                'Configure and save the tenant class timetable before downloading examination timetables.',
                'EXAM_CLASS_TIMETABLE_REQUIRED', 'class_catalogue_lookup', 400,
                error_id=error_id,
            )
        catalogue_courses = [
            item for item in catalogue_index.get('courses', [])
            if isinstance(item, dict) and _cohort_identity(item.get('cohort')) == _cohort_identity(cohort)
        ]
        if not catalogue_courses:
            return _exam_error_response(
                f'The saved cohort {cohort} has no courses in the class timetable catalogue.',
                'EXAM_COHORT_NOT_IN_CLASS_CATALOGUE', 'class_catalogue_lookup', 422,
                error_id=error_id,
            )

        if len(workbook_bytes) > MAX_UPLOAD_BYTES:
            return _exam_error_response('The examination timetable file is too large to process.', 'EXAM_SOURCE_TOO_LARGE', 'storage_read', 422, error_id=error_id)
        catalogue_version = catalogue_source.get('version', 0)
        cache_key = (
            f'exam-pdf:{schema_name}:{exam_type}:{version}:'
            f'{catalogue_version}:{_cohort_identity(cohort)}'
        )
        cache_started = monotonic_time.perf_counter()
        try:
            cached_pdf = cache.get(cache_key)
        except Exception:
            cached_pdf = None
        timings['pdf_cache_lookup_ms'] = round((monotonic_time.perf_counter() - cache_started) * 1000, 2)
        if cached_pdf:
            pdf_bytes = cached_pdf
        else:
            try:
                extraction_started = monotonic_time.perf_counter()
                timetable = extract_exam_timetable(workbook_bytes, cohort)
                timings['exam_extraction_ms'] = round((monotonic_time.perf_counter() - extraction_started) * 1000, 2)
                matching_started = monotonic_time.perf_counter()
                timetable = match_exam_timetable_courses(timetable, catalogue_courses)
                timings['course_catalogue_matching_ms'] = round((monotonic_time.perf_counter() - matching_started) * 1000, 2)
                pdf_started = monotonic_time.perf_counter()
                if isinstance(timetable, ExamGrid):
                    pdf_bytes = build_exam_grid_pdf(timetable, exam_type, version)
                else:
                    pdf_bytes = build_exam_pdf(timetable, cohort, exam_type, version)
                timings['pdf_generation_ms'] = round((monotonic_time.perf_counter() - pdf_started) * 1000, 2)
            except ExamCohortNotFound as exc:
                logger.warning('Exam cohort unmatched error_id=%s type=%s cohort=%s', error_id, exam_type, cohort)
                return _exam_error_response(str(exc), 'EXAM_COHORT_NOT_FOUND', 'cohort_matching', 404, error_id=error_id, details=str(exc))
            except ExamCohortAmbiguous as exc:
                logger.warning('Ambiguous exam cohort match error_id=%s type=%s cohort=%s', error_id, exam_type, cohort)
                return _exam_error_response(str(exc), 'EXAM_COHORT_AMBIGUOUS', 'cohort_matching', 409, error_id=error_id, details=str(exc))
            except ExamCourseNotFound as exc:
                logger.warning('Exam course absent from class catalogue error_id=%s type=%s cohort=%s detail=%s', error_id, exam_type, cohort, exc)
                return _exam_error_response(str(exc), 'EXAM_COURSE_NOT_IN_CLASS_CATALOGUE', 'course_catalogue_matching', 422, error_id=error_id, details=str(exc))
            except ExamCourseAmbiguous as exc:
                logger.warning('Exam course ambiguous in class catalogue error_id=%s type=%s cohort=%s detail=%s', error_id, exam_type, cohort, exc)
                return _exam_error_response(str(exc), 'EXAM_COURSE_CATALOGUE_AMBIGUOUS', 'course_catalogue_matching', 409, error_id=error_id, details=str(exc))
            except ExamTimetableError as exc:
                logger.warning('Exam workbook parsing failed error_id=%s type=%s stage=workbook_parsing', error_id, exam_type)
                return _exam_error_response(str(exc), 'EXAM_WORKBOOK_PARSE_FAILED', 'workbook_parsing', 422, error_id=error_id, details=str(exc))
            except Exception:
                logger.exception('Failed to parse or render examination PDF error_id=%s type=%s version=%s', error_id, exam_type, version)
                return _exam_error_response('The examination timetable could not be processed.', 'EXAM_PDF_GENERATION_FAILED', 'pdf_generation', 500, error_id=error_id)
            if not pdf_bytes.startswith(b'%PDF-'):
                logger.error('PDF generator returned invalid content error_id=%s type=%s version=%s', error_id, exam_type, version)
                return _exam_error_response('The generated examination timetable was not a valid PDF.', 'EXAM_PDF_INVALID', 'pdf_validation', 500, error_id=error_id)
            try:
                cache.set(cache_key, pdf_bytes, timeout=300)
            except Exception:
                logger.warning('Could not cache generated exam PDF type=%s version=%s', exam_type, version)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{_safe_download_name(cohort, exam_type, version)}"'
        response['Cache-Control'] = 'private, no-store'
        response['X-Exam-Source-Version'] = str(version)
        timings['total_request_ms'] = round((monotonic_time.perf_counter() - request_started) * 1000, 2)
        logger.info('exam_timetable_pdf %s', json.dumps({
            'error_id': error_id,
            'source_type': exam_type,
            'tenant_schema': schema_name,
            'source_version': version,
            'class_catalogue_version': catalogue_version,
            **timings,
        }, sort_keys=True))
        return response
    except DatabaseError:
        logger.exception('Examination PDF database failure error_id=%s tenant_schema=%s type=%s', error_id, schema_name, exam_type)
        return _exam_error_response('The examination timetable is temporarily unavailable.', 'EXAM_DATABASE_READ_FAILED', 'database_read', 503, error_id=error_id)
    except Exception:
        logger.exception('Unexpected examination PDF failure error_id=%s tenant_schema=%s type=%s', error_id, schema_name, exam_type)
        return _exam_error_response('The examination timetable could not be prepared.', 'EXAM_PDF_REQUEST_FAILED', 'pdf_request', 500, error_id=error_id)
