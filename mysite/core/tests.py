import json
import re
import shutil
import subprocess
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, ProgrammingError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.http import HttpResponse
from django_tenants.utils import schema_context
from django.contrib.auth.hashers import check_password, make_password
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.template.loader import render_to_string
from django.urls import resolve, reverse

from core import views
from core.migration_recovery import (
    MIGRATION as TIMETABLE_MIGRATION,
    PREVIOUS_MIGRATION as PREVIOUS_TIMETABLE_MIGRATION,
    _migration_nodes,
    _migration_state_models,
    reconcile_timetable_schema,
    TimetableSchemaMismatch,
)
from core.models import ExternalTable, ExternalTableRecord, FounderTimetableSource, Property, SystemSetting, TenantTimetableState, User, UserGroup, UserGroupMember
from core.storage import PrivateWorkbookCloudinaryStorage
from customers.models import CRTenant, TenantDashboardMetric
from exams.models import FounderExamTimetableSource
from service.models import OwnerUser
from mysite.mysite.rate_limit import client_ip, is_rate_limited
from mysite.tests.helpers import CacheIsolationMixin


def capture_queries():
    queries = []

    def record(execute, sql, params, many, context):
        queries.append(sql)
        return execute(sql, params, many, context)

    return connection.execute_wrapper(record), queries


@contextmanager
def assert_application_queries(testcase, *, application_queries, schema_switches):
    """Count ORM work separately from django-tenants' required search_path SQL."""
    with CaptureQueriesContext(connection) as captured:
        yield
    schema_queries = [
        query['sql'] for query in captured.captured_queries
        if query['sql'].lstrip().upper().startswith('SET SEARCH_PATH')
    ]
    application_sql = len(captured) - len(schema_queries)
    testcase.assertEqual(
        len(schema_queries), schema_switches,
        f'Expected {schema_switches} tenant search_path statements; got {schema_queries}',
    )
    testcase.assertEqual(
        application_sql, application_queries,
        f'Expected {application_queries} application SQL statements; got {captured.captured_queries}',
    )


class CatalogueExplodingMiddleware:
    """Exercise Django's pre-view exception path for catalogue diagnostics."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': 73}}
        raise RuntimeError('storage failed at https://private.example/file?signature=secret')


class SessionConfigurationTests(SimpleTestCase):
    def test_sessions_are_cache_backed_and_not_saved_on_every_request(self):
        self.assertEqual(settings.SESSION_ENGINE, 'django.contrib.sessions.backends.cache')
        self.assertEqual(settings.SESSION_CACHE_ALIAS, 'default')
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertEqual(settings.SESSION_COOKIE_AGE, 60 * 60 * 24 * 7)


class FounderWorkbookValidationTests(SimpleTestCase):
    def _upload(self, sheet_names, populated_sheet=None):
        from openpyxl import Workbook

        output = BytesIO()
        workbook = Workbook()
        workbook.active.title = sheet_names[0]
        for sheet_name in sheet_names[1:]:
            workbook.create_sheet(sheet_name)
        if populated_sheet:
            workbook[populated_sheet]['A1'] = 'NATIONAL INSTITUTE OF TRANSPORT'
        workbook.save(output)
        return SimpleUploadedFile('timetable.xlsx', output.getvalue())

    def test_only_populated_student_sheet_is_accepted(self):
        upload = self._upload(['students', 'Lecturer'], populated_sheet='students')
        self.assertEqual(views._validate_student_timetable_workbook(upload, 'students'), 'students')

    def test_reduced_artifact_keeps_student_sheet_and_removes_lecturer_data(self):
        from openpyxl import Workbook, load_workbook
        from core.student_workbooks import prepare_student_workbook

        output = BytesIO()
        workbook = Workbook()
        workbook.active.title = 'students'
        workbook.active['A1'] = 'NATIONAL INSTITUTE OF TRANSPORT'
        workbook.create_sheet('Lecturer')['A1'] = 'Lecturer-only data'
        workbook.create_sheet('Other')['A1'] = 'Other unnecessary data'
        workbook.save(output)
        upload = SimpleUploadedFile('timetable.xlsx', output.getvalue())
        artifact = prepare_student_workbook(upload, 'students')
        reduced = load_workbook(BytesIO(artifact.content), read_only=True, data_only=True)
        self.assertEqual(reduced.sheetnames, ['students'])
        self.assertEqual(reduced['students']['A1'].value, 'NATIONAL INSTITUTE OF TRANSPORT')
        self.assertEqual(artifact.worksheet_count_before, 3)
        self.assertEqual(artifact.worksheet_count_after, 1)
        self.assertEqual(artifact.original_bytes - artifact.reduced_bytes, artifact.bytes_saved)
        reduced.close()
        from zipfile import ZipFile
        with ZipFile(BytesIO(artifact.content)) as package:
            worksheet_parts = [
                name for name in package.namelist()
                if name.startswith('xl/worksheets/sheet') and name.endswith('.xml')
            ]
            self.assertEqual(len(worksheet_parts), 1)
            package_bytes = b''.join(package.read(name) for name in package.namelist())
            self.assertNotIn(b'Lecturer-only data', package_bytes)
            self.assertNotIn(b'Lecturer', package_bytes)

    def test_reduction_preserves_student_styles_merges_dates_and_local_formulas(self):
        from datetime import datetime
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import PatternFill
        from core.student_workbooks import prepare_student_workbook

        output = BytesIO()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Students'
        sheet['A1'] = 'Course'
        sheet['A1'].fill = PatternFill(fill_type='solid', fgColor='FFFF00')
        sheet['B1'] = datetime(2026, 12, 1)
        sheet['B1'].number_format = 'dd/mm/yyyy'
        sheet.merge_cells('C1:D1')
        sheet['C1'] = 'Combined student timetable heading'
        sheet['E1'] = '=1+1'
        workbook.create_sheet('Lecturer')['A1'] = 'remove me'
        workbook.save(output)

        artifact = prepare_student_workbook(SimpleUploadedFile('timetable.xlsx', output.getvalue()), 'Students')
        reduced = load_workbook(BytesIO(artifact.content), data_only=False)
        student_sheet = reduced['Students']
        self.assertEqual(student_sheet['A1'].fill.fgColor.rgb, '00FFFF00')
        self.assertEqual(student_sheet['B1'].value, datetime(2026, 12, 1))
        self.assertEqual(student_sheet['B1'].number_format, 'dd/mm/yyyy')
        self.assertIn('C1:D1', {str(merged) for merged in student_sheet.merged_cells.ranges})
        self.assertEqual(student_sheet['E1'].value, '=1+1')
        self.assertEqual(reduced.sheetnames, ['Students'])
        reduced.close()

    def test_student_sheet_is_required_for_manual_fallback_and_lecturer_is_excluded(self):
        from core.student_workbooks import StudentWorkbookError, prepare_student_workbook

        upload = self._upload(['Sheet1', 'Lecturer', 'Notes'], populated_sheet='Sheet1')
        artifact = prepare_student_workbook(upload, 'Sheet1')
        self.assertEqual(artifact.sheet_name, 'Sheet1')
        with self.assertRaisesRegex(StudentWorkbookError, 'explicitly select'):
            prepare_student_workbook(upload, '')
        with self.assertRaisesRegex(StudentWorkbookError, 'Lecturer'):
            prepare_student_workbook(upload, 'Lecturer')

    def test_student_sheet_formula_cannot_depend_on_removed_lecturer_sheet(self):
        from openpyxl import Workbook
        from core.student_workbooks import StudentWorkbookError, prepare_student_workbook

        output = BytesIO()
        workbook = Workbook()
        workbook.active.title = 'Students'
        workbook.active['A1'] = '=Lecturer!A1'
        workbook.create_sheet('Lecturer')['A1'] = 'private lecturer data'
        workbook.save(output)
        upload = SimpleUploadedFile('timetable.xlsx', output.getvalue())
        with self.assertRaisesRegex(StudentWorkbookError, 'depend on another worksheet'):
            prepare_student_workbook(upload, 'Students')

    def test_lecturer_only_and_empty_student_sheets_are_rejected(self):
        lecturer_only = self._upload(['Lecturer'], populated_sheet='Lecturer')
        with self.assertRaisesRegex(ValueError, 'student'):
            views._validate_student_timetable_workbook(lecturer_only, 'Lecturer')

        empty_student = self._upload(['students', 'Lecturer'])
        with self.assertRaisesRegex(ValueError, 'empty'):
            views._validate_student_timetable_workbook(empty_student, 'students')

    def test_multiple_student_sheet_candidates_require_explicit_choice(self):
        upload = self._upload(['students draft', 'students final'], populated_sheet='students final')
        with self.assertRaisesRegex(ValueError, 'Choose one'):
            views._validate_student_timetable_workbook(upload, '')
        self.assertEqual(
            views._validate_student_timetable_workbook(upload, 'students final'),
            'students final',
        )

    def test_corrupted_xlsx_is_rejected(self):
        upload = SimpleUploadedFile('corrupt.xlsx', b'not a zip workbook')
        with self.assertRaisesRegex(ValueError, 'valid, readable'):
            views._validate_student_timetable_workbook(upload, 'students')


class StudentTimetableCatalogueParserTests(SimpleTestCase):
    def test_catalogue_extracts_course_cohort_and_availability_from_student_sheet(self):
        from openpyxl import Workbook
        from core.timetable_catalogue import parse_student_timetable

        output = BytesIO()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Students'
        sheet['A1'] = 'NATIONAL INSTITUTE OF TRANSPORT'
        sheet['B2'] = 'CICT (65)'
        sheet.merge_cells('A4:A6')
        sheet['A4'] = 'Monday'
        sheet['B4'] = 'BCIT 08101 Introduction to Computing'
        sheet['B5'] = 'Dr Example'
        sheet['B6'] = 'Room 1'
        sheet.merge_cells('B4:C4')
        workbook.save(output)
        workbook.close()

        result = parse_student_timetable(BytesIO(output.getvalue()), 'Students')

        self.assertEqual(result['institution_title'], 'NATIONAL INSTITUTE OF TRANSPORT')
        self.assertEqual(len(result['courses']), 1)
        course = result['courses'][0]
        self.assertEqual((course['cohort'], course['code'], course['title']), (
            'CICT (65)', 'BCIT 08101', 'Introduction to Computing',
        ))
        self.assertEqual(course['availability'], [{
            'day': 'Monday', 'time': '07:00–09:00', 'venue': 'Room 1',
        }])
        self.assertEqual(course['schedules'][0]['lecturer'], 'Dr Example')

    def test_catalogue_reads_column_a_cohort_date_day_labels_and_variable_time_grid(self):
        from openpyxl import Workbook
        from core.timetable_catalogue import parse_student_timetable

        output = BytesIO()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'STUDENTS'
        sheet['A1'] = 'NATIONAL INSTITUTE OF TRANSPORT FIRST SEMESTER TIMETABLE'
        sheet['A2'] = 'CICT (140)'
        for column, label in enumerate(('07:00-08:00', '08:00-09:00', '09:00-10:00', '10:00-11:00'), 2):
            sheet.cell(3, column, label)
        sheet.merge_cells('A4:A6')
        sheet['A4'] = 'Monday 05/01/2026'
        sheet.merge_cells('D4:E4')
        sheet['D4'] = 'ITT 05108 — Computer Maintenance and Repair I'
        sheet['D5'] = 'Dr Example'
        sheet['D6'] = 'Learning Room 2'
        workbook.save(output)
        workbook.close()

        result = parse_student_timetable(BytesIO(output.getvalue()), 'STUDENTS')

        self.assertEqual(result['institution_title'], 'NATIONAL INSTITUTE OF TRANSPORT FIRST SEMESTER TIMETABLE')
        self.assertEqual(len(result['courses']), 1)
        course = result['courses'][0]
        self.assertEqual((course['cohort'], course['code'], course['title']), (
            'CICT (140)', 'ITT 05108', 'Computer Maintenance and Repair I',
        ))
        self.assertEqual(course['schedules'][0]['day'], 'Monday')
        self.assertEqual(course['schedules'][0]['startSlot'], 2)
        self.assertEqual(course['schedules'][0]['duration'], 2)
        self.assertEqual(course['schedules'][0]['lecturer'], 'Dr Example')
        self.assertEqual(course['schedules'][0]['venue'], 'Learning Room 2')
        self.assertEqual(course['availability'][0]['time'], '09:00–11:00')

    def test_catalogue_keeps_title_only_and_institute_module_code_variants_searchable(self):
        from core.timetable_catalogue import _split_code_title

        self.assertEqual(_split_code_title('AET - 04203P Automotive Systems Operation'), (
            'AET - 04203P', 'Automotive Systems Operation',
        ))
        self.assertEqual(_split_code_title('Computing for Transport'), ('', 'Computing for Transport'))

    def test_upload_endpoint_returns_correlated_json_for_irrelevant_sheet_without_database_queries(self):
        upload = FounderWorkbookValidationTests()._upload(['Lecturer'], populated_sheet='Lecturer')
        request = RequestFactory().post('/api/founder/timetable-source/', {
            'file': upload,
            'student_sheet_name': 'Lecturer',
        })
        request.user = get_user_model()(is_active=True, is_staff=True)
        request.tenant = SimpleNamespace(schema_name='public')
        wrapper, queries = capture_queries()
        with wrapper:
            response = views.api_founder_timetable_source(request)
        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertTrue(response['X-Request-ID'])

    def test_missing_student_worksheet_is_distinguished_from_invalid_workbook(self):
        from openpyxl import Workbook
        from core.timetable_catalogue import TimetableCatalogueError, parse_student_timetable

        output = BytesIO()
        workbook = Workbook()
        workbook.active.title = 'Lecturer'
        workbook.save(output)
        workbook.close()
        with self.assertRaises(TimetableCatalogueError) as raised:
            parse_student_timetable(BytesIO(output.getvalue()), 'Students')
        self.assertEqual(raised.exception.category, 'STUDENT_WORKSHEET_MISSING')

    def test_invalid_workbook_has_a_distinct_error_category(self):
        from core.timetable_catalogue import TimetableCatalogueError, parse_student_timetable

        with self.assertRaises(TimetableCatalogueError) as raised:
            parse_student_timetable(BytesIO(b'not an xlsx file'), 'Students')
        self.assertEqual(raised.exception.category, 'STUDENT_WORKBOOK_INVALID')


class OwnerCourseCatalogueCacheTests(SimpleTestCase):
    def setUp(self):
        with views._TIMETABLE_CATALOGUE_LOCAL_CACHE_LOCK:
            views._TIMETABLE_CATALOGUE_LOCAL_CACHE.clear()
        self.request = RequestFactory().get(
            '/api/timetable/catalogue/',
            HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-CACHE-TEST-0001',
        )
        self.request.tenant = SimpleNamespace(id=91, schema_name='bcit')
        self.source = SimpleNamespace(
            file=Mock(name='students-unique-cache-test.xlsx'),
            original_filename='students.xlsx',
            student_sheet_name='Students',
            version=9101,
        )
        self.source.file.name = 'students-unique-cache-test.xlsx'
        self.source.file.open.return_value = BytesIO(b'xlsx fixture')
        self.indexed = {'institution_title': 'NIT', 'courses': []}

    def _read_with(self, cache_get, cache_set=None, parser=None):
        cache_set = cache_set or Mock()
        parser = parser or Mock(return_value=self.indexed)
        with patch('core.views.schema_context', return_value=nullcontext()), patch.object(
            views.FounderTimetableSource.objects, 'filter', return_value=Mock(first=Mock(return_value=self.source))
        ), patch.object(views.cache, 'get', side_effect=cache_get), patch.object(
            views.cache, 'set', side_effect=cache_set
        ), patch('core.timetable_catalogue.parse_student_timetable', parser):
            result = views._read_owner_course_catalogue(self.request)
        return result, cache_set, parser

    def test_redis_cache_hit_uses_index_without_reopening_cloudinary_file(self):
        result, _cache_set, parser = self._read_with(cache_get=Mock(return_value=self.indexed))

        self.assertEqual(result[1], self.indexed)
        self.source.file.open.assert_not_called()
        parser.assert_not_called()

    def test_cache_read_failure_falls_back_to_parsing_without_failing_catalogue(self):
        result, cache_set, parser = self._read_with(cache_get=Mock(side_effect=RuntimeError('Redis read unavailable')))

        self.assertEqual(result[1], self.indexed)
        self.assertTrue(parser.called)
        cache_set.assert_not_called()

        self.source.file.open.side_effect = AssertionError('the process-local fallback should avoid another storage read')
        result, _cache_set, parser = self._read_with(cache_get=Mock(side_effect=RuntimeError('Redis remains unavailable')))
        self.assertEqual(result[1], self.indexed)
        parser.assert_not_called()

    def test_cache_write_failure_keeps_successfully_parsed_catalogue(self):
        result, cache_set, parser = self._read_with(
            cache_get=Mock(return_value=None),
            cache_set=Mock(side_effect=RuntimeError('Redis write unavailable')),
        )

        self.assertEqual(result[1], self.indexed)
        self.assertTrue(parser.called)
        cache_set.assert_called_once()

    def test_cloudinary_open_failure_is_not_reported_as_missing_workbook(self):
        self.source.file.open.side_effect = OSError('storage unavailable')
        with patch('core.views.schema_context', return_value=nullcontext()), patch.object(
            views.FounderTimetableSource.objects, 'filter', return_value=Mock(first=Mock(return_value=self.source))
        ), patch.object(views.cache, 'get', return_value=None):
            with self.assertRaises(Exception) as raised:
                views._read_owner_course_catalogue(self.request)
        self.assertEqual(type(raised.exception).__name__, 'TimetableCatalogueStorageError')


class OwnerCourseCatalogueEndpointFailureTests(SimpleTestCase):
    def setUp(self):
        self.tenant = SimpleNamespace(id=501, schema_name='bcit', subdomain='bcit', is_active=True, owner_id=73)
        self.source = {'filename': 'students.xlsx', 'student_sheet_name': 'Students', 'version': 12}
        self.indexed = {'institution_title': 'NIT', 'courses': []}

    def _request(self, path='/api/timetable/catalogue/', **headers):
        request = RequestFactory().get(path, **headers)
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
        return request

    def test_real_client_pre_view_exception_keeps_one_id_and_logs_safe_traceback(self):
        client_id = 'UNI-TT-CLIENT-10A44D62-5D2D-4C1D-9F6B-3FA18F1743AE'
        path = '/t/bcit/2/2MHhWJsnR4jrnBNc1uBh/api/timetable/catalogue/?with_state=1'
        with override_settings(
            DEBUG=False,
            ALLOWED_HOSTS=['testserver'],
            MIDDLEWARE=[
                'mysite.catalogue_diagnostic_middleware.CatalogueDiagnosticMiddleware',
                'core.tests.CatalogueExplodingMiddleware',
            ],
        ), self.assertLogs('core.catalogue', level='ERROR') as captured:
            response = Client(raise_request_exception=False).get(
                path, HTTP_X_CLIENT_REQUEST_ID=client_id,
            )

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(payload['error_code'], 'UNHANDLED_CATALOGUE_SERVER_ERROR')
        self.assertEqual(payload['client_request_id'], client_id)
        self.assertEqual(response['X-Error-ID'], payload['error_id'])
        self.assertIn(payload['error_id'], captured.output[0])
        self.assertIn('exception_type=RuntimeError', captured.output[0])
        self.assertIn('resolved_url=api_owner_timetable_catalogue', captured.output[0])
        self.assertNotIn('private.example', captured.output[0])
        self.assertNotIn('signature=secret', captured.output[0])

    def test_tenant_prefixed_catalogue_dispatch_accepts_route_args_and_preserves_access(self):
        tenant = SimpleNamespace(
            id=2, schema_name='bcit', subdomain='bcit', is_active=True, owner_id=2,
        )
        course = {
            'cohort': 'CICT (140)', 'code': 'ITT 05108',
            'title': 'Computer Maintenance and Repair I',
            'availability': [], 'schedules': [],
        }
        source = {'filename': 'students.xlsx', 'student_sheet_name': 'Students', 'version': 12}
        indexed = {'institution_title': 'BCIT', 'courses': [course]}
        exact_url = '/t/bcit/2/2MHhWJsnR4jrnBNc1uBh/api/timetable/catalogue/?with_state=1'
        request = RequestFactory().get(exact_url)
        request.tenant = tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': 2}}
        match = resolve(request.path_info)

        state_row = SimpleNamespace(
            state={'configured_course': {
                'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': course['title'],
                'source_version': 12, 'institution_title': 'BCIT', 'source_label': 'students.xlsx',
                'default_schedules': [{'id': 'private-reset-baseline'}],
            }},
            revision=3,
        )
        query_wrapper, queries = capture_queries()
        with patch('service.views._has_owner_admin_access', return_value=True) as access, patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed),
        ), patch.object(
            views.TenantTimetableState.objects, 'filter', return_value=Mock(first=Mock(return_value=state_row)),
        ) as state_filter, query_wrapper:
            response = match.func(request, **match.kwargs)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload['courses'][0]['code'], 'ITT 05108')
        self.assertEqual(payload['configured_course']['cohort'], 'CICT (140)')
        self.assertNotIn('default_schedules', payload['configured_course'])
        access.assert_called_once_with(request, tenant)
        state_filter.assert_called_once_with(pk=1)
        self.assertEqual(queries, [])

        search_request = RequestFactory().get(exact_url.split('?')[0], {'q': 'cict'})
        search_request.tenant = tenant
        search_request.session = {'service_user': {'user_type': 'owner', 'owner_id': 2}}
        search_match = resolve(search_request.path_info)
        query_wrapper, queries = capture_queries()
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed),
        ), patch.object(views.TenantTimetableState.objects, 'filter') as search_state_filter, query_wrapper:
            search_response = search_match.func(search_request, **search_match.kwargs)
        self.assertEqual(search_response.status_code, 200)
        self.assertEqual(json.loads(search_response.content)['courses'][0]['cohort'], 'CICT (140)')
        search_state_filter.assert_not_called()
        self.assertEqual(queries, [])

        denied_request = RequestFactory().get(exact_url)
        denied_request.tenant = tenant
        denied_request.session = {'service_user': {'user_type': 'member', 'owner_id': 2}}
        denied_match = resolve(denied_request.path_info)
        query_wrapper, queries = capture_queries()
        with patch('service.views._has_owner_admin_access', return_value=False), patch.object(
            views, '_read_owner_course_catalogue',
        ) as read_catalogue, query_wrapper:
            denied_response = denied_match.func(denied_request, **denied_match.kwargs)
        self.assertEqual(denied_response.status_code, 403)
        read_catalogue.assert_not_called()
        self.assertEqual(queries, [])

    def test_tenant_prefixed_timetable_api_signatures_accept_route_args(self):
        tenant_path = '/t/bcit/2/2MHhWJsnR4jrnBNc1uBh/'
        tenant = SimpleNamespace(id=2, schema_name='bcit', is_active=True, owner_id=2)

        configuration_request = RequestFactory().put(
            tenant_path + 'api/timetable/configuration/', data='{}', content_type='application/json',
        )
        configuration_request.tenant = tenant
        configuration_request.session = {'service_user': {'user_type': 'member', 'owner_id': 2}}
        configuration_match = resolve(configuration_request.path_info)
        query_wrapper, queries = capture_queries()
        with patch('service.views._has_owner_admin_access', return_value=False), query_wrapper:
            configuration_response = configuration_match.func(configuration_request, **configuration_match.kwargs)
        self.assertEqual(configuration_response.status_code, 403)
        self.assertEqual(queries, [])

        source_request = RequestFactory().get(tenant_path + 'api/timetable/source-file/')
        source_request.tenant = tenant
        source_request.session = {'service_user': {'user_type': 'member', 'owner_id': 2}}
        source_match = resolve(source_request.path_info)
        query_wrapper, queries = capture_queries()
        with patch('service.views._has_owner_admin_access', return_value=False), query_wrapper:
            source_response = source_match.func(source_request, **source_match.kwargs)
        self.assertEqual(source_response.status_code, 403)
        self.assertEqual(queries, [])

        visibility_request = RequestFactory().get(
            tenant_path + 'api/external-tables/17/toggle-visibility/',
        )
        visibility_match = resolve(visibility_request.path_info)
        table_queryset = Mock(get=Mock(return_value=SimpleNamespace()))
        with patch.object(views, '_scope_external_tables_queryset', return_value=table_queryset):
            visibility_response = visibility_match.func(visibility_request, **visibility_match.kwargs)
        self.assertEqual(visibility_response.status_code, 405)
        table_queryset.get.assert_called_once_with(id=17)

    def test_missing_tenant_state_is_a_successful_unconfigured_result(self):
        request = self._request()
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', return_value=Mock(first=Mock(return_value=None))):
            response = views.api_owner_timetable_catalogue(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['revision'], 0)

    def test_initial_and_typed_search_match_codes_names_and_cohorts(self):
        courses = [
            {'cohort': 'DCIT (51)', 'code': 'DCIT 08101', 'title': 'Data Communication',
             'availability': [{'day': 'Monday', 'time': '07:00–09:00', 'venue': 'Room A'}], 'schedules': []},
            {'cohort': 'BCIT (54)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
             'availability': [{'day': 'Tuesday', 'time': '08:00–10:00', 'venue': 'Room B'}], 'schedules': []},
            {'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
             'availability': [{'day': 'Wednesday', 'time': '09:00–10:00', 'venue': 'Room C'}], 'schedules': []},
        ]
        indexed = {'institution_title': 'NIT', 'courses': courses}
        for query, expected in (
            ('DCIT', {'DCIT (51)'}),
            ('BCIT', {'BCIT (54)', 'CICT (65)'}),
            ('CICT', {'CICT (65)'}),
            ('INTRODUCTION   TO COMPUTING', {'BCIT (54)', 'CICT (65)'}),
        ):
            request = self._request(
                f'/api/timetable/catalogue/?q={query}',
                HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-SEARCH-TEST-0001',
            )
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
            ):
                response = views.api_owner_timetable_catalogue(request)
            payload = json.loads(response.content)
            self.assertEqual(response.status_code, 200)
            self.assertEqual({item['cohort'] for item in payload['courses']}, expected)

        initial = self._request('/api/timetable/catalogue/?with_state=1')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', return_value=Mock(first=Mock(return_value=None))):
            response = views.api_owner_timetable_catalogue(initial)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['total_matches'], 3)

    def test_module_search_suggests_one_course_with_all_cohort_modules(self):
        indexed = {'institution_title': 'NIT', 'courses': [
            {'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'availability': [{'day': 'Wednesday', 'time': '11:00–13:00', 'venue': 'Lab 1'}],
             'schedules': [{'id': 's1'}]},
            {'cohort': 'CICT (140)', 'code': 'ITT 05109', 'title': 'Computer Networking',
             'availability': [{'day': 'Thursday', 'time': '09:00–11:00', 'venue': 'Lab 2'}],
             'schedules': [{'id': 's2'}]},
            {'cohort': 'BCIT (120)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'availability': [{'day': 'Friday', 'time': '11:00–13:00', 'venue': 'Lab 3'}],
             'schedules': [{'id': 's3'}]},
        ]}
        for query in ('ITT 05109', 'Computer Networking', 'CICT'):
            request = RequestFactory().get('/api/timetable/catalogue/', {'q': query})
            request.tenant = self.tenant
            request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
            query_wrapper, queries = capture_queries()
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
            ), query_wrapper:
                response = views.api_owner_timetable_catalogue(request)

            payload = json.loads(response.content)
            self.assertEqual(response.status_code, 200)
            self.assertGreater(payload['total_matches'], 0)
            self.assertEqual(payload['total_cohorts'], 1)
            suggestion = payload['cohort_suggestions'][0]
            self.assertEqual(suggestion['cohort'], 'CICT (140)')
            self.assertEqual(
                {module['code'] for module in suggestion['modules']},
                {'ITT 05108', 'ITT 05109'},
            )
            self.assertEqual(suggestion['availability_count'], 2)
            self.assertEqual(queries, [])

    def test_publishing_a_course_suggestion_saves_all_modules_in_that_cohort(self):
        from contextlib import nullcontext

        indexed = {'institution_title': 'NIT', 'courses': [
            {'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'schedules': [{'id': 's1', 'cohort': 'CICT (140)', 'code': 'ITT 05108',
                            'title': 'Computer Maintenance', 'day': 'Wednesday', 'startSlot': 4,
                            'duration': 2, 'venue': 'Lab 1'}]},
            {'cohort': 'CICT (140)', 'code': 'ITT 05109', 'title': 'Computer Networking',
             'schedules': [{'id': 's2', 'cohort': 'CICT (140)', 'code': 'ITT 05109',
                            'title': 'Computer Networking', 'day': 'Thursday', 'startSlot': 2,
                            'duration': 2, 'venue': 'Lab 2'}]},
        ]}
        request = RequestFactory().put(
            '/api/timetable/configuration/',
            data=json.dumps({'cohort': 'CICT (140)', 'source_version': 12, 'expected_revision': 1}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}

        source_query = Mock()
        source_query.values_list.return_value.first.return_value = 12
        state_row = SimpleNamespace(
            state={'schedules': [], 'published': False}, revision=1,
            source_version=12, save=Mock(),
        )
        tenant_state_lock = Mock()
        tenant_state_lock.get_or_create.return_value = (state_row, False)
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, indexed),
        ), patch.object(views.transaction, 'atomic', return_value=nullcontext()), patch.object(
            views, 'schema_context', return_value=nullcontext(),
        ), patch.object(
            views.FounderTimetableSource.objects, 'select_for_update',
            return_value=Mock(filter=Mock(return_value=source_query)),
        ), patch.object(
            views.TenantTimetableState.objects, 'select_for_update', return_value=tenant_state_lock,
        ):
            query_wrapper, queries = capture_queries()
            with query_wrapper:
                response = views.api_owner_timetable_configuration(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['schedule_count'], 2)
        self.assertEqual(state_row.state['configured_course']['cohort'], 'CICT (140)')
        self.assertEqual(len(state_row.state['configured_course']['modules']), 2)
        self.assertEqual({item['code'] for item in state_row.state['schedules']}, {'ITT 05108', 'ITT 05109'})
        state_row.save.assert_called_once()
        self.assertEqual(queries, [])

    def test_tenant_state_database_failure_keeps_courses_and_returns_correlated_state_error(self):
        client_id = 'UNI-TT-CLIENT-STATE-DB-0001'
        request = self._request(HTTP_X_CLIENT_REQUEST_ID=client_id)
        indexed = {'institution_title': 'NIT', 'courses': [{
            'cohort': 'DCIT (51)', 'code': 'DCIT 08101', 'title': 'Data Communication',
            'availability': [], 'schedules': [],
        }]}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', side_effect=DatabaseError('simulated tenant table failure')):
            response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload['success'])
        self.assertEqual(payload['courses'][0]['code'], 'DCIT 08101')
        self.assertFalse(payload['configuration_available'])
        self.assertEqual(payload['configuration_error']['error_code'], 'TENANT_TIMETABLE_STATE_DATABASE_FAILED')
        self.assertEqual(payload['configuration_error']['client_request_id'], client_id)
        self.assertEqual(response['X-Client-Request-ID'], client_id)
        self.assertEqual(response['X-State-Error-ID'], payload['configuration_error']['error_id'])

    def test_missing_tenant_state_table_is_distinguished_from_database_outage(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-MISSING-TABLE-0001')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', side_effect=ProgrammingError('relation missing')):
            response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['configuration_error']['error_code'], 'TENANT_TIMETABLE_STATE_SCHEMA_UNAVAILABLE')
        self.assertEqual(payload['configuration_error']['client_request_id'], 'UNI-TT-CLIENT-MISSING-TABLE-0001')

    def test_owner_permission_failure_remains_json_and_correlated(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-DENIED-0001')
        with patch('service.views._has_owner_admin_access', return_value=False):
            response = views.api_owner_timetable_catalogue(request)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(json.loads(response.content)['client_request_id'], 'UNI-TT-CLIENT-DENIED-0001')

    def test_owner_access_database_failure_is_controlled_json(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-OWNER-DB-0001')
        with patch('service.views._has_owner_admin_access', side_effect=DatabaseError('public owner query failed')):
            response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload['error_code'], 'OWNER_ACCESS_DATABASE_FAILED')
        self.assertEqual(payload['client_request_id'], 'UNI-TT-CLIENT-OWNER-DB-0001')

    def test_shared_source_database_failure_is_controlled_json(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-SOURCE-DB-0001')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', side_effect=DatabaseError('public source query failed')
        ):
            response = views.api_owner_timetable_catalogue(request)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.content)['error_code'], 'STUDENT_SOURCE_DATABASE_FAILED')

    def test_missing_workbook_returns_json_not_empty_catalogue(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-SOURCE-MISSING-01')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(None, None)
        ):
            response = views.api_owner_timetable_catalogue(request)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)['error_code'], 'STUDENT_WORKBOOK_MISSING')

    def test_repeated_failures_get_unique_server_ids_correlated_to_same_client_id(self):
        client_id = 'UNI-TT-CLIENT-CORRELATION-0001'
        error_ids = []
        for _ in range(2):
            request = self._request(HTTP_X_CLIENT_REQUEST_ID=client_id)
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', return_value=(None, None)
            ):
                with self.assertLogs(views.logger.name, level='WARNING') as captured:
                    response = views.api_owner_timetable_catalogue(request)
            payload = json.loads(response.content)
            error_ids.append(payload['error_id'])
            log_output = '\n'.join(captured.output)
            self.assertEqual(payload['client_request_id'], client_id)
            self.assertEqual(response['X-Client-Request-ID'], client_id)
            self.assertEqual(response['X-Error-ID'], payload['error_id'])
            self.assertIn(client_id, log_output)
            self.assertIn(payload['error_id'], log_output)
        self.assertNotEqual(error_ids[0], error_ids[1])

    def test_storage_and_parser_failures_have_separate_codes(self):
        from core.timetable_catalogue import TimetableCatalogueError, TimetableCatalogueStorageError

        for exception, expected_code in (
            (TimetableCatalogueStorageError('storage unavailable'), 'STUDENT_WORKBOOK_STORAGE_FAILED'),
            (TimetableCatalogueError('worksheet missing', category='STUDENT_WORKSHEET_MISSING'), 'STUDENT_WORKSHEET_MISSING'),
        ):
            request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-READ-FAIL-0001')
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', side_effect=exception
            ):
                response = views.api_owner_timetable_catalogue(request)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(json.loads(response.content)['error_code'], expected_code)

    def test_owner_from_another_tenant_is_rejected_before_owner_lookup(self):
        request = self._request()
        self.tenant.owner_id = 999
        with patch('service.views._get_owner_by_id', side_effect=AssertionError('wrong tenant must fail before owner lookup')):
            from service.views import _has_owner_admin_access
            self.assertFalse(_has_owner_admin_access(request, self.tenant))

    def test_valid_empty_search_is_successful_and_does_not_query_tenant_state(self):
        request = self._request('/api/timetable/catalogue/?q=DCIT', HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-EMPTY-0001')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', side_effect=AssertionError('query must be skipped')):
            response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['courses'], [])
        self.assertEqual(payload['total_matches'], 0)

    def test_unexpected_catalogue_error_returns_controlled_json_500(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-UNEXPECTED-0001')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', side_effect=RuntimeError('unexpected internal failure')):
            response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(payload['error_code'], 'CATALOGUE_UNEXPECTED_FAILURE')
        self.assertNotIn('unexpected internal failure', response.content.decode())
        self.assertEqual(payload['client_request_id'], 'UNI-TT-CLIENT-UNEXPECTED-0001')

    def test_unhandled_server_error_handler_returns_diagnostic_json(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-HANDLER-0001')
        response = views.timetable_catalogue_server_error(request)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response['X-Error-ID'], json.loads(response.content)['error_id'])

    def test_unhandled_error_handler_does_not_reread_a_failed_session_store(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-SESSION-FAIL-0001')
        request.session = Mock()
        request.session.get.side_effect = RuntimeError('session cache unavailable')

        response = views.timetable_catalogue_server_error(request)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content)['client_request_id'], 'UNI-TT-CLIENT-SESSION-FAIL-0001')

    def test_unhandled_exam_pdf_error_handler_returns_correlated_json_without_claiming_traceback(self):
        request = self._request(
            '/t/bcit/2/example-key/api/timetable/exam-pdf/test1/',
            HTTP_X_CLIENT_REQUEST_ID='UNI-EXAM-CLIENT-75df96df-bf2b-49c5-a3c5-1243ba67c4d9',
        )
        with self.assertLogs('mysite.exams.pdf', level='ERROR') as captured:
            response = views.timetable_catalogue_server_error(request)
        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertRegex(payload['request_id'], r'^EXAM-PDF-[0-9a-f-]{36}$')
        self.assertEqual(payload['stage'], 'EXAM_PDF_TENANT_RESOLUTION')
        self.assertEqual(payload['client_request_id'], 'UNI-EXAM-CLIENT-75df96df-bf2b-49c5-a3c5-1243ba67c4d9')
        self.assertEqual(response['X-Exam-PDF-Request-ID'], payload['request_id'])
        self.assertIn('EXAM_PDF_FAILURE', captured.output[0])
        self.assertNotIn('Traceback', captured.output[0])

    def test_unhandled_server_error_preserves_html_for_non_timetable_pages(self):
        request = self._request('/system/')
        fallback = Mock(return_value=HttpResponse('server error', status=500))
        with patch('django.views.defaults.server_error', fallback):
            response = views.timetable_catalogue_server_error(request)
        fallback.assert_called_once_with(request)
        self.assertEqual(response['Content-Type'], 'text/html; charset=utf-8')

    def test_unhandled_exam_handler_does_not_capture_unrelated_api_errors(self):
        request = self._request('/api/other-resource/')
        fallback = Mock(return_value=HttpResponse('server error', status=500))
        with patch('django.views.defaults.server_error', fallback):
            response = views.timetable_catalogue_server_error(request)
        fallback.assert_called_once_with(request)
        self.assertEqual(response['Content-Type'], 'text/html; charset=utf-8')

    def test_public_service_and_tenant_prefixed_catalogue_urls_resolve(self):
        paths = (
            '/api/timetable/catalogue/',
            '/service/api/timetable/catalogue/',
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{'B' * 20}/api/timetable/catalogue/",
        )
        for path in paths:
            self.assertIs(resolve(path).func, views.api_owner_timetable_catalogue)


class MigrationRecoveryStateTests(SimpleTestCase):
    def test_recovery_loads_applied_exam_field_migration_history(self):
        loader = MigrationLoader(None, load=True)
        exam_migration = (
            'exams', '0003_alter_founderexamtimetablesource_type',
        )
        self.assertIn(exam_migration, loader.graph.nodes)
        self.assertIn(
            ('exams', '0002_alter_founderexamtimetablesource_file'),
            loader.graph.forwards_plan(exam_migration),
        )

        # Recovery reconstructs state from the migrations recorded in each schema.
        # Include the existing timetable history plus the applied public exam source
        # history to exercise that exact loader path without a database connection.
        applied_history = set(loader.graph.forwards_plan(TIMETABLE_MIGRATION))
        applied_history.update(loader.graph.forwards_plan(exam_migration))
        timetable_models = _migration_state_models(
            loader=loader,
            applied_migrations=applied_history,
        )
        exam_model = loader.project_state(sorted(applied_history)).apps.get_model(
            'exams', 'FounderExamTimetableSource',
        )
        exam_type = exam_model._meta.get_field('type')
        self.assertEqual(exam_type.max_length, 20)
        self.assertIn(('supplementary', 'Supplementary'), exam_type.choices)
        self.assertEqual(
            {model.__name__ for model in timetable_models},
            {'FounderTimetableSource', 'TenantTimetableState'},
        )

    def test_migration_recorder_mapping_is_normalized_to_applied_nodes(self):
        applied = {
            ('core', '0007_timetable_state_and_shared_source'): object(),
            ('core', '0009_foundertimetablesource_student_sheet_name'): object(),
        }

        self.assertEqual(_migration_nodes(applied), set(applied))

    def test_model_state_tracks_recorded_migration_graph_not_hardcoded_0007(self):
        loader = MigrationLoader(None, load=True)
        applied_to_0007 = set(loader.graph.forwards_plan(TIMETABLE_MIGRATION))
        historical_models = _migration_state_models(
            loader=loader,
            applied_migrations=applied_to_0007,
        )
        self.assertNotIn(
            'student_sheet_name',
            {field.name for field in historical_models[0]._meta.local_fields},
        )

        later_migration = ('core', '0009_foundertimetablesource_student_sheet_name')
        applied_to_0009 = set(loader.graph.forwards_plan(later_migration))
        current_models = _migration_state_models(
            loader=loader,
            applied_migrations=applied_to_0009,
        )
        self.assertIn(
            'student_sheet_name',
            {field.name for field in current_models[0]._meta.local_fields},
        )


class PrivateWorkbookStorageTests(SimpleTestCase):
    def test_workbooks_upload_as_raw_authenticated_assets(self):
        storage = PrivateWorkbookCloudinaryStorage()
        with patch('core.storage.cloudinary.uploader.upload', return_value={
            'public_id': 'media/private_workbooks/test/source',
        }) as upload:
            stored_name = storage._save('system/timetables/source.xlsx', SimpleUploadedFile('source.xlsx', b'xlsx'))

        self.assertTrue(PrivateWorkbookCloudinaryStorage.is_private_workbook(stored_name))
        self.assertTrue(stored_name.endswith('.xlsx'))
        kwargs = upload.call_args.kwargs
        self.assertEqual(kwargs['resource_type'], 'raw')
        self.assertEqual(kwargs['type'], 'authenticated')
        self.assertFalse(kwargs['overwrite'])
        with patch('core.storage.cloudinary.utils.private_download_url', return_value='https://signed.example/download') as signed:
            self.assertEqual(storage._get_url(stored_name), 'https://signed.example/download')
        self.assertTrue(signed.call_args.args[0].endswith('.xlsx'))
        self.assertEqual(signed.call_args.args[1], 'xlsx')
        self.assertEqual(signed.call_args.kwargs['resource_type'], 'raw')
        self.assertEqual(signed.call_args.kwargs['type'], 'authenticated')
        with self.assertRaisesRegex(ValueError, 'authorized application view'):
            storage.url(stored_name)

    def test_delete_uses_authenticated_raw_api_and_legacy_keys_keep_old_storage(self):
        storage = PrivateWorkbookCloudinaryStorage()
        with patch('core.storage.cloudinary.uploader.destroy', return_value={'result': 'ok'}) as destroy:
            self.assertTrue(storage.delete('media/private_workbooks/test/source.xlsx'))
        self.assertEqual(destroy.call_args.args[0], 'media/private_workbooks/test/source.xlsx')
        self.assertEqual(destroy.call_args.kwargs['resource_type'], 'raw')
        self.assertEqual(destroy.call_args.kwargs['type'], 'authenticated')
        with patch('core.storage.MediaCloudinaryStorage.delete', return_value=True) as legacy_delete:
            self.assertTrue(storage.delete('system/timetables/legacy'))
        legacy_delete.assert_called_once_with('system/timetables/legacy')

    def test_cloudinary_key_fits_the_founder_file_field_for_long_original_names(self):
        storage = PrivateWorkbookCloudinaryStorage()
        long_filename = 'First Semester Teaching Timetable_2026_2027_Second Draft.xlsx'
        with patch('core.storage.cloudinary.uploader.upload', side_effect=lambda _content, **kwargs: {
            'public_id': kwargs['public_id'],
        }) as upload:
            stored_name = storage._save(
                f'system/timetables/{long_filename}',
                SimpleUploadedFile(long_filename, b'xlsx'),
            )

        upload.assert_called_once()
        self.assertTrue(stored_name.endswith('.xlsx'))
        self.assertTrue(PrivateWorkbookCloudinaryStorage.is_private_workbook(stored_name))
        self.assertLessEqual(
            len(stored_name),
            FounderTimetableSource._meta.get_field('file').max_length,
        )
        self.assertNotIn(long_filename, stored_name)


class TimetableMigrationRecoveryTests(TransactionTestCase):
    """Exercise migration recovery against real PostgreSQL schemas and tables."""

    reset_sequences = False

    def setUp(self):
        super().setUp()
        self.schema_name = f"tt_recovery_{uuid.uuid4().hex[:20]}"
        with schema_context("public"):
            other_app_migrations = list(
                MigrationRecorder(connection).Migration.objects.exclude(app="core")
                .values_list("app", "name")
            )
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {connection.ops.quote_name(self.schema_name)}")
        connection.set_schema(self.schema_name, include_public=False)
        MigrationRecorder(connection).ensure_schema()
        for app_name, migration_name in other_app_migrations:
            MigrationRecorder(connection).record_applied(app_name, migration_name)
        for migration_name in (
            "0001_initial",
            "0002_user_custom_fields",
            "0003_property_claim_and_identity_fields",
            "0004_performance_indexes",
            "0005_external_table_record_registration_number",
            "0006_usergroup_assignment_mode",
        ):
            MigrationRecorder(connection).record_applied("core", migration_name)
        self.models = {
            model.__name__: model for model in _migration_state_models()
        }

    def tearDown(self):
        connection.set_schema_to_public()
        with connection.cursor() as cursor:
            cursor.execute(f"DROP SCHEMA IF EXISTS {connection.ops.quote_name(self.schema_name)} CASCADE")
        super().tearDown()

    def _create_tables(self, *model_names):
        with connection.schema_editor() as schema_editor:
            for model_name in model_names:
                schema_editor.create_model(self.models[model_name])

    def _replace_checks(self, table_name, definitions):
        quoted_table = connection.ops.quote_name(table_name)
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, table_name)
            for name, item in constraints.items():
                if item.get("check"):
                    cursor.execute(
                        f"ALTER TABLE {quoted_table} DROP CONSTRAINT "
                        f"{connection.ops.quote_name(name)}"
                    )
            for index, definition in enumerate(definitions):
                name = connection.ops.quote_name(f"tt_recovery_check_{index}")
                cursor.execute(
                    f"ALTER TABLE {quoted_table} ADD CONSTRAINT {name} CHECK ({definition})"
                )

    def _record_data(self, *, include_state=True):
        source_model = self.models["FounderTimetableSource"]
        source_model.objects.create(
            id=1,
            file="system/timetables/production-source.xlsx",
            original_filename="production-source.xlsx",
            version=9,
        )
        if include_state:
            self.models["TenantTimetableState"].objects.create(
                id=1,
                state={"cohort": "BAE (65)", "schedules": [{"id": "lesson-1"}]},
                source_version=9,
                revision=12,
            )

    def _record_timetable_migrations(self, *migration_names):
        recorder = MigrationRecorder(connection)
        for migration_name in migration_names:
            recorder.record_applied("core", migration_name)

    def _add_student_sheet_column(self):
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE "core_foundertimetablesource" '
                "ADD COLUMN student_sheet_name varchar(100) NOT NULL DEFAULT ''"
            )
            cursor.execute(
                'ALTER TABLE "core_foundertimetablesource" '
                "ALTER COLUMN student_sheet_name DROP DEFAULT"
            )

    def test_compatible_tables_with_history_at_0006_are_adopted(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "adopted")
        applied = MigrationRecorder(connection).applied_migrations()
        self.assertIn(PREVIOUS_TIMETABLE_MIGRATION, applied)
        self.assertIn(TIMETABLE_MIGRATION, applied)
        self.assertEqual(
            self.models["FounderTimetableSource"].objects.get(pk=1).file.name,
            "system/timetables/production-source.xlsx",
        )

    def test_fresh_schema_is_left_for_normal_migration_and_creates_both_tables(self):
        self.assertEqual(reconcile_timetable_schema(self.schema_name), "fresh")

        MigrationExecutor(connection).migrate([TIMETABLE_MIGRATION])

        self.assertIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
        self.assertEqual(
            set(connection.introspection.table_names()),
            {"django_migrations", "core_foundertimetablesource", "core_tenanttimetablestate"},
        )

    def test_matching_existing_tables_are_adopted_and_data_and_history_are_preserved(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "adopted")
        MigrationExecutor(connection).migrate([TIMETABLE_MIGRATION])

        applied = MigrationRecorder(connection).applied_migrations()
        self.assertIn(PREVIOUS_TIMETABLE_MIGRATION, applied)
        self.assertIn(TIMETABLE_MIGRATION, applied)
        source = self.models["FounderTimetableSource"].objects.get(pk=1)
        state = self.models["TenantTimetableState"].objects.get(pk=1)
        self.assertEqual(source.file.name, "system/timetables/production-source.xlsx")
        self.assertEqual(source.version, 9)
        self.assertEqual(state.state["schedules"][0]["id"], "lesson-1")
        self.assertEqual(state.revision, 12)

    def test_compatible_defaults_and_stronger_checks_preserve_existing_rows(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._replace_checks(
            "core_foundertimetablesource",
            ("id = 1", "version >= 1"),
        )
        self._replace_checks(
            "core_tenanttimetablestate",
            ("id = 1", "source_version >= 0", "revision >= 1"),
        )
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE "core_foundertimetablesource" '
                "ALTER COLUMN id SET DEFAULT 1, "
                "ALTER COLUMN version SET DEFAULT 1, "
                "ALTER COLUMN uploaded_at SET DEFAULT now()"
            )
            cursor.execute(
                'ALTER TABLE "core_tenanttimetablestate" '
                "ALTER COLUMN id SET DEFAULT 1, "
                "ALTER COLUMN state SET DEFAULT '{}'::jsonb, "
                "ALTER COLUMN source_version SET DEFAULT 0, "
                "ALTER COLUMN revision SET DEFAULT 1, "
                "ALTER COLUMN updated_at SET DEFAULT now()"
            )
            cursor.execute(
                'INSERT INTO "core_foundertimetablesource" (file, original_filename) '
                "VALUES (%s, %s)",
                ["system/timetables/production-source.xlsx", "production-source.xlsx"],
            )
            cursor.execute('INSERT INTO "core_tenanttimetablestate" (id) VALUES (1)')

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "adopted")

        source = self.models["FounderTimetableSource"].objects.get(pk=1)
        state = self.models["TenantTimetableState"].objects.get(pk=1)
        self.assertEqual(source.file.name, "system/timetables/production-source.xlsx")
        self.assertEqual(source.original_filename, "production-source.xlsx")
        self.assertEqual(source.version, 1)
        self.assertIsNotNone(source.uploaded_at)
        self.assertEqual(state.state, {})
        self.assertEqual(state.source_version, 0)
        self.assertEqual(state.revision, 1)
        self.assertIsNotNone(state.updated_at)
        self.assertIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.models["FounderTimetableSource"].objects.create(
                    id=2,
                    file="system/timetables/should-not-be-a-second-row.xlsx",
                    original_filename="should-not-be-a-second-row.xlsx",
                )

        with connection.cursor() as cursor:
            definitions = []
            for table_name in ("core_foundertimetablesource", "core_tenanttimetablestate"):
                cursor.execute(
                    "SELECT pg_get_constraintdef(c.oid) FROM pg_catalog.pg_constraint c "
                    "JOIN pg_catalog.pg_class t ON t.oid = c.conrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
                    "WHERE n.nspname = %s AND t.relname = %s AND c.contype = 'c'",
                    [self.schema_name, table_name],
                )
                definitions.extend(row[0] for row in cursor.fetchall())
        self.assertTrue(any("id = 1" in definition for definition in definitions))

    def test_recovery_command_visits_public_and_every_registered_tenant(self):
        tenant_schemas = ("tt_recovery_registry_a", "tt_recovery_registry_b")
        with schema_context("public"):
            for index, schema_name in enumerate(tenant_schemas):
                CRTenant.objects.create(
                    name=f"Recovery registry {index}",
                    schema_name=schema_name,
                    subdomain=f"recovery-registry-{index}",
                    tenant_key=f"recoverykey{index:08d}",
                )

        with (
            patch(
                "core.management.commands.reconcile_timetable_migrations._schema_exists",
                return_value=True,
            ),
            patch(
                "core.management.commands.reconcile_timetable_migrations.reconcile_timetable_schema",
                return_value="fresh",
            ) as reconcile,
        ):
            call_command("reconcile_timetable_migrations", stdout=StringIO())

        self.assertCountEqual(
            [call.args[0] for call in reconcile.call_args_list],
            ["public", *tenant_schemas],
        )

    def test_missing_core_0006_predecessor_with_unrecorded_0007_fails_closed(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()
        MigrationRecorder(connection).Migration.objects.filter(
            app=PREVIOUS_TIMETABLE_MIGRATION[0],
            name=PREVIOUS_TIMETABLE_MIGRATION[1],
        ).delete()

        with self.assertRaisesRegex(TimetableSchemaMismatch, "core.0006_usergroup_assignment_mode"):
            reconcile_timetable_schema(self.schema_name)

        self.assertNotIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
        self.assertEqual(
            self.models["FounderTimetableSource"].objects.get(pk=1).file.name,
            "system/timetables/production-source.xlsx",
        )

    def test_wrong_column_type_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        table_name = connection.ops.quote_name("core_foundertimetablesource")
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, "core_foundertimetablesource")
            version_checks = [
                name for name, item in constraints.items()
                if item.get("check") and "version" in name
            ]
            for name in version_checks:
                cursor.execute(
                    f"ALTER TABLE {table_name} DROP CONSTRAINT "
                    f"{connection.ops.quote_name(name)}"
                )
            cursor.execute(
                f"ALTER TABLE {table_name} ALTER COLUMN version TYPE text USING version::text"
            )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "version: expected type IntegerField"):
            reconcile_timetable_schema(self.schema_name)

    def test_missing_primary_key_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        table_name = connection.ops.quote_name("core_foundertimetablesource")
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, "core_foundertimetablesource")
            primary_key = next(name for name, item in constraints.items() if item.get("primary_key"))
            cursor.execute(
                f"ALTER TABLE {table_name} DROP CONSTRAINT {connection.ops.quote_name(primary_key)}"
            )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "expected primary key on"):
            reconcile_timetable_schema(self.schema_name)

    def test_weaker_positive_check_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        self._replace_checks(
            "core_foundertimetablesource",
            ("id >= 0", "version >= -1"),
        )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "check constraints differ"):
            reconcile_timetable_schema(self.schema_name)

    def test_unrecognized_server_default_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE "core_foundertimetablesource" '
                "ALTER COLUMN original_filename SET DEFAULT 'unexpected'"
            )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "unexpected or incompatible database default"):
            reconcile_timetable_schema(self.schema_name)

    def test_unrecognized_check_constraint_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE "core_foundertimetablesource" '
                "ADD CONSTRAINT tt_recovery_unexpected CHECK (version <= 100)"
            )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "check constraints differ"):
            reconcile_timetable_schema(self.schema_name)

    def test_mismatched_existing_table_fails_without_marking_or_rewriting_data(self):
        table_name = connection.ops.quote_name("core_foundertimetablesource")
        with connection.cursor() as cursor:
            cursor.execute(
                f"CREATE TABLE {table_name} (id bigint PRIMARY KEY, note text NOT NULL)"
            )
            cursor.execute(f"INSERT INTO {table_name} (id, note) VALUES (1, 'preserve-me')")

        with self.assertRaisesRegex(TimetableSchemaMismatch, "does not match core migration 0007"):
            reconcile_timetable_schema(self.schema_name)

        self.assertNotIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT note FROM {table_name} WHERE id = 1")
            self.assertEqual(cursor.fetchone()[0], "preserve-me")
        self.assertNotIn("core_tenanttimetablestate", connection.introspection.table_names())

    def test_missing_required_column_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        table_name = connection.ops.quote_name("core_foundertimetablesource")
        column_name = connection.ops.quote_name("original_filename")
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE {table_name} DROP COLUMN {column_name}")

        with self.assertRaisesRegex(TimetableSchemaMismatch, "missing columns.*original_filename"):
            reconcile_timetable_schema(self.schema_name)

        self.assertNotIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())

    def test_missing_required_check_constraint_is_rejected(self):
        self._create_tables("FounderTimetableSource")
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, "core_foundertimetablesource",
            )
        check_name = next(
            name for name, item in constraints.items()
            if item.get("check") and "version" in name
        )
        table_name = connection.ops.quote_name("core_foundertimetablesource")
        with connection.cursor() as cursor:
            cursor.execute(
                f"ALTER TABLE {table_name} DROP CONSTRAINT "
                f"{connection.ops.quote_name(check_name)}"
            )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "check constraints differ"):
            reconcile_timetable_schema(self.schema_name)

        self.assertNotIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())

    def test_recovery_rolls_back_created_tables_if_recording_fails(self):
        self._create_tables("FounderTimetableSource")
        with patch.object(MigrationRecorder, "record_applied", side_effect=RuntimeError("injected recorder failure")):
            with self.assertRaisesRegex(RuntimeError, "injected recorder failure"):
                reconcile_timetable_schema(self.schema_name)

        self.assertIn("core_foundertimetablesource", connection.introspection.table_names())
        self.assertNotIn("core_tenanttimetablestate", connection.introspection.table_names())
        self.assertNotIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())

    def test_existing_table_without_migration_history_fails_closed(self):
        connection.set_schema(self.schema_name, include_public=False)
        with connection.cursor() as cursor:
            cursor.execute(
                f"DROP TABLE {connection.ops.quote_name('django_migrations')}"
            )
            cursor.execute(
                f"CREATE TABLE {connection.ops.quote_name('core_foundertimetablesource')} "
                "(id integer PRIMARY KEY)"
            )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "no django_migrations history"):
            reconcile_timetable_schema(self.schema_name)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT to_regclass(%s)",
                [f"{self.schema_name}.core_foundertimetablesource"],
            )
            self.assertIsNotNone(cursor.fetchone()[0])

    def test_migration_recorded_without_predecessor_fails_closed(self):
        MigrationRecorder(connection).Migration.objects.filter(
            app=PREVIOUS_TIMETABLE_MIGRATION[0],
            name=PREVIOUS_TIMETABLE_MIGRATION[1],
        ).delete()
        MigrationRecorder(connection).record_applied(*TIMETABLE_MIGRATION)

        with self.assertRaisesRegex(TimetableSchemaMismatch, "core.0006_usergroup_assignment_mode"):
            reconcile_timetable_schema(self.schema_name)

        self.assertIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
        self.assertNotIn("core_foundertimetablesource", connection.introspection.table_names())

    def test_partial_matching_schema_creates_only_missing_table(self):
        self._create_tables("FounderTimetableSource")
        self._record_data(include_state=False)

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "adopted")

        self.assertIn("core_foundertimetablesource", connection.introspection.table_names())
        self.assertIn("core_tenanttimetablestate", connection.introspection.table_names())
        self.assertEqual(
            self.models["FounderTimetableSource"].objects.get(pk=1).file.name,
            "system/timetables/production-source.xlsx",
        )
        self.assertIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())

    def test_recovery_is_idempotent(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "adopted")
        self.assertEqual(reconcile_timetable_schema(self.schema_name), "already-applied")

        self.assertEqual(
            MigrationRecorder(connection).Migration.objects.filter(
                app=TIMETABLE_MIGRATION[0], name=TIMETABLE_MIGRATION[1],
            ).count(),
            1,
        )
        self.assertEqual(self.models["FounderTimetableSource"].objects.count(), 1)
        self.assertEqual(self.models["TenantTimetableState"].objects.get(pk=1).revision, 12)

    def test_already_applied_0007_validates_against_its_recorded_state(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()
        self._record_timetable_migrations("0007_timetable_state_and_shared_source")

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "already-applied")

    def test_already_applied_0007_and_0008_validates_current_physical_schema(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()
        self._record_timetable_migrations(
            "0007_timetable_state_and_shared_source",
            "0008_alter_foundertimetablesource_file",
        )

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "already-applied")

    def test_production_0007_0008_0009_history_accepts_student_sheet_column(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_data()
        self._add_student_sheet_column()
        self._record_timetable_migrations(
            "0007_timetable_state_and_shared_source",
            "0008_alter_foundertimetablesource_file",
            "0009_foundertimetablesource_student_sheet_name",
        )

        self.assertEqual(reconcile_timetable_schema(self.schema_name), "already-applied")
        self.assertEqual(reconcile_timetable_schema(self.schema_name), "already-applied")
        source = FounderTimetableSource.objects.get(pk=1)
        state = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(source.file.name, "system/timetables/production-source.xlsx")
        self.assertEqual(source.student_sheet_name, "")
        self.assertEqual(state.state["schedules"][0]["id"], "lesson-1")
        self.assertEqual(state.revision, 12)

    def test_unknown_extra_column_after_recorded_migrations_is_rejected(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._add_student_sheet_column()
        with connection.cursor() as cursor:
            cursor.execute(
                'ALTER TABLE "core_foundertimetablesource" '
                "ADD COLUMN unknown_extra text"
            )
        self._record_timetable_migrations(
            "0007_timetable_state_and_shared_source",
            "0008_alter_foundertimetablesource_file",
            "0009_foundertimetablesource_student_sheet_name",
        )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "unexpected columns.*unknown_extra"):
            reconcile_timetable_schema(self.schema_name)

    def test_recorded_0009_without_its_physical_column_is_rejected(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._record_timetable_migrations(
            "0007_timetable_state_and_shared_source",
            "0008_alter_foundertimetablesource_file",
            "0009_foundertimetablesource_student_sheet_name",
        )

        with self.assertRaisesRegex(TimetableSchemaMismatch, "missing columns.*student_sheet_name"):
            reconcile_timetable_schema(self.schema_name)

    def test_recorded_later_migration_with_missing_predecessor_fails_closed(self):
        self._create_tables("FounderTimetableSource", "TenantTimetableState")
        self._add_student_sheet_column()
        self._record_timetable_migrations(
            "0007_timetable_state_and_shared_source",
            "0008_alter_foundertimetablesource_file",
            "0009_foundertimetablesource_student_sheet_name",
        )
        MigrationRecorder(connection).Migration.objects.filter(
            app="core", name="0008_alter_foundertimetablesource_file",
        ).delete()

        with self.assertRaisesRegex(
            TimetableSchemaMismatch,
            "core.0008_alter_foundertimetablesource_file",
        ):
            reconcile_timetable_schema(self.schema_name)

    def test_two_tenant_schemas_keep_state_and_migration_history_isolated(self):
        other_schema = f"tt_other_{uuid.uuid4().hex[:16]}"
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {connection.ops.quote_name(other_schema)}")
        try:
            connection.set_schema(other_schema, include_public=False)
            MigrationRecorder(connection).ensure_schema()
            for migration_name in (
                "0001_initial",
                "0002_user_custom_fields",
                "0003_property_claim_and_identity_fields",
                "0004_performance_indexes",
                "0005_external_table_record_registration_number",
                "0006_usergroup_assignment_mode",
            ):
                MigrationRecorder(connection).record_applied("core", migration_name)

            connection.set_schema(self.schema_name, include_public=False)
            self._create_tables("TenantTimetableState")
            self.models["TenantTimetableState"].objects.create(
                id=1, state={"cohort": "tenant-a"}, source_version=4, revision=7,
            )
            connection.set_schema(other_schema, include_public=False)
            with connection.schema_editor() as schema_editor:
                schema_editor.create_model(self.models["TenantTimetableState"])
            self.models["TenantTimetableState"].objects.create(
                id=1, state={"cohort": "tenant-b"}, source_version=8, revision=11,
            )

            connection.set_schema(self.schema_name, include_public=False)
            self.assertEqual(reconcile_timetable_schema(self.schema_name), "adopted")
            self.assertIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
            self.assertEqual(
                self.models["TenantTimetableState"].objects.get(pk=1).state["cohort"],
                "tenant-a",
            )

            connection.set_schema(other_schema, include_public=False)
            self.assertEqual(reconcile_timetable_schema(other_schema), "adopted")
            self.assertIn(TIMETABLE_MIGRATION, MigrationRecorder(connection).applied_migrations())
            self.assertEqual(
                self.models["TenantTimetableState"].objects.get(pk=1).state["cohort"],
                "tenant-b",
            )

            connection.set_schema(self.schema_name, include_public=False)
            self.assertNotIn("tenant-b", str(self.models["TenantTimetableState"].objects.get(pk=1).state))
        finally:
            connection.set_schema_to_public()
            with connection.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA IF EXISTS {connection.ops.quote_name(other_schema)} CASCADE")


class CloudinaryStaticTagTests(SimpleTestCase):
    def test_homepage_template_renders_cloudinary_assets(self):
        cloud_name = settings.CLOUDINARY_CLOUD_NAME
        rendered = render_to_string('index.html', {'csrf_token': 'test-token'})
        self.assertIn(f'https://res.cloudinary.com/{cloud_name}/image/upload/', rendered)


@override_settings(
    STORAGES={
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    },
)
class CompanyShowcaseTemplateTests(TestCase):
    """The public showcase is static and must not add render-time queries."""

    external_urls = (
        "https://lomi-apple.onrender.com",
        "https://speakora-ghfw.onrender.com/",
        "https://stanslau2025.github.io/DFIX_DGXcore",
        "https://hotbandowifi.online/",
        "https://www.mauzosheetai.co.tz/",
        "https://zima.co.tz/",
    )

    def _assert_showcase(self, template_name):
        with self.assertNumQueries(0):
            rendered = render_to_string(template_name, {
                "comments": [],
                "review_summary": {},
                "tenant_base_path": "",
            })

        vision_position = rendered.index('id="vision-projects"')
        collaborations_position = rendered.index('id="collaborations"')
        blog_position = rendered.index('id="blog"')
        self.assertLess(vision_position, collaborations_position)
        self.assertLess(collaborations_position, blog_position)

        for url in self.external_urls:
            self.assertRegex(
                rendered,
                rf'href="{re.escape(url)}"[^>]*target="_blank"[^>]*rel="noopener noreferrer"',
            )
        self.assertIn('BLACKSCIENCE Technologies', rendered)
        self.assertNotIn('https://34.35.47.111:3000', rendered)

    def test_index_showcase_renders_before_blog_without_queries(self):
        self._assert_showcase("index.html")

    def test_welcome_showcase_renders_before_blog_without_queries(self):
        self._assert_showcase("welcome.html")


class TenantLivePollingTemplateTests(SimpleTestCase):
    def test_landing_cart_is_available_on_tenant_and_public_system_pages(self):
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        self.assertIn('id="landing-cart-button"', source)
        self.assertIn('class="fpc"', source)
        self.assertIn('class="fpc__aura"', source)
        self.assertNotIn('fpc__badge', source)
        self.assertIn("{% url 'api_public_landing_cart_button' %}", source)
        self.assertNotIn('{% if not is_tenant_system %}', source)

        behavior = (settings.BASE_DIR / 'static/js/landing-cart.js').read_text()
        self.assertIn("modes.push('shift','dash')", behavior)
        self.assertIn("modes.push('charge')", behavior)
        self.assertIn('el.dataset.ring', behavior)
        self.assertIn("resource:'landing-cart-button'", behavior)
        self.assertIn('minMs:5000', behavior)
        founder = (settings.BASE_DIR / 'templates/admin_only/founder_SAAS_system_control.html').read_text()
        self.assertIn("TenantSync.publish('landing-cart-button')", founder)

    def test_founder_cart_controls_use_dashboard_switch_and_card_styles(self):
        source = (settings.BASE_DIR / 'templates' / 'admin_only/founder_SAAS_system_control.html').read_text()
        panel = source[source.index('class="fc-priority-box fc-cart-panel"'):source.index('<!-- Metrics -->')]
        self.assertIn('fc-cart-panel', panel)
        self.assertIn('fc-cart-switch-track', panel)
        self.assertIn('fc-cart-effects-grid', panel)
        self.assertIn('id="landingCartSave"', panel)
        self.assertIn('.fc-cart-panel', source)

    def test_slider_image_edits_do_not_require_a_replacement_upload(self):
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        edit_flow = source[source.index('async function updateImage()'):source.index('function renderActiveImages()')]
        edit_form = source[source.index('function editImage(imageId)'):source.index('async function cancelImage(imageId)')]
        reset_flow = source[source.index('function resetImageForm()'):source.index('function renderActiveImages()')]
        self.assertIn("uploadInput.required = false", edit_form)
        self.assertIn("imageUploadHint').textContent = 'Optional", edit_form)
        self.assertIn("imageToEdit.cloudinary_url", edit_flow)
        self.assertIn("document.getElementById('imageUpload').required = true", reset_flow)

    def test_properties_page_receives_server_validated_owner_session_state(self):
        request = RequestFactory().get('/t/example/2/ABCDEFGHIJKLMNOPQRST/properties/?admin=direct')
        request.tenant = SimpleNamespace(schema_name='tenant_example', subdomain='example', id=2, tenant_key='ABCDEFGHIJKLMNOPQRST')
        with patch('core.views._tenant_base_path', return_value='/t/example/2/ABCDEFGHIJKLMNOPQRST'), patch(
            'service.views._has_owner_admin_access', return_value=True,
        ), patch('core.views.render', return_value=HttpResponse('ok')) as render:
            views.properties(request)
        context = render.call_args.args[2]
        self.assertTrue(context['owner_admin_authenticated'])
        self.assertEqual(context['tenant_base_path'], '/t/example/2/ABCDEFGHIJKLMNOPQRST')

    def test_properties_direct_access_returns_through_owner_login_without_bypassing_gate(self):
        properties = (settings.BASE_DIR / 'templates' / 'properties.html').read_text()
        system = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        self.assertIn('const OWNER_ADMIN_AUTHENTICATED_ON_LOAD = {{ owner_admin_authenticated|yesno:"true,false" }};', properties)
        self.assertIn('if (!OWNER_ADMIN_AUTHENTICATED_ON_LOAD) await refreshOwnerAdminSession(true);', properties)
        self.assertIn("returnUrl.searchParams.set('adminTarget', 'properties')", properties)
        self.assertIn("params.get('adminTarget') !== 'properties'", system)
        self.assertIn("getAdminTargetUrl('properties')", system)
        self.assertIn('Tap the 0 in RING-0 five times', system)
        self.assertIn('await refreshOwnerAdminSession(OWNER_ADMIN_AUTHENTICATED_ON_LOAD)', system)
        self.assertIn('openAdminDashboardDirect();', system[system.index('async function initializeTenantOwnerSystemGate'):])
        login_flow = system[system.index('async function submitAdminLogin'):system.index('// Debug function to check email status')]
        self.assertIn('openAdminDashboardDirect();', login_flow)
        self.assertNotIn("getAdminTargetUrl('system'", login_flow)

    def test_properties_direct_access_uses_server_session_check_not_client_preflight(self):
        system = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        direct_access = system[
            system.index('async function handleAdminPanelDirectAccess'):system.index('function unlockAdminLogin')
        ]
        self.assertIn("getAdminTargetUrl('properties')", direct_access)
        self.assertIn("'Verifying owner access'", direct_access)
        self.assertNotIn('hasOwnerAdminSession', direct_access)

        properties = (settings.BASE_DIR / 'templates' / 'properties.html').read_text()
        admin_check = properties[
            properties.index('function checkAdminAccess'):properties.index('function updateBackButtonText')
        ]
        self.assertIn('if (await hasOwnerAdminSession()) {', admin_check)
        initialization = properties[
            properties.index("document.addEventListener('DOMContentLoaded', async function()", properties.index('function checkAdminAccess')):
            properties.index('function startAdminUpdatesPolling')
        ]
        self.assertLess(initialization.index('checkAdminAccess();'), initialization.index('await loadProperties();'))

    def test_properties_admin_refresh_uses_all_real_pages_and_normalizes_legacy_values(self):
        properties = (settings.BASE_DIR / 'templates' / 'properties.html').read_text()
        self.assertIn('async function fetchAllPropertiesFromApi(firstPage = null)', properties)
        self.assertIn('firstPage.meta?.total_pages', properties)
        self.assertIn('page_size=100', properties)
        self.assertIn("String(property.status || '').trim().toLowerCase() === 'claimed'", properties)
        self.assertIn("|| Boolean(property.claimed_at || property.claimant_name)", properties)
        self.assertIn("Boolean(property.registration_number)", properties)
        self.assertIn("data:image/svg+xml", properties)
        load_flow = properties[
            properties.index('async function loadProperties({ allPages = false }'):properties.index('// Refresh UI after API-backed property changes')
        ]
        self.assertIn('const shouldLoadAll = allPages || document.getElementById', load_flow)
        self.assertIn('fetchAllPropertiesFromApi(firstPage)', load_flow)
        self.assertIn("classList.contains('active')) loadAdminProperties()", load_flow)
        self.assertIn('Preserve the last successfully loaded records if refresh fails.', load_flow)
        self.assertIn('const refreshed = await loadProperties({ allPages: true });', properties)

    def test_properties_view_defers_unneeded_assets_and_admin_table_rendering(self):
        properties = (settings.BASE_DIR / 'templates' / 'properties.html').read_text()
        self.assertNotIn('<script src="https://cdn.jsdelivr.net/npm/@supabase/supabase-js', properties)
        self.assertGreaterEqual(properties.count('loading="lazy" decoding="async"'), 5)
        admin_load = properties[
            properties.index('function loadAdminProperties()'):properties.index('function updateAdminStats()')
        ]
        self.assertIn('renderAdminTable(currentAdminTab)', admin_load)
        self.assertNotIn('renderAllAdminTables', properties)
        page_init = properties[
            properties.index("document.addEventListener('DOMContentLoaded', async function()", properties.index('function checkAdminAccess')):
            properties.index('function startAdminUpdatesPolling')
        ]
        self.assertIn('if (directAdminRequest) return;', page_init)
        self.assertIn('await loadProperties();', page_init)

    def test_browser_local_demo_script_is_discoverable_by_collectstatic(self):
        found = finders.find('js/public-timetable-demo.js')
        self.assertEqual(
            found,
            str(settings.BASE_DIR / 'mysite' / 'static' / 'js' / 'public-timetable-demo.js'),
        )

    def test_venue_picker_can_search_filter_and_prioritize_current_cohort(self):
        source = (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text() + (settings.BASE_DIR / 'templates' / 'timetable/_content.html').read_text()
        self.assertIn('id="vfVenueSearchToggle"', source)
        self.assertIn('id="vfVenueSearch"', source)
        self.assertIn('id="vfVenueStatusFilter"', source)
        self.assertIn('<option value="no-period">No kipindi</option>', source)
        self.assertIn('<option value="hakipo">Free - HAKIPO</option>', source)
        self.assertIn('recommendedForCurrentClass: ownClassHakipo', source)
        self.assertIn('priority: ownClassHakipo ? 0 : hakipo ? 1 : 2', source)
        self.assertIn('a.priority - b.priority', source)

    def test_system_dashboard_renders_browser_local_demo_timetable_in_page(self):
        from service.views import system_demo

        request = RequestFactory().get('/service/system/')
        request.session = {}
        request.tenant = SimpleNamespace(schema_name='public', name='UNI-COT')
        queries = []
        def record_query(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(record_query):
            response = system_demo(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(queries, [])
        rendered = response.content.decode()
        self.assertIn('id="timetableDashboardSection"', rendered)
        self.assertIn('timetable-reader', rendered)
        self.assertIn('not a published institutional timetable', rendered)
        self.assertIn("window.UniCotTimetable = (() =>", rendered)
        self.assertIn("window.UniCotDemoStorage.write(DEMO_STORAGE_KEY", rendered)
        self.assertIn('onclick="openTimetableShortcut()"', rendered)
        self.assertNotIn('id="scheduleManagementFrame"', rendered)

    def test_public_demo_put_is_rejected_without_database_access(self):
        request = RequestFactory().put('/api/timetable/state/', data=b'{"state":{}}', content_type='application/json')
        request.tenant = SimpleNamespace(schema_name='public')
        request.session = {}
        queries = []
        def record_query(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(record_query):
            response = views.api_timetable_state(request)
        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 400)
        self.assertIn('tenant workspace is required', json.loads(response.content)['error'])

    def test_public_founder_staff_can_manage_demo_but_anonymous_reader_cannot(self):
        from django.contrib.auth.models import AnonymousUser
        from service.views import system_demo

        request = RequestFactory().get('/service/system/')
        request.session = {}
        request.tenant = SimpleNamespace(schema_name='public', name='UNI-COT')
        request.user = AnonymousUser()
        queries = []
        def record_query(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(record_query):
            reader_response = system_demo(request)
        self.assertEqual(queries, [])
        reader = reader_response.content.decode()
        self.assertIn('timetable-reader', reader)

        request.user = get_user_model()(is_active=True, is_staff=True)
        queries = []
        with connection.execute_wrapper(record_query):
            founder_response = system_demo(request)
        self.assertEqual(queries, [])
        founder = founder_response.content.decode()
        self.assertIn('timetable-manager', founder)

        standalone_request = RequestFactory().get('/timetable/?demo=1')
        standalone_request.session = {}
        standalone_request.tenant = SimpleNamespace(schema_name='public')
        standalone_request.user = AnonymousUser()
        queries = []
        with connection.execute_wrapper(record_query):
            standalone_reader = views.timetable(standalone_request)
        self.assertEqual(queries, [])
        self.assertContains(standalone_reader, 'timetable-reader')

    def test_timetable_restoration_templates_keep_reader_safe_and_workflows_connected(self):
        templates = settings.BASE_DIR / 'templates'
        timetable_scripts = (templates / 'timetable/_scripts.html').read_text()
        timetable_styles = (templates / 'timetable/_styles.html').read_text()
        dashboard = (templates / 'system_index.html').read_text()
        founder = (templates / 'admin_only/founder_SAAS_system_control.html').read_text()
        owner = (templates / 'owner_dashboard.html').read_text()

        self.assertIn("if (!CAN_MANAGE) return;\n        if (DEMO_MODE)", timetable_scripts)
        self.assertIn("CAN_MANAGE ? window.UniCotDemoStorage.read", timetable_scripts)
        self.assertIn("ownerLink.href = 'https://uni-cot-mmt1.onrender.com/'", timetable_scripts)
        self.assertIn("title.textContent = 'Timetable not yet provided'", timetable_scripts)
        self.assertIn("workbook.SheetNames.find(n => n.toLowerCase().includes('student'))", timetable_scripts)
        self.assertIn('This workbook has no Students worksheet.', timetable_scripts)
        self.assertIn('parseNitExcelWorkbook(workbook, payload.source?.student_sheet_name || \'\')', timetable_scripts)
        self.assertIn('#timetableDashboardSection.timetable-reader #btnKipo', timetable_styles)
        self.assertIn('function switchUserTab(tabId, clickedTab)', dashboard)
        self.assertNotIn('const clickedTab = event.target', dashboard)
        self.assertIn("switchUserTab('users', this)", dashboard)
        self.assertIn('sliderImageLoadGeneration', dashboard)
        self.assertIn('candidate.onload', dashboard)
        self.assertIn('id="founderTimetableSelectedFile"', founder)
        self.assertIn('Uploading and saving workbook', founder)
        self.assertIn('id="founderWorkbookReviewDialog"', founder)
        self.assertIn('id="founderWorkbookSheetList"', founder)
        self.assertIn('id="founderStudentSheetSelect"', founder)
        self.assertIn('names.filter(function(name) { return !name.toLowerCase().includes(\'lecturer\'); })', founder)
        self.assertIn('Upload sent. Waiting for server validation, worksheet reduction and save', founder)
        self.assertIn('processing.worksheet_count_before', founder)
        self.assertIn("response.getResponseHeader('content-type')", founder)
        self.assertIn('id="founderWorkbookProgress"', founder)
        self.assertIn('X-Request-ID', (settings.BASE_DIR / 'mysite/core/views.py').read_text())
        self.assertIn('.fc-upload-status.is-success', founder)
        self.assertIn('.fc-upload-status.is-error', founder)
        self.assertIn('Academic timetable', owner)

        timetable_content = (templates / 'timetable/_content.html').read_text()
        self.assertNotIn('openCourseCatalogueBtn', timetable_content)
        self.assertNotIn('courseCatalogueDialog', timetable_content)
        self.assertNotIn('openCourseCatalogueBtn', timetable_scripts)
        self.assertNotIn('courseCatalogueDialog', timetable_scripts)
        owner_dashboard = (templates / 'owner_dashboard.html').read_text()
        self.assertIn('id="ownerCourseSearchPanel"', owner_dashboard)
        self.assertIn('id="ownerCourseSearch"', owner_dashboard)
        self.assertIn('id="ownerCourseResults"', owner_dashboard)

    def test_owner_course_search_suggests_cohort_names_and_lists_modules(self):
        owner_dashboard = (settings.BASE_DIR / 'templates' / 'owner_dashboard.html').read_text()
        self.assertIn('function groupOwnerCourseResults(courses)', owner_dashboard)
        self.assertIn('payload.cohort_suggestions', owner_dashboard)
        self.assertIn('escapeHtml(course.cohort)', owner_dashboard)
        self.assertIn('All listed modules will be published.', owner_dashboard)
        self.assertIn('Course name, module code or module name', owner_dashboard)
        self.assertIn('function filterOwnerCourseResults(query)', owner_dashboard)
        self.assertIn('visibleCourseCatalogueData[Number(button.dataset.courseIndex)]', owner_dashboard)
        self.assertIn('id="ownerCourseSearchProgress"', owner_dashboard)
        self.assertIn('@keyframes owner-course-search-spin', owner_dashboard)
        self.assertIn('url.searchParams.delete("q")', owner_dashboard)
        self.assertIn('filterOwnerCourseResults(query);', owner_dashboard)
        self.assertNotIn('loadOwnerCourseCatalogue(query, false)', owner_dashboard)

    def test_exam_pdf_success_status_says_download_started_not_still_downloading(self):
        timetable_script = (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text()
        self.assertIn('The browser download has started; check your Downloads', timetable_script)
        self.assertNotIn('is downloading.', timetable_script)

    def test_course_catalogue_uses_local_spreadsheet_reader_and_reports_load_errors(self):
        templates = settings.BASE_DIR / 'templates'
        vendor = settings.BASE_DIR / 'mysite/static/vendor/xlsx.full.min.js'
        self.assertTrue(vendor.is_file())
        self.assertEqual(
            finders.find('vendor/xlsx.full.min.js'),
            str(vendor),
        )

        dashboard = (templates / 'system_index.html').read_text()
        standalone = (templates / 'timetable.html').read_text()
        founder = (templates / 'admin_only/founder_SAAS_system_control.html').read_text()
        owner_dashboard = (templates / 'owner_dashboard.html').read_text()
        scripts = (templates / 'timetable/_scripts.html').read_text()
        styles = (templates / 'timetable/_styles.html').read_text()
        content = (templates / 'timetable/_content.html').read_text()
        for template in (dashboard, standalone, founder):
            self.assertIn("vendor/xlsx.full.min.js", template)
            self.assertNotIn('cdn.sheetjs.com', template)
        self.assertIn("if (!window.XLSX || typeof window.XLSX.read !== 'function')", scripts)
        self.assertIn('await init();', scripts)
        self.assertIn('state.timetableLoadError', scripts)
        self.assertNotIn('openCourseCatalogueBtn', content)
        self.assertNotIn('courseCatalogueDialog', content)
        self.assertNotIn('course-catalogue-dialog', styles)
        self.assertIn('id="ownerCourseSearchPanel"', owner_dashboard)
        self.assertIn('id="ownerCourseSearch"', owner_dashboard)
        self.assertIn('id="ownerCourseResults"', owner_dashboard)
        self.assertIn('loadOwnerCourseCatalogue', owner_dashboard)

    def test_schedule_management_uses_native_timetable_section(self):
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        section = source[source.index('id="timetableDashboardSection"'):source.index('<!-- Image Slider Container -->')]
        self.assertIn('{% include "timetable/_content.html" %}', section)
        self.assertIn('hidden', section)
        self.assertNotIn('id="scheduleManagementFrame"', source)
        self.assertNotIn('scheduleManagementFrame', source)
        self.assertNotIn('uni-cot-timetable-frame-height', source)
        opener = source[source.index('async function openScheduleManagement()'):source.index('async function openSystemSettings()')]
        self.assertLess(opener.index("ensureOwnerAdminSectionAccess('Schedule and Venue Management')"), opener.index('activateIntegratedTimetable(true, false)'))
        self.assertLess(opener.index('await timetable.setManagementAccess(true)'), opener.index('activateIntegratedTimetable(true, false)'))
        timetable_content = (settings.BASE_DIR / 'templates' / 'timetable' / '_content.html').read_text()
        timetable_scripts = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()
        self.assertIn('id="undoBtn"', timetable_content)
        self.assertIn('id="resetBtn"', timetable_content)
        self.assertIn('id="btnRestoreOriginalSchedule"', timetable_content)
        self.assertIn('function restoreOriginalSchedule()', timetable_scripts)
        self.assertIn("['permanent', 'temporary'].includes(clicked.swapType)", timetable_scripts)
        self.assertIn("classList.add('timetable-section-open')", source)
        self.assertIn("classList.remove('timetable-section-open'", source)

    def test_reset_parser_keeps_source_cohorts_but_selects_saved_course(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute timetable workbook parsing.')
        source = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()

        def extract_function(name):
            start = source.index(f'function {name}(')
            opening = source.index('{', start)
            depth = 0
            for index in range(opening, len(source)):
                if source[index] == '{': depth += 1
                elif source[index] == '}':
                    depth -= 1
                    if depth == 0: return source[start:index + 1]
            self.fail(f'Could not extract {name}()')

        functions = '\n'.join(extract_function(name) for name in (
            'splitCodeAndTitle', 'timetableDayName', 'parseNitExcelWorkbook',
            'resetCohortIdentity', 'selectConfiguredSchedulesForReset', 'configuredTimetableBaseline',
        ))
        reset_handler = source[source.index("resetBtn.addEventListener('click'"):source.index("const printTimetableBtn")]
        self.assertIn('schedules = parsed.schedules;', reset_handler)
        self.assertIn('schedules = selectConfiguredSchedulesForReset(schedules, configuredCourse, configuredCohort);', reset_handler)
        self.assertIn('configuredCourse = payload.data?.configured_course || configuredCourse;', reset_handler)
        xlsx_path = json.dumps(str(settings.BASE_DIR / 'mysite' / 'static' / 'vendor' / 'xlsx.full.min.js'))
        harness = f'''
const assert = require('node:assert/strict');
const XLSX = require({xlsx_path});
const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const DEFAULT_VENUES = [];
const TIME_SLOTS = Array.from({{ length: 14 }}, (_, index) => index);
const state = {{ institutionTitle: '' }};
'''
        scenario = r'''
const workbook = { SheetNames: ['students'], Sheets: { students: { '!ref': 'A1:C30', '!merges': [] } } };
const sheet = workbook.Sheets.students;
function put(row, column, value) { sheet[XLSX.utils.encode_cell({ r: row, c: column })] = { v: value }; }
put(0, 0, 'NATIONAL INSTITUTE OF TRANSPORT FIRST SEMESTER TIMETABLE 2026/2027');
put(1, 0, 'BAE (60)');
for (const [column, time] of [[1, '07:00-08:00'], [2, '08:00-09:00']]) put(2, column, time);
for (const [row, day] of [[3, 'Monday'], [6, 'Tuesday'], [9, 'Wednesday'], [12, 'Thursday'], [15, 'Friday'], [18, 'Saturday'], [21, 'Sunday']]) {
  put(row, 0, day);
  put(row, 1, row === 3 ? 'AEU 08101 Automobile Design' : '-x-');
  put(row, 2, '---');
  put(row + 1, 1, row === 3 ? 'Lecturer A' : '');
  put(row + 2, 1, row === 3 ? 'Room A' : '');
}
put(22, 1, 'Timetable generated with FET 7.12.1');
put(23, 0, 'back to the top');
put(24, 0, 'NATIONAL INSTITUTE OF TRANSPORT FIRST SEMESTER TIMETABLE 2026/2027');
put(25, 0, 'BAME (32)');
put(26, 1, '07:00-08:00');
put(26, 2, '08:00-09:00');
put(27, 0, 'Monday');
put(27, 1, 'AMU 08101 Helicopter Aerodynamics');
put(28, 1, 'Lecturer B');
put(29, 1, 'Room B');
const parsed = parseNitExcelWorkbook(workbook, 'students');
assert.deepEqual([...new Set(parsed.schedules.map(item => item.cohort))], ['BAE (60)', 'BAME (32)']);
assert.ok(parsed.schedules.some(item => item.cohort === 'BAE (60)' && item.code === 'AEU 08101'));
assert.ok(parsed.schedules.some(item => item.cohort === 'BAME (32)' && item.code === 'AMU 08101'));
const configuredCohortSchedules = selectConfiguredSchedulesForReset(parsed.schedules, {
  cohort: 'BAME (32)', modules: [{ code: 'AMU 08101', title: 'Helicopter Aerodynamics' }]
});
assert.deepEqual([...new Set(configuredCohortSchedules.map(item => item.cohort))], ['BAME (32)']);
assert.equal(configuredCohortSchedules.length, 1);
const secondModuleSchedule = { ...configuredCohortSchedules[0], id: 'imp-extra', code: 'AMU 08102', title: 'Aircraft Systems' };
const fullClass = [...parsed.schedules, secondModuleSchedule];
const configuredModuleSchedules = selectConfiguredSchedulesForReset(fullClass, {
  cohort: 'BAME (32)', code: 'AMU 08101', title: 'Helicopter Aerodynamics'
});
assert.equal(configuredModuleSchedules.length, 2);
assert.throws(() => selectConfiguredSchedulesForReset(parsed.schedules, { cohort: 'UNKNOWN' }), /no unique match/i);
const savedDefaults = configuredModuleSchedules.map(item => ({ ...item, duration: 2 }));
const resetDefaults = configuredTimetableBaseline({
  cohort: 'BAME (32)', modules: [
    { code: 'AMU 08101', title: 'Helicopter Aerodynamics' },
    { code: 'AMU 08102', title: 'Aircraft Systems' },
  ], default_schedules: savedDefaults,
});
assert.deepEqual(resetDefaults, savedDefaults);
resetDefaults[0].venue = 'Edited after publication';
assert.notEqual(savedDefaults[0].venue, 'Edited after publication');
assert.equal(configuredTimetableBaseline({ default_schedules: [] }), null);
assert.equal(configuredTimetableBaseline({
  cohort: 'BAME (32)', code: 'AMU 08101', title: 'Helicopter Aerodynamics',
  default_schedules: [savedDefaults[0]],
}), null);
assert.equal(configuredTimetableBaseline({
  cohort: 'BAME (32)', modules: [
    { code: 'AMU 08101', title: 'Helicopter Aerodynamics' },
    { code: 'AMU 08102', title: 'Aircraft Systems' },
  ], default_schedules: [savedDefaults[0]],
}), null);
console.log('multi-cohort footer parsing passed');
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + functions + '\n' + scenario],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('multi-cohort footer parsing passed', result.stdout)

    def test_timetable_parser_maps_sparse_excel_columns_to_hour_slots(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute timetable workbook parsing.')
        source = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()

        def extract_function(name):
            start = source.index(f'function {name}(')
            opening = source.index('{', start)
            depth = 0
            for index in range(opening, len(source)):
                if source[index] == '{': depth += 1
                elif source[index] == '}':
                    depth -= 1
                    if depth == 0: return source[start:index + 1]
            self.fail(f'Could not extract {name}()')

        functions = '\n'.join(extract_function(name) for name in (
            'splitCodeAndTitle', 'timetableDayName', 'parseNitExcelWorkbook',
        ))
        xlsx_path = json.dumps(str(settings.BASE_DIR / 'mysite' / 'static' / 'vendor' / 'xlsx.full.min.js'))
        harness = f'''
const assert = require('node:assert/strict');
const XLSX = require({xlsx_path});
const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const DEFAULT_VENUES = [];
const TIME_SLOTS = Array.from({{ length: 14 }}, (_, index) => index);
const state = {{ institutionTitle: '' }};
'''
        scenario = r'''
const sheet = { '!ref': 'A1:U6', '!merges': [{ s: { r: 3, c: 13 }, e: { r: 3, c: 14 } }] };
function put(row, column, value) { sheet[XLSX.utils.encode_cell({ r: row, c: column })] = { v: value }; }
put(0, 0, 'NATIONAL INSTITUTE OF TRANSPORT TIMETABLE');
put(1, 0, 'HDAE G (121)');
const times = ['07:00-08:00', '08:00-09:00', '09:00-10:00', '10:00-11:00', '11:00-12:00', '12:00-13:00', '13:00-14:00', '14:00-15:00', '15:00-16:00', '16:00-17:00', '17:00-18:00', '18:00-19:00', '19:00-20:00', '20:00-21:00'];
const physicalColumns = [1, 3, 5, 6, 7, 9, 11, 12, 13, 14, 15, 17, 19, 20];
physicalColumns.forEach((column, index) => put(2, column, times[index]));
put(3, 0, 'Monday');
put(3, 13, 'AET 08101 Sparse-column merged lesson');
put(3, 20, 'AET 08102 Last-hour lesson');
put(4, 13, 'Lecturer A');
put(5, 13, 'Room A');
const workbook = { SheetNames: ['students'], Sheets: { students: sheet } };
const parsed = parseNitExcelWorkbook(workbook, 'students');
const merged = parsed.schedules.find(item => item.code === 'AET 08101');
const lastHour = parsed.schedules.find(item => item.code === 'AET 08102');
assert.deepEqual([merged.startSlot, merged.duration], [8, 2]);
assert.deepEqual([lastHour.startSlot, lastHour.duration], [13, 1]);
assert.ok(parsed.schedules.every(item => item.startSlot >= 0 && item.startSlot + item.duration <= 14));
console.log('sparse timetable columns map to valid hour slots');
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + functions + '\n' + scenario],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('map to valid hour slots', result.stdout)

    def test_reset_preserves_permanent_switches_when_saved_cohort_was_collapsed(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute timetable switch preservation.')
        source = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()

        def extract_function(name):
            start = source.index(f'function {name}(')
            opening = source.index('{', start)
            depth = 0
            for index in range(opening, len(source)):
                if source[index] == '{': depth += 1
                elif source[index] == '}':
                    depth -= 1
                    if depth == 0: return source[start:index + 1]
            self.fail(f'Could not extract {name}()')

        functions = '\n'.join(extract_function(name) for name in (
            'resetCohortIdentity', 'overlayPermanentTimetableSwaps',
        ))
        harness = r'''
const assert = require('node:assert/strict');
'''
        scenario = r'''
const saved = [{
  id: 'saved-1', cohort: 'BAE (60)', code: 'AMU 08101', title: 'Helicopter Aerodynamics',
  day: 'Wednesday', startSlot: 5, originalDay: 'Monday', originalStartSlot: 1,
  swapType: 'permanent', swapPairId: 'pair-1',
}];
const uploaded = [{
  id: 'source-1', cohort: 'BAME (32)', code: 'AMU 08101', title: 'Helicopter Aerodynamics',
  day: 'Monday', startSlot: 1,
}];
const restored = overlayPermanentTimetableSwaps(uploaded, saved);
assert.equal(restored[0].cohort, 'BAME (32)');
assert.equal(restored[0].day, 'Wednesday');
assert.equal(restored[0].startSlot, 5);
assert.equal(restored[0].originalDay, 'Monday');
console.log('collapsed cohort permanent-switch preservation passed');
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + functions + '\n' + scenario],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('permanent-switch preservation passed', result.stdout)

    def test_timetable_restore_action_reverts_temporary_and_permanent_pairs(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute timetable restore behavior.')
        source = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()
        start = source.index('function restoreOriginalSchedule(')
        opening = source.index('{', start)
        depth = 0
        for index in range(opening, len(source)):
            if source[index] == '{': depth += 1
            elif source[index] == '}':
                depth -= 1
                if depth == 0:
                    restore_function = source[start:index + 1]
                    break
        else:
            self.fail('Could not extract restoreOriginalSchedule()')
        harness = r'''
const assert = require('node:assert/strict');
let CAN_MANAGE = true;
let state;
function pushHistory() {}
function persistData() {}
function render() {}
function closeModals() {}
function showToast() {}
'''
        scenarios = r'''
for (const swapType of ['temporary', 'permanent']) {
  state = { activeScheduleId: 'a', schedules: [
    { id: 'a', swapType, swapPairId: 'pair', day: 'Wednesday', startSlot: 4, originalDay: 'Monday', originalStartSlot: 2 },
    { id: 'b', swapType, swapPairId: 'pair', day: 'Monday', startSlot: 2, originalDay: 'Wednesday', originalStartSlot: 4 },
  ] };
  restoreOriginalSchedule();
  assert.equal(state.schedules[0].day, 'Monday');
  assert.equal(state.schedules[0].startSlot, 2);
  assert.equal(state.schedules[1].day, 'Wednesday');
  assert.equal(state.schedules[1].startSlot, 4);
  for (const item of state.schedules) {
    assert.equal(item.swapType, undefined);
    assert.equal(item.swapPairId, undefined);
    assert.equal(item.originalDay, undefined);
  }
}
console.log('temporary and permanent schedule restore passed');
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + restore_function + '\n' + scenarios],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('schedule restore passed', result.stdout)

    def test_timetable_navigation_permission_flow_executes_without_global_permission(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute the dashboard navigation functions.')
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        module_source = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()

        def extract_function(name):
            async_signature = f'async function {name}('
            signature = async_signature if async_signature in source else f'function {name}('
            start = source.index(signature)
            opening = source.index('{', start)
            depth = 0
            for index in range(opening, len(source)):
                if source[index] == '{':
                    depth += 1
                elif source[index] == '}':
                    depth -= 1
                    if depth == 0:
                        return source[start:index + 1]
            self.fail(f'Could not extract {name}()')

        functions = '\n'.join(extract_function(name) for name in (
            'openTimetableShortcut', 'openScheduleManagement', 'restoreTimetableReaderFromHistory',
        ))
        self.assertNotIn('hasOwnerAdminSession', extract_function('openTimetableShortcut'))
        self.assertIn('hasManagementAccess: () => CAN_MANAGE', module_source)
        harness = r'''
const assert = require('node:assert/strict');
let IS_OWNER_TENANT_CONTEXT = false;
let ownerSession = false;
let ownerGate = true;
let canManage = false;
let managerGranted = false;
let readerOpened = false;
let managementOpened = false;
let gateChecks = 0;
let noticeShown = false;
const calls = [];
const window = { UniCotTimetable: {
  hasManagementAccess: () => canManage,
  setManagementAccess: async (value) => { calls.push(['set', value]); managerGranted = value && (canManage || ownerSession); return managerGranted; },
  getManagementAccessError: () => 'Platform administrator authentication is required.'
} };
const document = { getElementById: (id) => id === 'timetablePermissionNotice'
  ? { set hidden(value) { noticeShown = !value; } }
  : id === 'timetablePermissionMessage' ? { set textContent(value) {} }
  : { classList: { remove() {} } } };
async function ensureOwnerAdminSectionAccess() { gateChecks++; return ownerGate; }
function activateIntegratedTimetable(edit) { calls.push(['open', edit]); if (edit) managementOpened = true; else readerOpened = true; }
let timetableHistoryNavigation = false;
'''
        scenarios = r'''
(async () => {
  // Public visitors open the integrated reader without an owner prompt or edit grant.
  await openTimetableShortcut();
  assert.equal(readerOpened, true); assert.equal(managerGranted, false); assert.equal(gateChecks, 0);

  // An authenticated tenant owner also stays a reader from the shortcut.
  readerOpened = false; IS_OWNER_TENANT_CONTEXT = true; ownerSession = true;
  await openTimetableShortcut();
  assert.equal(readerOpened, true); assert.equal(managerGranted, false);

  // The dedicated admin card gates access and enables management after authorization.
  readerOpened = false; ownerGate = true; calls.length = 0;
  await openScheduleManagement();
  assert.equal(gateChecks, 1); assert.equal(managementOpened, true);
  assert.equal(managerGranted, true); assert.equal(noticeShown, false);
  assert.deepEqual(calls[0], ['set', true]);
  assert.deepEqual(calls[1], ['open', true]);

  // A server-authorized platform admin bypasses the tenant-owner login gate.
  IS_OWNER_TENANT_CONTEXT = true; canManage = true; ownerSession = false; gateChecks = 0;
  await openScheduleManagement();
  assert.equal(gateChecks, 0); assert.equal(managerGranted, true);

  // A denied owner is stopped before the timetable is opened.
  ownerGate = false; canManage = false; managementOpened = false;
  await openScheduleManagement();
  assert.equal(managementOpened, false);

  // Browser history always restores the reader and explicitly revokes editing.
  managerGranted = true; canManage = true; readerOpened = false;
  await restoreTimetableReaderFromHistory();
  assert.equal(readerOpened, true); assert.equal(managerGranted, false);
  assert.equal(timetableHistoryNavigation, true);
  console.log('timetable navigation scenarios passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + functions + '\n' + scenarios],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('scenarios passed', result.stdout)

    def test_user_management_zoom_persists_and_updates_actual_css_variable(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute the dashboard zoom functions.')
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()

        def extract_function(name):
            start = source.index(f'function {name}(')
            opening = source.index('{', start)
            depth = 0
            for index in range(opening, len(source)):
                if source[index] == '{': depth += 1
                elif source[index] == '}':
                    depth -= 1
                    if depth == 0: return source[start:index + 1]
            self.fail(f'Could not extract {name}()')

        functions = '\n'.join(extract_function(name) for name in (
            'getUserManagementTableZoom', 'applyUserManagementTableZoom',
            'changeUserManagementTableZoom', 'initializeUserManagementTableZoom',
        ))
        harness = r'''
const assert = require('node:assert/strict');
const USER_MANAGEMENT_TABLE_ZOOM_KEY = 'user_management_table_zoom';
const values = new Map([['user_management_table_zoom', '0.76']]);
const styles = new Map();
const badge = { textContent: '' };
const localStorage = { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value) };
const document = { getElementById: id => id === 'userManagementSection' ? { style: { setProperty: (key, value) => styles.set(key, value) } } : id === 'userManagementTableZoomBadge' ? badge : null,
  documentElement: { style: { setProperty: (key, value) => styles.set(key, value) } } };
initializeUserManagementTableZoom();
assert.equal(styles.get('--user-table-zoom'), '0.76'); assert.equal(badge.textContent, '76%');
assert.equal(styles.get('--user-table-zoom-ratio'), '0.8636');
changeUserManagementTableZoom(0.08);
assert.equal(styles.get('--user-table-zoom'), '0.84'); assert.equal(badge.textContent, '84%');
assert.equal(styles.get('--user-table-zoom-ratio'), '0.9545');
assert.equal(values.get('user_management_table_zoom'), '0.84');
initializeUserManagementTableZoom(); assert.equal(styles.get('--user-table-zoom'), '0.84');
changeUserManagementTableZoom(-0.08); assert.equal(styles.get('--user-table-zoom'), '0.76');
changeUserManagementTableZoom(-5); assert.equal(styles.get('--user-table-zoom'), '0.68');
changeUserManagementTableZoom(5); assert.equal(styles.get('--user-table-zoom'), '1.00');
console.log('zoom persistence and synchronization passed');
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + functions],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('zoom persistence and synchronization passed', result.stdout)
        self.assertIn('--user-table-zoom-ratio', source)
        self.assertIn('font-size: calc(var(--user-table-font-base) * var(--user-table-zoom-ratio));', source)
        mobile_override = re.compile(
            r'@media\s*\(max-width:\s*768px\)\s*\{[^}]*#usersTab\s+\.user-table\s+(?:th|td)[^}]*'
            r'(?:font-size:\s*0\.82rem|padding:\s*9px\s+7px)', re.S,
        )
        self.assertIsNone(mobile_override.search(source))

    def test_owner_logout_revokes_client_management_and_posts_server_logout(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute the dashboard logout function.')
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        start = source.index('async function logoutAdmin(')
        opening = source.index('{', start)
        depth = 0
        for index in range(opening, len(source)):
            if source[index] == '{': depth += 1
            elif source[index] == '}':
                depth -= 1
                if depth == 0:
                    logout_function = source[start:index + 1]
                    break
        else:
            self.fail('Could not extract logoutAdmin()')
        auth_function = source[
            source.index('function ownerAdminIsAuthenticated('):
            source.index('\n}', source.index('function ownerAdminIsAuthenticated(')) + 2
        ]
        harness = r'''
const assert = require('node:assert/strict');
let OWNER_ADMIN_AUTHENTICATED_ON_LOAD = true;
let ownerAdminSessionState = { authenticated: true, owner: { id: 1 }, tenant: { id: 2 } };
let managementReset = false, logoutPosted = false, navigation = '';
const OWNER_ADMIN_API_BASE_URL = '/tenant/api';
const window = { UniCotTimetable: { setManagementAccess: async enabled => { managementReset = enabled === false; } } };
const document = {
  body: { classList: { contains: () => false } },
  getElementById: id => id === 'dashboardMenu' ? { style: {} } : { classList: { remove() {} } },
  querySelectorAll: () => [{ style: {} }]
};
function getCSRFToken() { return 'csrf'; }
async function fetch(url, options) { logoutPosted = url === '/tenant/api/owner-admin-logout/' && options.method === 'POST'; return { ok: true }; }
function tenantPathPrefix() { return ''; }
function navigateWithLoader(url) { navigation = url; }
function showTemporaryMessage() {}
'''
        scenario = r'''
(async () => {
  assert.equal(ownerAdminIsAuthenticated(), true);
  await logoutAdmin();
  assert.equal(managementReset, true);
  assert.equal(logoutPosted, true);
  assert.equal(OWNER_ADMIN_AUTHENTICATED_ON_LOAD, false);
  assert.equal(ownerAdminSessionState.authenticated, false);
  assert.equal(ownerAdminIsAuthenticated(), false);
  assert.equal(navigation, '/system/');
  console.log('owner logout revocation passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + auth_function + '\n' + logout_function + '\n' + scenario],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('owner logout revocation passed', result.stdout)

    def test_standalone_timetable_page_remains_available_and_protected(self):
        request = RequestFactory().get('/timetable/')
        queries = []
        def record_query(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(record_query):
            response = views.timetable(request)
        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['X-Frame-Options'], 'SAMEORIGIN')
        rendered = response.content.decode()
        self.assertIn('class="topbar">', rendered)
        self.assertIn('id="resetBtn" title="Reset non-permanent changes"', rendered)
        self.assertIn('id="btnRestoreOriginalSchedule"', rendered)
        self.assertIn('function restoreOriginalSchedule()', rendered)
        self.assertIn('Schedule restored to its original time.', rendered)
        self.assertNotIn('#timetableDashboardSection.timetable-manager.real-tenant #resetBtn{display:none!important}', rendered)
        admin_template = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        self.assertIn('id="adminTenantSlug" placeholder="Matched to your owner account" readonly', admin_template)
        self.assertIn("tenant_slug: IS_OWNER_TENANT_CONTEXT ? CURRENT_TENANT_SLUG : ''", admin_template)
        self.assertIn('Resolved from your owner account', admin_template)
        self.assertIn('id="cohortSearch"', rendered)
        self.assertIn('id="classSelect"', rendered)
        self.assertIn('#timetableDashboardSection.timetable-reader #btnKipo', rendered)
        self.assertNotIn('Read-only timetable.', rendered)
        self.assertIn(
            '#timetableDashboardSection.timetable-reader table.timetable tbody tr{ height: clamp(38px, 6vh, 46px) !important; }',
            rendered,
        )
        self.assertIn('overflow-y: auto', rendered)
        self.assertNotIn('reportTimetableFrameHeight', rendered)
        self.assertIn('id="printTimetableBtn"', rendered)
        self.assertIn('id="cohortHeading">BAE (54) • Week 1</div>', rendered)
        self.assertIn('#timetableDashboardSection.timetable-reader .sb-title{display:block;-webkit-line-clamp:unset!important;overflow:visible;text-overflow:clip;white-space:normal;overflow-wrap:anywhere}', rendered)
        self.assertIn('#timetableDashboardSection.timetable-reader .sb-lecturer,#timetableDashboardSection.timetable-reader .sb-venue{display:block!important;white-space:normal;overflow:visible;text-overflow:clip;overflow-wrap:anywhere}', rendered)
        self.assertIn('#timetableDashboardSection.timetable-reader .table-scroll{display:block;flex:0 0 auto;min-height:auto;overflow:visible}', rendered)
        self.assertNotIn('body.timetable-reader .table-scroll{display:block;flex:0 0 auto;min-height:auto;overflow-x:auto', rendered)
        self.assertIn('aria-label="Download timetable as PDF"', rendered)
        self.assertIn('⬇ Download PDF</button>', rendered)
        self.assertIn("resource: 'timetable-state'", rendered)
        self.assertIn('minMs: CAN_MANAGE ? 30000 : 5000', rendered)
        self.assertIn('examDownloadPanel', rendered)
        self.assertIn('data-exam-download="test1"', rendered)
        self.assertIn('data-exam-download="supplementary"', rendered)
        self.assertIn('exam_tt_seen_${examType}', rendered)
        self.assertIn('X-Client-Request-ID', rendered)
        self.assertIn('X-Exam-PDF-Request-ID', rendered)
        self.assertIn('Support reference:', rendered)
        self.assertIn("contentType.includes('application/pdf')", rendered)
        self.assertIn("button.setAttribute('aria-busy', 'true');", rendered)
        self.assertIn("button.removeAttribute('aria-busy');", rendered)
        self.assertIn('Preparing PDF… ', rendered)
        self.assertIn('id="examDownloadStatus" role="status" aria-live="polite"', rendered)
        self.assertIn('.exam-download-button[aria-busy="true"]::after', rendered)
        self.assertIn('@keyframes exam-download-spin', rendered)

        self.assertIn('expected_revision: stateRevision', rendered)
        self.assertIn('const overrides = new Map();', rendered)
        self.assertIn('overrides.get(key(item))?.shift()', rendered)
        self.assertIn("document.getElementById('cohortHeading').textContent = `${state.cohort} • ${state.week}`;", rendered)
        self.assertIn("const allCohorts = getAllCohorts();", rendered)
        self.assertIn("const select = document.getElementById('classSelect');", rendered)
        self.assertIn('id="managerCohortNav"', rendered)
        self.assertIn('function renderManagerCohortNav()', rendered)
        self.assertIn('function getNextPeriodForCohort(cohort)', rendered)
        self.assertIn("if (document.getElementById('managerCohortNav')) setInterval(renderManagerCohortNav, 60000);", rendered)
        self.assertIn('button.active.has-period-badge .cohort-nav-label{display:none}', rendered)
        self.assertIn('#printTimetableBtn{margin-left:auto;white-space:nowrap;height:24px;min-height:24px;padding:0 7px;font-size:.62rem;gap:3px;border-radius:6px}', rendered)
        self.assertIn('if (!REAL_TENANT || !window.TenantLive) return;', rendered)
        self.assertIn('<title>Academic Timetable</title>', rendered)
        self.assertIn('@page{size:A4 landscape;margin:0}', rendered)
        self.assertIn('#timetableDashboardSection .timetable-status-notice,#timetableDashboardSection .exam-download-panel,#timetableDashboardSection .drawer-overlay', rendered)
        self.assertIn('#timetableDashboardSection{padding:6mm!important}', rendered)
        self.assertIn('.schedule-block:not(.is-switched){border:1px solid #16875a!important;background:#def4e9!important}', rendered)
        self.assertIn('.schedule-block.is-switched{border:1px solid #7041c2!important;background:#eee7fc!important}', rendered)
        self.assertIn('#timetableDashboardSection .schedule-block.is-obtained,#timetableDashboardSection .schedule-block.is-temporary,#timetableDashboardSection .schedule-block.is-hakipo,#timetableDashboardSection .schedule-block.conflict-venue{display:none!important}', rendered)
        self.assertIn('window.addEventListener(\'resize\', () => {', rendered)
        self.assertIn(
            '#timetableDashboardSection #scheduleModal{ align-items: center !important; justify-content: center !important; padding: 12px !important; }',
            rendered,
        )

    def test_public_timetable_shortcut_uses_native_section_without_new_tab(self):
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        shortcut = source[source.index('class="timetable-shortcut"'):source.index('<!-- Image Slider Container -->')]
        self.assertIn('class="timetable-shortcut"', shortcut)
        self.assertIn('onclick="openTimetableShortcut()"', shortcut)
        self.assertNotIn('target="_blank"', shortcut)
        self.assertIn('position:sticky;top:calc(var(--system-header-height) + 8px)', shortcut)
        self.assertIn('header.getBoundingClientRect().height', source)
        self.assertNotIn('id="scheduleManagementFrame"', source)
        self.assertIn("title.textContent = 'No Class Timetable Selected'", (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text())
        self.assertIn("title.textContent = 'No Timetable Entries'", (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text())
        self.assertIn("title.textContent = 'Unable to Load Timetable'", (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text())
        self.assertIn('id="timetableRetryBtn"', (settings.BASE_DIR / 'templates' / 'timetable/_content.html').read_text())
        timetable_script = (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text()
        self.assertIn("state.timetableStatus = 'loading'", timetable_script)
        self.assertIn("title.textContent = 'Loading timetable'", timetable_script)
        self.assertIn("Unable to load the timetable. Use Retry to try again.", timetable_script)

    def test_dashboard_timetable_areas_explain_missing_source_and_cohort(self):
        source = (settings.BASE_DIR / 'templates' / 'admin_only' / 'founder_SAAS_system_control.html').read_text()
        owner = (settings.BASE_DIR / 'templates' / 'owner_dashboard.html').read_text()
        self.assertIn('Timetable source not uploaded.', source)
        self.assertIn('Upload the student teaching timetable', source)
        self.assertIn('id="founderTimetableRetry"', source)
        self.assertIn('Unable to update the timetable source:', source)
        self.assertIn('Select Your Class Timetable', owner)
        self.assertIn('No Timetable Entries Yet', owner)
        self.assertIn('owner_timetable_cohort_selected', owner)
        self.assertIn('owner_timetable_has_entries', owner)

    def test_manager_timetable_shows_cohort_status_navigation_as_in_stable_branch(self):
        rendered = views.timetable(RequestFactory().get('/timetable/?demo=1')).content.decode()
        content = (settings.BASE_DIR / 'templates' / 'timetable' / '_content.html').read_text()
        self.assertIn('id="cohortHeading"', content)
        self.assertIn('id="managerCohortNav"', content)
        self.assertIn('aria-label="Timetable cohorts and next period status"', content)
        self.assertIn('function renderManagerCohortNav()', rendered)
        self.assertNotIn('id="cohortOverview"', content)
        self.assertNotIn('id="selectedCohortPeriod"', content)

    def test_public_demo_timetable_renders_read_only_sample_and_local_save_guard(self):
        request = RequestFactory().get('/timetable/?demo=1')
        queries = []
        def record_query(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)
        with connection.execute_wrapper(record_query):
            response = views.timetable(request)
        self.assertEqual(response.status_code, 200)
        rendered = response.content.decode()
        self.assertEqual(queries, [])
        component = (settings.BASE_DIR / 'templates' / 'timetable/_content.html').read_text()
        styles = (settings.BASE_DIR / 'templates' / 'timetable/_styles.html').read_text()
        scripts = (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text()
        rendered += component + styles + scripts
        self.assertIn('id="examDownloadPanel"', rendered)
        self.assertIn('id="demoTest1Download"', rendered)
        self.assertIn('href="/service/api/demo/exam-pdf/test1/"', rendered)
        self.assertIn('download="DEMO_TEST01_BAE65_SAMPLE.pdf"', rendered)
        self.assertIn('Examination timetables', rendered)
        panel = rendered[rendered.index('<section class="exam-download-panel"'):rendered.index('</section>', rendered.index('<section class="exam-download-panel"'))]
        self.assertIn('>Test 01</a>', panel)
        self.assertIn('>Test 02</button>', panel)
        self.assertIn('>UE</button>', panel)
        self.assertNotIn('SAMPLE</span>', panel)
        self.assertNotIn('Synthetic preview only.', panel)
        self.assertIn('class="timetable-component timetable-reader', rendered)
        self.assertIn('#timetableDashboardSection.timetable-manager .controls-bar > .control-pill{display:none!important}', rendered)
        self.assertIn('#timetableDashboardSection.timetable-manager .controls-bar{display:flex;justify-content:flex-end}', rendered)
        self.assertIn('#timetableDashboardSection.timetable-manager .controls-bar > .btn{height:24px!important;min-height:24px;padding:0 7px!important;font-size:.62rem!important;', rendered)
        self.assertIn('justify-content: flex-end;', rendered)
        self.assertNotIn('reportTimetableFrameHeight', rendered)
        self.assertIn('#timetableDashboardSection.timetable-manager table.timetable tbody tr{height:auto!important}', rendered)
        self.assertIn('#timetableDashboardSection.timetable-manager .schedule-block{height:auto!important;', rendered)
        controls = rendered[rendered.index('<div class="controls-bar">'):rendered.index('</div>\n  </header>')]
        self.assertIn('<button class="btn btn-venue" id="openVenuePanelBtn">', controls)
        self.assertIn('<span>venue</span>', controls)
        self.assertNotIn('<div class="bottom-action-bar">', rendered)
        self.assertNotIn('window.parent.postMessage', rendered)
        self.assertIn('id="institutionSubtitle"', rendered)
        self.assertIn('institutionSubtitle.textContent = formatInstitutionSubtitle(state.institutionTitle)', rendered)
        self.assertIn('#timetableDashboardSection .brand-title p{ display: block; font-size: 0.58rem; line-height: 1.15; }', rendered)
        self.assertNotIn('#timetableDashboardSection .brand-title p{ display: none; }', rendered)
        self.assertIn('<div class="brand">', rendered)
        self.assertIn('const DEMO_MODE = true;', rendered)
        self.assertIn("public-timetable-demo.js", rendered)
        self.assertIn('window.UniCotDemoStorage.write(DEMO_STORAGE_KEY', rendered)
        self.assertIn('changes are saved only in this browser', rendered)
        demo_save = rendered[rendered.index('function persistData()'):rendered.index('function pushHistory()')]
        self.assertIn('if (DEMO_MODE)', demo_save)
        self.assertIn('window.UniCotDemoStorage.write(DEMO_STORAGE_KEY', demo_save)
        self.assertIn('return;', demo_save)
        init_data = rendered[rendered.index('async function initData()'):rendered.index('function addClassInVenue(')]
        demo_init = init_data[:init_data.index('const response = await fetch(API_URL')]
        self.assertIn('window.UniCotDemoStorage.read(DEMO_STORAGE_KEY)', demo_init)
        self.assertIn('if (DEMO_MODE)', demo_init)
        self.assertIn('return;', demo_init)
        self.assertNotIn('fetch(API_URL', demo_init)

    def test_change_venue_targets_existing_schedule_and_keeps_add_flow_separate(self):
        template = (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text()
        confirm = template[template.index('function confirmVenue()'):template.index('function openVenueDrawer(')]
        add_flow = template[template.index('function finishAdd('):template.index('// ---- "Venues we took"')]
        self.assertIn('venuePick.editScheduleId', confirm)
        self.assertIn('state.schedules.find(item => item.id === venuePick.editScheduleId)', confirm)
        self.assertIn('schedule.venue = venuePick.venue;', confirm)
        self.assertIn('schedule.needsVenue = false;', confirm)
        self.assertIn('schedule.venueObtained = true;', confirm)
        self.assertIn('persistData();', confirm)
        self.assertNotIn('state.schedules.push', confirm)
        self.assertIn('addClassInVenue(c)', add_flow)
        self.assertIn('state.schedules.push(base)', template)

    def test_shared_live_client_is_small_and_all_tenant_pages_include_it(self):
        live_path = settings.BASE_DIR / "static" / "js" / "tenant-live.js"
        self.assertLess(live_path.stat().st_size, 3 * 1024)
        for template_name in ("system_index.html", "groups.html", "external_tables.html", "properties.html"):
            source = (settings.BASE_DIR / "templates" / template_name).read_text()
            self.assertIn("js/tenant-live.js", source)
            self.assertIn("js/tenant-live-socket.js", source)

    def test_tenant_pages_register_only_recursive_live_resources(self):
        system = (settings.BASE_DIR / "templates" / "system_index.html").read_text()
        groups = (settings.BASE_DIR / "templates" / "groups.html").read_text()
        external = (settings.BASE_DIR / "templates" / "external_tables.html").read_text()
        properties = (settings.BASE_DIR / "templates" / "properties.html").read_text()
        for resource in ("slider-images", "countdown-cards", "members", "groups"):
            self.assertIn(f"resource: '{resource}'", system)
        self.assertIn("resource: 'members'", groups)
        self.assertIn("resource: 'groups'", groups)
        self.assertIn("resource: 'table-records'", external)
        self.assertIn("resource: 'properties'", properties)
        self.assertIn("resource: 'signup-setting'", system)
        self.assertIn("js/tenant-live-socket.js", system)
        socket_source = (settings.BASE_DIR / "static" / "js" / "tenant-live-socket.js").read_text()
        self.assertIn("new WebSocket(scheme + '//' + window.location.host + path)", socket_source)
        self.assertIn("window.TenantLive.refreshNow(message.resource)", socket_source)
        self.assertNotIn("setInterval", external[external.index("function startExternalTablesRefreshTimer"):external.index("function renderTablesList")])
        self.assertNotIn("setInterval", properties[properties.index("function startAdminUpdatesPolling"):properties.index("function stopAdminUpdatesPolling")])


class MockTimetableStateApiTests(SimpleTestCase):
    """Mock-based API checks; these tests do not prove database behavior."""

    source = {'filename': 'founder.xlsx', 'student_sheet_name': 'students', 'url': '/private/founder.xlsx', 'version': 4}

    def _tenant(self):
        return SimpleNamespace(schema_name='tenant_a', owner_id=12, is_active=True)

    def _exam_sources(self):
        return {
            key: {'type': key, 'filename': None, 'version': 0, 'uploaded_at': None, 'has_file': False}
            for key, _label in FounderExamTimetableSource.TYPE_CHOICES
        }

    def test_mock_based_reader_put_is_rejected(self):
        """Mock-based authorization check; it does not exercise the database."""
        request = RequestFactory().put('/t/tenant/1/key/api/timetable/state/', data=b'{}')
        request.tenant = self._tenant()
        request.session = {'service_user': {'user_type': 'member', 'owner_id': 12}}
        with patch('service.views._has_owner_admin_access', return_value=False):
            response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 403)

    def test_mock_based_unauthenticated_put_is_rejected(self):
        """Mock-based unauthenticated check; it does not exercise the database."""
        request = RequestFactory().put('/t/tenant/1/key/api/timetable/state/', data=b'{}')
        request.tenant = self._tenant()
        request.session = {}
        with patch('service.views._has_owner_admin_access', return_value=False):
            response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 403)

    def test_mock_based_malformed_and_invalid_utf8_json_are_rejected(self):
        """Mock-based payload checks; they do not exercise the database."""
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_founder_timetable_source_payload', return_value=self.source
        ):
            for body in (b'{', b'\xff'):
                request = RequestFactory().put(
                    '/t/tenant/1/key/api/timetable/state/', data=body,
                    content_type='application/json',
                )
                request.tenant = self._tenant()
                request.session = {'service_user': {'user_type': 'owner', 'owner_id': 12}}
                with self.subTest(body=body):
                    response = views.api_timetable_state(request)
                    self.assertEqual(response.status_code, 400)
                    self.assertFalse(json.loads(response.content)['success'])

    def test_mock_based_stale_expected_revision_is_rejected(self):
        """Mock-based stale revision check; it does not prove row locking."""
        state_row = SimpleNamespace(revision=8)
        manager = Mock()
        manager.select_for_update.return_value.get_or_create.return_value = (state_row, False)
        body = json.dumps({
            'expected_revision': 7,
            'source_version': self.source['version'],
            'state': {'schedules': [{'id': 'imp-1', 'day': 'Monday', 'startSlot': 0, 'duration': 1}], 'published': False},
        })
        request = RequestFactory().put(
            '/t/tenant/1/key/api/timetable/state/', data=body,
            content_type='application/json',
        )
        request.tenant = self._tenant()
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': 12}}
        query_context, queries = capture_queries()
        with query_context, patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_founder_timetable_source_payload', return_value=self.source
        ), patch.object(views.TenantTimetableState, 'objects', manager), patch.object(
            views.transaction, 'atomic', return_value=nullcontext()
        ):
            response = views.api_timetable_state(request)
        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['revision'], 8)
        manager.select_for_update.return_value.get_or_create.assert_called_once()

    def test_mock_based_reader_get_hides_founder_url_and_stale_state(self):
        """Mock-based tenant privacy check; it does not exercise schema isolation."""
        state_row = SimpleNamespace(
            state={'published': True, 'schedules': [{'id': 'imp-1'}]},
            source_version=3, revision=2,
        )
        manager = Mock()
        manager.filter.return_value.first.return_value = state_row
        request = RequestFactory().get('/t/tenant/1/key/api/timetable/state/')
        request.tenant = self._tenant()
        request.session = {'service_user': {'user_type': 'member', 'owner_id': 12}}
        query_context, queries = capture_queries()
        with query_context, patch.object(views, 'schema_context', return_value=nullcontext()), patch.object(
            views, '_founder_timetable_source_payload', return_value=self.source
        ), patch('exams.services.exam_sources_metadata', return_value=self._exam_sources()), patch.object(
            views.TenantTimetableState, 'objects', manager
        ), patch(
            'service.views._has_owner_admin_access', return_value=False
        ):
            response = views.api_timetable_state(request)
        payload = json.loads(response.content)
        self.assertEqual(queries, [])
        self.assertNotIn('url', payload['source'])
        self.assertEqual(payload['timetable_status'], 'owner_setup')
        self.assertIsNone(payload['data'])

    def test_mock_based_public_reader_get_hides_founder_url(self):
        """Mock-based public privacy check; it does not exercise the database."""
        request = RequestFactory().get('/api/timetable/state/')
        request.tenant = None
        request.session = {}
        with patch.object(views, 'schema_context', return_value=nullcontext()), patch.object(
            views, '_founder_timetable_source_payload', return_value=self.source
        ), patch('exams.services.exam_sources_metadata', return_value=self._exam_sources()), patch(
            'service.views._has_owner_admin_access', return_value=False
        ):
            response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('url', json.loads(response.content)['source'])

    def test_mock_based_reader_get_exposes_supplementary_metadata_and_versioned_etag(self):
        sources = self._exam_sources()
        first_request = RequestFactory().get('/api/timetable/state/')
        first_request.tenant = None
        first_request.session = {}
        with patch.object(views, 'schema_context', return_value=nullcontext()), patch.object(
            views, '_founder_timetable_source_payload', return_value=None
        ), patch('exams.services.exam_sources_metadata', return_value=sources):
            first = views.api_timetable_state(first_request)
        first_payload = json.loads(first.content)
        self.assertEqual(
            set(first_payload['exam_sources']),
            {'test1', 'test2', 'ue', 'supplementary'},
        )
        supplementary = first_payload['exam_sources']['supplementary']
        self.assertFalse(supplementary['has_file'])
        self.assertIsNone(supplementary['filename'])
        self.assertEqual(supplementary['version'], 0)

        sources['supplementary'].update(
            filename='supplementary.xlsx', version=2,
            uploaded_at='2027-01-01T00:00:00+00:00', has_file=True,
        )
        second_request = RequestFactory().get('/api/timetable/state/')
        second_request.tenant = None
        second_request.session = {}
        with patch.object(views, 'schema_context', return_value=nullcontext()), patch.object(
            views, '_founder_timetable_source_payload', return_value=None
        ), patch('exams.services.exam_sources_metadata', return_value=sources):
            second = views.api_timetable_state(second_request)
        second_payload = json.loads(second.content)
        self.assertEqual(
            second_payload['exam_sources']['supplementary'],
            {
                'type': 'supplementary',
                'filename': 'supplementary.xlsx',
                'version': 2,
                'uploaded_at': '2027-01-01T00:00:00+00:00',
                'has_file': True,
            },
        )
        self.assertNotEqual(first['ETag'], second['ETag'])

    def test_tenant_owner_gets_same_origin_workbook_endpoint_not_cloudinary_url(self):
        manager = Mock()
        manager.filter.return_value.first.return_value = None
        request = RequestFactory().get('/t/tenant-a/4/key/api/timetable/state/')
        request.tenant = SimpleNamespace(
            schema_name='tenant_a', owner_id=12, is_active=True,
            subdomain='tenant-a', id=4, tenant_key='key',
        )
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': 12}}
        query_context, queries = capture_queries()
        with query_context, patch.object(views, 'schema_context', return_value=nullcontext()), patch.object(
            views, '_founder_timetable_source_payload', return_value=self.source
        ), patch('exams.services.exam_sources_metadata', return_value=self._exam_sources()), patch.object(
            views.TenantTimetableState, 'objects', manager
        ), patch('service.views._has_owner_admin_access', return_value=True):
            response = views.api_timetable_state(request)
        self.assertEqual(queries, [])
        source = json.loads(response.content)['source']
        self.assertEqual(source['url'], '/t/tenant-a/4/key/api/timetable/source-file/')


class TenantTimetableSourceFileAccessTests(SimpleTestCase):
    def _exam_sources(self):
        return {
            key: {'type': key, 'filename': None, 'version': 0, 'uploaded_at': None, 'has_file': False}
            for key, _label in FounderExamTimetableSource.TYPE_CHOICES
        }

    def test_only_the_current_tenant_owner_can_download_the_shared_workbook(self):
        request = RequestFactory().get('/api/timetable/source-file/')
        request.tenant = SimpleNamespace(schema_name='tenant_a', owner_id=12, is_active=True)
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': 12}}
        file_handle = tempfile.SpooledTemporaryFile()
        file_handle.write(b'xlsx-data')
        file_handle.seek(0)
        source = SimpleNamespace(
            file=SimpleNamespace(name='private_workbooks/source.xlsx', open=Mock(return_value=file_handle)),
            original_filename='institution timetable.xlsx',
        )
        manager = Mock()
        manager.filter.return_value.first.return_value = source
        query_context, queries = capture_queries()
        with query_context, patch.object(
            views, 'schema_context', return_value=nullcontext()
        ), patch.object(FounderTimetableSource, 'objects', manager), patch(
            'service.views._has_owner_admin_access', return_value=True
        ):
            response = views.api_tenant_timetable_source_file(request)
        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(b''.join(response.streaming_content), b'xlsx-data')

    def test_non_owner_cannot_retrieve_source_file(self):
        request = RequestFactory().get('/api/timetable/source-file/')
        request.tenant = SimpleNamespace(schema_name='tenant_a', owner_id=12, is_active=True)
        request.session = {'service_user': {'user_type': 'member', 'owner_id': 12}}
        query_context, queries = capture_queries()
        with query_context, patch('service.views._has_owner_admin_access', return_value=False):
            response = views.api_tenant_timetable_source_file(request)
        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 403)

    def test_mock_based_reader_get_returns_304_for_matching_etag(self):
        """Mock-based ETag check; it does not exercise persistence."""
        manager = Mock()
        manager.filter.return_value.first.return_value = None
        request = RequestFactory().get('/api/timetable/state/')
        request.tenant = None
        request.session = {}
        with patch.object(views, 'schema_context', return_value=nullcontext()), patch.object(
            views, '_founder_timetable_source_payload', return_value=None
        ), patch('exams.services.exam_sources_metadata', return_value=self._exam_sources()), patch.object(
            views.TenantTimetableState, 'objects', manager
        ):
            first = views.api_timetable_state(request)
            repeated_request = RequestFactory().get(
                '/api/timetable/state/', HTTP_IF_NONE_MATCH=first['ETag'],
            )
            repeated_request.tenant = None
            repeated_request.session = {}
            second = views.api_timetable_state(repeated_request)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 304)


class HealthEndpointTests(CacheIsolationMixin, TestCase):
    def test_healthz_makes_no_database_queries_or_session_cookie(self):
        with self.assertNumQueries(0):
            response = self.client.get('/healthz/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'ok')
        self.assertNotIn('sessionid', response.cookies)

    def test_readyz_checks_database_and_cache_without_session_cookie(self):
        # django-tenants activates the public schema before readyz performs
        # its single database probe.
        with self.assertNumQueries(2):
            response = self.client.get('/readyz/')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ready'])
        self.assertNotIn('sessionid', response.cookies)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "health-tests"}})
    @patch.dict('os.environ', {'REDIS_URL': 'redis://localhost:6379/0'}, clear=False)
    def test_readyz_reports_unhealthy_when_cache_probe_fails(self):
        with patch('mysite.health.cache.get', return_value=None):
            response = self.client.get('/readyz/')

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()['ready'])


class ProvisionTickEndpointTests(CacheIsolationMixin, SimpleTestCase):
    @patch.dict('os.environ', {'PROVISION_TICK_ALLOW_QUERY_TOKEN': 'false'}, clear=False)
    def test_provision_tick_is_404_when_disabled(self):
        response = self.client.get('/internal/provision-tick/?token=secret')

        self.assertEqual(response.status_code, 404)

    @patch.dict('os.environ', {'PROVISION_TICK_ALLOW_QUERY_TOKEN': 'true', 'PROVISION_TICK_TOKEN': 'secret'}, clear=False)
    @patch('customers.provisioning.start_provisioner')
    @patch('customers.provisioning.kick_provisioner')
    def test_provision_tick_accepts_valid_token(self, kick_mock, start_mock):
        response = self.client.get('/internal/provision-tick/?token=secret')

        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()['accepted'])
        start_mock.assert_called_once()
        kick_mock.assert_called_once()

    @patch.dict('os.environ', {'PROVISION_TICK_ALLOW_QUERY_TOKEN': 'true', 'PROVISION_TICK_TOKEN': 'secret'}, clear=False)
    def test_provision_tick_rejects_invalid_token(self):
        response = self.client.get('/internal/provision-tick/?token=wrong')

        self.assertEqual(response.status_code, 401)


class CachedJsonResponseTests(SimpleTestCase):
    def test_matching_etag_returns_not_modified_without_building_payload(self):
        factory = RequestFactory()
        first = views._cached_json_response(
            factory.get('/api/properties/'), 'etag-test', lambda: {'success': True}
        )
        etag = first['ETag']
        response = views._cached_json_response(
            factory.get('/api/properties/', HTTP_IF_NONE_MATCH=etag),
            'etag-test',
            lambda: self.fail('payload builder must not run for a matching ETag'),
        )

        self.assertEqual(response.status_code, 304)
        self.assertEqual(response['ETag'], etag)
        cache.clear()


class PaginationTests(SimpleTestCase):
    def test_page_size_is_capped_at_one_hundred(self):
        request = RequestFactory().get('/api/users/?page_size=1000')

        page, meta = views._paginate_queryset(request, list(range(101)))

        self.assertEqual(len(page.object_list), 100)
        self.assertEqual(meta['page_size'], 100)
        self.assertEqual(meta['total_pages'], 2)


class ApiErrorResponseTests(SimpleTestCase):
    def test_unexpected_api_error_does_not_include_exception_details(self):
        response = views._unexpected_api_error()

        self.assertEqual(response.status_code, 500)
        self.assertJSONEqual(
            response.content,
            {'success': False, 'error': 'Unable to complete this request. Please try again later.'},
        )


class SharedRateLimitTests(CacheIsolationMixin, SimpleTestCase):
    def test_limit_is_not_stored_in_the_session(self):
        request = RequestFactory().post('/', REMOTE_ADDR='203.0.113.10')

        self.assertFalse(is_rate_limited(request, 'test', limit=2, window_seconds=60, account='User@Example.com'))
        self.assertFalse(is_rate_limited(request, 'test', limit=2, window_seconds=60, account='user@example.com'))
        self.assertTrue(is_rate_limited(request, 'test', limit=2, window_seconds=60, account='user@example.com'))
        self.assertFalse(hasattr(request, 'session'))

    @override_settings(TRUSTED_PROXY_IPS=('127.0.0.1',))
    def test_client_ip_uses_forwarded_address_only_from_trusted_proxy(self):
        proxied_request = RequestFactory().get(
            '/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR='198.51.100.23, 127.0.0.1',
        )
        direct_request = RequestFactory().get(
            '/',
            REMOTE_ADDR='198.51.100.99',
            HTTP_X_FORWARDED_FOR='198.51.100.23',
        )

        self.assertEqual(client_ip(proxied_request), '198.51.100.23')
        self.assertEqual(client_ip(direct_request), '198.51.100.99')


class MemberPollingTemplateTests(SimpleTestCase):
    def test_dashboard_mobile_navigation_exposes_and_enforces_open_state(self):
        for template_name, menu_id, sidebar_id, threshold, class_name, inert_expression in (
            ('owner_dashboard.html', 'mb', 'sb', '720px', 'open', 'sb.inert = !sb.classList.contains'),
            ('member_dashboard.html', 'mb', 'sb', '720px', 'open', 'sb.inert = !sb.classList.contains'),
            (
                'admin_only/founder_SAAS_system_control.html', 'fc-menu-btn',
                'fc-sidebar', '820px', 'is-open',
                'sidebar.inert = !sidebar.classList.contains',
            ),
        ):
            source = (settings.BASE_DIR / 'templates' / template_name).read_text()
            self.assertIn(f'aria-controls="{sidebar_id}" aria-expanded="false"', source)
            self.assertIn(f'matchMedia("(max-width: {threshold})")', source)
            self.assertIn(inert_expression, source)
            self.assertIn('aria-expanded', source)
            self.assertIn('mb.focus();' if menu_id == 'mb' else 'menuBtn.focus();', source)
            self.assertIn(f'classList.toggle("{class_name}", isOpen)', source)

    def test_shared_dashboard_typography_does_not_scale_by_viewport_width(self):
        base_source = (settings.BASE_DIR / 'templates' / 'base.html').read_text()
        self.assertNotIn('font-size: clamp(0.7rem, 1vw, 2rem);', base_source)
        self.assertIn('font-size: 1rem;', base_source)
        self.assertIn('button, input, textarea, select, table {\n            font-size: inherit;', base_source)

    def test_owner_login_confirms_tenant_session_before_redirecting(self):
        system_source = (settings.BASE_DIR / 'templates/system_index.html').read_text()
        login_flow = system_source[
            system_source.index('async function submitAdminLogin()'):
            system_source.index('// Debug function to check email status')
        ]

        self.assertIn("/api/owner-admin-session/", login_flow)
        self.assertIn("sessionResult.authenticated !== true", login_flow)
        self.assertLess(login_flow.index("sessionResult.authenticated !== true"), login_flow.index("navigateWithLoader(targetUrl"))

    def test_public_live_updates_subscribe_without_extra_startup_wait(self):
        system_source = (settings.BASE_DIR / 'templates/system_index.html').read_text()
        self.assertIn("document.addEventListener('DOMContentLoaded', startAllAutoRefresh);", system_source)
        self.assertNotIn('Wait 1 second before starting auto-refresh', system_source)

    def test_member_pollers_are_tenant_safe_and_back_off_on_access_errors(self):
        groups_source = (settings.BASE_DIR / 'templates/groups.html').read_text()
        system_source = (settings.BASE_DIR / 'templates/system_index.html').read_text()

        self.assertIn('const API_BASE_URL = TENANT_BASE_PATH ?', groups_source)
        self.assertIn('function handleMemberPollingError(error)', groups_source)
        self.assertIn('if (![401, 403, 429].includes(status)) return true;', groups_source)
        self.assertIn('Too many requests, retrying shortly.', groups_source)
        self.assertIn('const delay = Math.max(30000, (error.retryAfter || 30) * 1000);', groups_source)
        self.assertIn("window.TenantLive.refreshNow('members');", groups_source)

        self.assertIn('const FAST_REFRESH_MS = 30000;', system_source)
        self.assertIn('usersPollingDisabled = true', system_source)
        self.assertIn('error.retryAfter', system_source)
        self.assertIn('window.setTimeout(pollUsers, usersPollingDelay)', system_source)

    def test_system_startup_does_not_request_owner_directory_for_public_visitors(self):
        system_source = (settings.BASE_DIR / 'templates/system_index.html').read_text()

        self.assertNotIn('src="{{ STATIC_PREFIX }}time_table.jpg"', system_source)
        self.assertIn("src=\"{% static 'UNI-COT.png' %}\"", system_source)
        self.assertIn('if (OWNER_ADMIN_AUTHENTICATED_ON_LOAD) {\n      publicStartupLoads.push(loadUserData({ silent: true }));', system_source)
        self.assertIn('member system page must not request it', system_source)

    def test_member_directory_has_explicit_states_and_tenant_tab_sync(self):
        groups_source = (settings.BASE_DIR / 'templates/groups.html').read_text()
        system_source = (settings.BASE_DIR / 'templates/system_index.html').read_text()
        sync_source = (settings.BASE_DIR / 'static/js/tenant-sync.js').read_text()

        self.assertIn("membersLoadState === 'loading'", groups_source)
        self.assertIn("membersLoadState === 'error'", groups_source)
        self.assertIn("setMembersLoadState(members.length ? 'data' : 'empty')", groups_source)
        self.assertIn('if (!list.length)', groups_source)
        self.assertNotIn('Owner sign-in is required', groups_source)
        self.assertIn("const usersPath = OWNER_DIRECTORY_ACCESS ? '/api/users/' : '/api/public-members/';", groups_source)
        self.assertIn('Could not load members, retry.', groups_source)
        self.assertIn('Too many requests, retrying shortly.', groups_source)
        self.assertIn("window.TenantLive.register({\n        resource: 'members'", groups_source)
        self.assertIn("window.TenantLive.register({\n        resource: 'groups'", groups_source)
        self.assertIn('publishTenantMutation', system_source)
        self.assertIn('window.TenantSync.subscribe', system_source)
        self.assertIn('fetchAllApiPages(usersPath, rows =>', groups_source)
        self.assertIn('The owner form must use the same configured framework', system_source)
        self.assertLess(len(sync_source.encode('utf-8')), 2048)

    def test_external_signup_uses_public_signup_endpoint_and_spinner_failsafe(self):
        system_source = (settings.BASE_DIR / 'templates/system_index.html').read_text()
        external_source = (settings.BASE_DIR / 'templates/external_tables.html').read_text()
        self.assertIn("fetch('/api/validate-registration/'", system_source)
        self.assertIn("fetch('/api/external-tables/signup/'", system_source)
        self.assertIn('let loadingSpinnerFailsafe = null;', system_source)
        self.assertIn('let loadingSpinnerFailsafe = null;', external_source)
        self.assertIn('setTimeout(hideLoadingSpinner, 60000)', external_source)

@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class FounderLoginTests(CacheIsolationMixin, TestCase):
    def test_founder_can_log_in_with_email_and_password(self):
        founder = get_user_model().objects.create_user(
            username="founder",
            email="founder@example.com",
            password="secret123",
            is_staff=True,
        )

        response = self.client.post(
            "/founder/login/",
            {
                "action": "founder_login",
                "email": founder.email,
                "password": "secret123",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Founder Control")


class FounderDashboardQueryTests(CacheIsolationMixin, TestCase):
    def test_tenant_page_uses_a_bounded_number_of_public_queries(self):
        for index in range(26):
            owner = OwnerUser.objects.create(
                email=f"owner-{index}@example.com",
                program_name=f"Program {index}",
                password="hashed",
            )
            tenant = CRTenant.objects.create(
                name=owner.program_name,
                schema_name=f"program_{index}",
                subdomain=f"program-{index}",
                tenant_key=f"tenantkey{index:011d}",
                owner=owner,
            )
            TenantDashboardMetric.objects.create(tenant=tenant, member_count=index)

        # django-tenants emits SET search_path before each of the five bounded
        # public queries (count, tenants, domains, subscriptions, metrics).
        with self.assertNumQueries(10):
            page, metrics = views._founder_tenant_page(1)
            self.assertEqual(len(page.object_list), 25)
            self.assertEqual(len(metrics), 25)

    def test_dashboard_renders_a_page_with_a_tenant(self):
        founder = get_user_model().objects.create_user(
            username="founder-dashboard",
            email="founder-dashboard@example.com",
            password="secret123",
            is_staff=True,
        )
        owner = OwnerUser.objects.create(
            email="dashboard-owner@example.com",
            program_name="Dashboard Program",
            password="hashed",
        )
        tenant = CRTenant.objects.create(
            name=owner.program_name,
            schema_name="dashboard_program",
            subdomain="dashboard-program",
            tenant_key="dashkey1234567890123",
            owner=owner,
        )
        TenantDashboardMetric.objects.create(tenant=tenant, member_count=1)

        self.client.force_login(founder)
        response = self.client.get(reverse("founder_saas_system_control"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, owner.email)

    def test_dashboard_renders_four_exam_source_upload_cards_including_supplementary(self):
        founder = get_user_model().objects.create_user(
            username="founder-exam-cards",
            email="founder-exam-cards@example.com",
            password="secret123",
            is_staff=True,
        )
        with schema_context('public'):
            FounderExamTimetableSource.objects.create(
                type='supplementary',
                file='',
                original_filename='',
                version=2,
                uploaded_by_id=None,
            )
        self.client.force_login(founder)
        with self.assertNumQueries(24):
            response = self.client.get(reverse("founder_saas_system_control"))

        self.assertEqual(response.status_code, 200)
        sources = response.context['founder_exam_sources']
        self.assertEqual(
            [(source['type'], source['label']) for source in sources],
            [
                ('test1', 'Test 1'),
                ('test2', 'Test 2'),
                ('ue', 'UE'),
                ('supplementary', 'Supplementary'),
            ],
        )
        supplementary = sources[-1]
        self.assertFalse(supplementary['has_file'])
        self.assertIsNone(supplementary['filename'])
        self.assertEqual(supplementary['version'], 2)
        for source_type in ('test1', 'test2', 'ue', 'supplementary'):
            self.assertContains(response, f'data-exam-source-card="{source_type}"', count=1)
            self.assertContains(response, f'data-exam-status="{source_type}"', count=1)
            self.assertContains(response, f'data-exam-summary="{source_type}"', count=1)
            self.assertContains(response, f'data-exam-file="{source_type}"', count=1)
            self.assertContains(response, f'data-exam-upload="{source_type}"', count=1)
            self.assertContains(response, f'data-exam-delete="{source_type}"', count=1)
        for label in ('Test 1 Timetable', 'Test 2 Timetable', 'UE Timetable', 'Supplementary Timetable'):
            self.assertContains(response, label, count=1)
        self.assertContains(response, 'Not uploaded · Version 2')
        self.assertContains(response, 'Not uploaded · Version 0')
        self.assertContains(response, 'grid-template-columns:repeat(4,minmax(0,1fr))')
        self.assertContains(
            response,
            '.fc-exam-source-grid { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }',
        )
        self.assertContains(
            response,
            '.fc-exam-source-grid { grid-template-columns: 1fr !important; }',
        )

    def test_dashboard_source_failure_falls_back_to_all_four_exam_source_cards(self):
        founder = get_user_model().objects.create_user(
            username="founder-exam-fallback",
            email="founder-exam-fallback@example.com",
            password="secret123",
            is_staff=True,
        )
        self.client.force_login(founder)
        with patch.object(
            views, '_founder_timetable_source_payload',
            side_effect=DatabaseError('simulated public source lookup failure'),
        ):
            with self.assertNumQueries(20):
                response = self.client.get(reverse("founder_saas_system_control"))

        self.assertEqual(response.status_code, 200)
        sources = response.context['founder_exam_sources']
        self.assertEqual(
            [(source['type'], source['label']) for source in sources],
            [
                ('test1', 'Test 1'),
                ('test2', 'Test 2'),
                ('ue', 'UE'),
                ('supplementary', 'Supplementary'),
            ],
        )
        for source in sources:
            self.assertFalse(source['has_file'])
            self.assertIsNone(source['filename'])
            self.assertIsNone(source['uploaded_at'])
            self.assertEqual(source['version'], 0)
        self.assertContains(response, 'Supplementary Timetable', count=1)
        self.assertContains(response, 'data-exam-source-card="supplementary"', count=1)
        self.assertContains(response, 'Not uploaded · Version 0', count=4)

    def test_founder_can_reset_tenant_owner_password(self):
        founder = get_user_model().objects.create_user(
            username="founder-password-reset",
            email="founder-password-reset@example.com",
            password="secret123",
            is_staff=True,
        )
        owner = OwnerUser.objects.create(
            email="password-reset-owner@example.com",
            program_name="Password Reset Program",
            password=make_password("initial-password"),
        )
        tenant = CRTenant.objects.create(
            name=owner.program_name,
            schema_name="password_reset_program",
            subdomain="password-reset-program",
            tenant_key="passresetkey12345678",
            owner=owner,
        )
        self.client.force_login(founder)

        # The request executes four application queries plus django-tenants'
        # SET search_path statement before each query.
        with self.assertNumQueries(8):
            response = self.client.post(reverse("founder_saas_system_control"), {
                "action": "reset_owner_password",
                "tenant_id": tenant.id,
                "new_password": "replacement-password",
                "confirm_password": "replacement-password",
            })

        owner.refresh_from_db()
        self.assertRedirects(response, reverse("founder_saas_system_control"))
        self.assertTrue(check_password("replacement-password", owner.password))

    def test_founder_password_reset_rejects_mismatch(self):
        founder = get_user_model().objects.create_user(
            username="founder-password-mismatch",
            email="founder-password-mismatch@example.com",
            password="secret123",
            is_staff=True,
        )
        owner = OwnerUser.objects.create(
            email="password-mismatch-owner@example.com",
            program_name="Mismatch Program",
            password=make_password("initial-password"),
        )
        tenant = CRTenant.objects.create(
            name=owner.program_name,
            schema_name="password_mismatch_program",
            subdomain="password-mismatch-program",
            tenant_key="passmis1234567890123",
            owner=owner,
        )
        original_hash = owner.password
        self.client.force_login(founder)

        response = self.client.post(reverse("founder_saas_system_control"), {
            "action": "reset_owner_password",
            "tenant_id": tenant.id,
            "new_password": "replacement-password",
            "confirm_password": "different-password",
        })

        owner.refresh_from_db()
        self.assertRedirects(response, reverse("founder_saas_system_control"))
        self.assertEqual(owner.password, original_hash)


class ExternalTableRecordCountTests(TestCase):
    def test_increment_updates_counter_without_a_count_query(self):
        table = ExternalTable.objects.create(table_name="counter_test")

        with self.assertNumQueries(2):
            views._increment_external_table_record_count(table)

        table.refresh_from_db()
        self.assertEqual(table.record_count, 1)

    def test_decrement_never_makes_counter_negative(self):
        table = ExternalTable.objects.create(table_name="counter_floor", record_count=0)

        views._decrement_external_table_record_count(table)

        table.refresh_from_db()
        self.assertEqual(table.record_count, 0)


class SignupSettingDuplicateSelectionTests(SimpleTestCase):
    def test_get_selects_a_stable_row_when_the_setting_is_duplicated(self):
        setting = SimpleNamespace(setting_value='false')
        queryset = Mock()
        queryset.filter.return_value.order_by.return_value.first.return_value = setting
        request = RequestFactory().get('/api/signup-setting/?cache=refresh')
        request.tenant = None
        query_context, queries = capture_queries()

        with query_context, patch.object(
            views, '_scope_system_settings_queryset', return_value=queryset,
        ):
            response = views.api_signup_setting(request)

        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 200)
        self.assertFalse(json.loads(response.content)['data']['signup_allowed'])
        queryset.filter.return_value.order_by.assert_called_once_with('-updated_at', '-pk')

    def test_put_updates_the_selected_row_when_the_setting_is_duplicated(self):
        setting = SimpleNamespace(setting_value='false', save=Mock())
        queryset = Mock()
        queryset.filter.return_value.order_by.return_value.first.return_value = setting
        request = RequestFactory().put(
            '/api/signup-setting/',
            data=json.dumps({'signup_allowed': True}),
            content_type='application/json',
        )
        request.tenant = None
        query_context, queries = capture_queries()

        with query_context, patch.object(
            views, '_scope_system_settings_queryset', return_value=queryset,
        ), patch.object(views, '_invalidate_api_cache'), patch.object(
            views, '_publish_tenant_resource',
        ) as publish:
            response = views.api_signup_setting(request)

        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['data']['signup_allowed'], True)
        self.assertEqual(setting.setting_value, 'true')
        publish.assert_called_once_with(request, 'signup-setting')
        setting.save.assert_called_once_with()
        queryset.filter.return_value.order_by.assert_called_once_with('-updated_at', '-pk')


class SignupSettingDuplicateTests(CacheIsolationMixin, TestCase):
    def setUp(self):
        for value in ('true', 'true', 'false'):
            SystemSetting.objects.create(
                setting_key='signup_allowed',
                setting_value=value,
                setting_type='boolean',
                created_by=None,
            )

    def test_get_uses_latest_duplicate_instead_of_returning_a_server_error(self):
        request = RequestFactory().get('/api/signup-setting/')
        request.tenant = None

        with assert_application_queries(self, application_queries=1, schema_switches=1):
            response = views.api_signup_setting(request)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(json.loads(response.content)['data']['signup_allowed'])
        self.assertEqual(
            SystemSetting.objects.filter(setting_key='signup_allowed', created_by__isnull=True).count(),
            3,
        )

    def test_put_updates_latest_duplicate_without_deleting_existing_rows(self):
        request = RequestFactory().put(
            '/api/signup-setting/',
            data=json.dumps({'signup_allowed': True}),
            content_type='application/json',
        )
        request.tenant = None

        with assert_application_queries(self, application_queries=2, schema_switches=2):
            response = views.api_signup_setting(request)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)['data']['signup_allowed'])
        self.assertEqual(
            SystemSetting.objects.filter(setting_key='signup_allowed', created_by__isnull=True).count(),
            3,
        )
        latest = SystemSetting.objects.filter(
            setting_key='signup_allowed', created_by__isnull=True,
        ).order_by('-updated_at', '-pk').first()
        self.assertEqual(latest.setting_value, 'true')


class LandingCartButtonConfigTests(CacheIsolationMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_public_config_is_read_only_and_uses_one_application_query(self):
        request = self.factory.get('/api/public-landing-cart-button/')
        request.tenant = SimpleNamespace(schema_name='public')
        with assert_application_queries(self, application_queries=1, schema_switches=2):
            response = views.api_public_landing_cart_button(request)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(json.loads(response.content)['data']['enabled'])
        self.assertTrue(response['ETag'])

    def test_public_config_etag_returns_not_modified_when_settings_are_unchanged(self):
        request = self.factory.get('/api/public-landing-cart-button/')
        request.tenant = SimpleNamespace(schema_name='public')
        first = views.api_public_landing_cart_button(request)
        request = self.factory.get('/api/public-landing-cart-button/', HTTP_IF_NONE_MATCH=first['ETag'])
        request.tenant = SimpleNamespace(schema_name='tenant_example')
        with assert_application_queries(self, application_queries=1, schema_switches=2):
            second = views.api_public_landing_cart_button(request)
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second['ETag'], first['ETag'])

    def test_founder_save_persists_configuration_with_bounded_queries(self):
        request = self.factory.put('/api/founder/landing-cart-button/', data=json.dumps({
            'enabled': True,
            'destination_url': 'https://example.com/store',
            'effects_enabled': False,
            'effects': {'floating_movement': True, 'auto_colour': False},
        }), content_type='application/json')
        request.tenant = SimpleNamespace(schema_name='public')
        request.user = SimpleNamespace(id=9, is_authenticated=True, is_active=True, is_staff=True)
        with assert_application_queries(self, application_queries=2, schema_switches=2):
            response = views.api_founder_landing_cart_button(request)
        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['data']['destination_url'], 'https://example.com/store')
        self.assertFalse(payload['data']['effects_enabled'])
        self.assertTrue(payload['data']['effects']['floating_movement'])

    def test_founder_save_rejects_unsafe_url_and_non_founder(self):
        bad_url = self.factory.put('/api/founder/landing-cart-button/', data=json.dumps({
            'enabled': True, 'destination_url': 'javascript:alert(1)',
        }), content_type='application/json')
        bad_url.tenant = SimpleNamespace(schema_name='public')
        bad_url.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=True)
        with patch.object(views, 'is_public_founder_staff_request', return_value=True):
            response = views.api_founder_landing_cart_button(bad_url)
        self.assertEqual(response.status_code, 400)

        bad_port = self.factory.put('/api/founder/landing-cart-button/', data=json.dumps({
            'enabled': True, 'destination_url': 'https://example.com:not-a-port/store',
        }), content_type='application/json')
        bad_port.tenant = SimpleNamespace(schema_name='public')
        bad_port.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=True)
        with patch.object(views, 'is_public_founder_staff_request', return_value=True):
            response = views.api_founder_landing_cart_button(bad_port)
        self.assertEqual(response.status_code, 400)

        denied = self.factory.put('/api/founder/landing-cart-button/', data='{}', content_type='application/json')
        denied.tenant = SimpleNamespace(schema_name='public')
        denied.user = SimpleNamespace(is_authenticated=True, is_active=True, is_staff=False)
        with patch.object(views, 'is_public_founder_staff_request', return_value=False):
            response = views.api_founder_landing_cart_button(denied)
        self.assertEqual(response.status_code, 403)


class ExternalTableRecordRegistrationTests(CacheIsolationMixin, TestCase):
    def test_signup_endpoint_uses_bounded_queries(self):
        table = ExternalTable.objects.create(table_name="signup_query_budget")
        User.objects.create(
            full_name="Signup User",
            registration_number="REG-QUERY-001",
        )
        request = RequestFactory().post(
            "/api/external-tables/signup/",
            data=json.dumps(
                {
                    "table_id": table.id,
                    "registration_number": "REG-QUERY-001",
                    "name": "Signup User",
                    "email": "signup@example.com",
                    "fields": {"course": "Computer Science"},
                }
            ),
            content_type="application/json",
        )

        with (
            patch("core.views._rate_limit", return_value=False),
            patch("core.views._scope_external_tables_queryset", return_value=ExternalTable.objects.all()),
            patch("core.views._scope_users_queryset", return_value=User.objects.all()),
            patch("core.views._publish_tenant_resource") as publish,
            # django-tenants emits six schema switches; transaction.atomic()
            # emits a savepoint/release pair in TestCase, alongside five
            # bounded business queries.
            self.assertNumQueries(14),
        ):
            response = views.api_external_table_signup(request)

        self.assertEqual(response.status_code, 201)
        publish.assert_called_once_with(request, 'table-records')
        self.assertEqual(
            ExternalTableRecord.objects.get(table=table).data["course"],
            "Computer Science",
        )

    def test_user_creation_publishes_member_change_with_no_extra_queries(self):
        request = RequestFactory().post(
            '/t/example/7/ABCDEFGHIJKLMNOPQRST/api/users/',
            data=json.dumps({'full_name': 'Realtime Member', 'registration_number': 'REALTIME-001'}),
            content_type='application/json',
        )
        request.tenant = SimpleNamespace(schema_name='tenant_example', tenant_key='ABCDEFGHIJKLMNOPQRST')
        user = SimpleNamespace(
            id=31, full_name='Realtime Member', registration_number='REALTIME-001',
            email='', phone='', status='active', role='member', group_name='',
            case_info='', is_verified=False, created_at=None, custom_fields={},
        )
        query = Mock()
        query.first.return_value = None
        query.exclude.return_value.first.return_value = None
        scoped_users = Mock()
        scoped_users.filter.return_value = query
        with patch('core.views._ensure_owner_system_access', return_value=None), patch(
            'core.views._get_product_owner_id', return_value=5,
        ), patch('core.views._scope_users_queryset', return_value=scoped_users), patch(
            'core.views.User.objects.create', return_value=user,
        ), patch('core.views._invalidate_api_cache'), patch(
            'core.views._publish_tenant_resource',
        ) as publish, self.assertNumQueries(2):
            response = views.api_users(request)

        self.assertEqual(response.status_code, 201)
        publish.assert_called_once_with(request, 'members')

    def test_registration_number_is_unique_within_a_table(self):
        table = ExternalTable.objects.create(table_name="registration_constraint")
        ExternalTableRecord.objects.create(
            table=table,
            data={"registration_number": "REG-001"},
        )

        with self.assertRaises(IntegrityError):
            ExternalTableRecord.objects.create(
                table=table,
                data={"registration_number": "REG-001"},
            )

    def test_records_without_a_registration_number_are_not_constrained(self):
        table = ExternalTable.objects.create(table_name="unidentified_records")
        ExternalTableRecord.objects.create(table=table, data={"note": "first"})
        ExternalTableRecord.objects.create(table=table, data={"note": "second"})

        self.assertEqual(table.records.count(), 2)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class TenantSystemIsolationTests(CacheIsolationMixin, TestCase):
    def setUp(self):
        self.owner, owner_created = OwnerUser.objects.get_or_create(
            email="owner-api@example.com",
            defaults={
                "program_name": "BCIT",
                "password": make_password("secret123"),
                "is_owner": True,
                "is_active": True,
            },
        )
        if owner_created:
            self.client.post(
                "/service/register/",
                {
                    "program_name": "BCIT",
                    "email": "owner-api@example.com",
                    "password": "secret123",
                    "confirm_password": "secret123",
                },
                follow=True,
            )

        self.tenant = getattr(self.owner, "tenant", None)
        if self.tenant is None:
            from customers.models import TenantSubscription

            self.tenant = CRTenant.objects.create(
                name="BCIT",
                schema_name="bcit_tenant_isolation",
                subdomain="bcit-tenant-isolation",
                tenant_key="tenantkey01234567890",
                owner=self.owner,
                is_active=True,
                provisioning_state=CRTenant.PROVISIONING_READY,
                paid_until=None,
                subscription_start=None,
                is_trial=True,
            )
            TenantSubscription.objects.create(
                tenant=self.tenant,
                plan="trial",
                status=TenantSubscription.STATUS_TRIAL,
                start_date=self.tenant.created_on,
                end_date=self.tenant.created_on + timedelta(days=14),
                is_active=True,
            )
        elif self.tenant.provisioning_state != CRTenant.PROVISIONING_READY:
            self.tenant.provisioning_state = CRTenant.PROVISIONING_READY
            self.tenant.save(update_fields=["provisioning_state"])

        session = self.client.session
        session["service_user"] = {
            "user_type": "owner",
            "owner_id": self.owner.id,
            "email": self.owner.email,
            "program_name": self.owner.program_name,
        }
        session["tenant_id"] = self.tenant.id
        session["tenant_subdomain"] = self.tenant.subdomain
        session["tenant_key"] = self.tenant.tenant_key
        session.save()

    def test_owner_session_renders_management_timetable(self):
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/test.xlsx', 'original_filename': 'test.xlsx', 'version': 1},
            )
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.filter(pk=1).delete()
        request = RequestFactory().get('/timetable/?manage=1')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                response = views.timetable(request)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="timetable-component timetable-manager real-tenant"')
        self.assertContains(response, 'id="cohortHeading"')
        self.assertContains(response, 'id="managerCohortNav"')
        self.assertContains(response, 'id="publishTimetableBtn"')
        self.assertContains(response, 'let OWNER_SETUP_MODE = true;')

    def test_timetable_setup_mode_only_opens_for_missing_or_stale_publication(self):
        with schema_context('public'):
            source, _ = FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/test.xlsx', 'original_filename': 'test.xlsx', 'version': 4},
            )
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.update_or_create(
                pk=1,
                defaults={
                    'source_version': source.version,
                    'revision': 1,
                    'state': {'published': True, 'schedules': [{'id': 'lesson-1'}]},
                },
            )
        request = RequestFactory().get('/timetable/?manage=1&setup=1')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                published = views.timetable(request)
        self.assertContains(published, 'let OWNER_SETUP_MODE = false;')
        self.assertNotContains(published, 'id="publishTimetableBtn"')

        with schema_context('public'):
            FounderTimetableSource.objects.filter(pk=1).update(version=5)
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                stale = views.timetable(request)
        self.assertContains(stale, 'let OWNER_SETUP_MODE = true;')
        self.assertContains(stale, 'id="publishTimetableBtn"')

    def test_tenant_users_api_requires_owner_session(self):
        self.client.post(f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/", follow=True)

        response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/users/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 403)
        self.assertJSONEqual(
            response.content,
            {"success": False, "error": "Owner login required for this tenant system"},
        )

    def _owner_course_catalogue_fixture(self):
        return ({'filename': 'students.xlsx', 'student_sheet_name': 'Students', 'version': 6}, {
            'institution_title': 'NATIONAL INSTITUTE OF TRANSPORT',
            'courses': [
                {
                    'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
                    'availability': [{'day': 'Monday', 'time': '07:00–09:00', 'venue': 'Room 1'}],
                    'schedules': [{
                        'id': 'imp-1', 'cohort': 'CICT (65)', 'code': 'BCIT 08101',
                        'title': 'Introduction to Computing', 'lecturer': 'Dr Example',
                        'day': 'Monday', 'startSlot': 0, 'duration': 2, 'venue': 'Room 1', 'status': None,
                    }],
                },
                {
                    'cohort': 'BCIT (54)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
                    'availability': [{'day': 'Tuesday', 'time': '08:00–10:00', 'venue': 'Room 2'}],
                    'schedules': [{
                        'id': 'imp-2', 'cohort': 'BCIT (54)', 'code': 'BCIT 08101',
                        'title': 'Introduction to Computing', 'lecturer': 'Dr Example',
                        'day': 'Tuesday', 'startSlot': 1, 'duration': 2, 'venue': 'Room 2', 'status': None,
                    }],
                },
            ],
        })

    def test_owner_course_catalogue_search_matches_code_name_and_cohort(self):
        source, indexed = self._owner_course_catalogue_fixture()
        for query, expected_cohorts in (
            (' BCIT   08101 ', {'CICT (65)', 'BCIT (54)'}),
            ('INTRODUCTION   TO COMPUTING', {'CICT (65)', 'BCIT (54)'}),
            ('cict', {'CICT (65)'}),
        ):
            request = RequestFactory().get('/api/timetable/catalogue/', {'q': query})
            request.tenant = self.tenant
            request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', return_value=(source, indexed)
            ), schema_context(self.tenant.schema_name):
                with self.assertNumQueries(0):
                    response = views.api_owner_timetable_catalogue(request)
            payload = json.loads(response.content)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(payload['total_matches'], len(expected_cohorts))
            self.assertEqual({course['cohort'] for course in payload['courses']}, expected_cohorts)
            self.assertTrue(payload['courses'][0]['availability'])

    def test_owner_course_configuration_saves_and_republishes_only_selected_course(self):
        source, indexed = self._owner_course_catalogue_fixture()
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/students.xlsx', 'original_filename': 'students.xlsx', 'version': 6},
            )
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.update_or_create(
                pk=1,
                defaults={'revision': 1, 'state': {'cohort': '', 'schedules': [], 'published': False}},
            )
        request = RequestFactory().put(
            '/api/timetable/configuration/',
            data=json.dumps({
                'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
                'source_version': 6, 'expected_revision': 1,
            }),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            with self.assertNumQueries(5):
                response = views.api_owner_timetable_configuration(request)
            saved = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)['published'])
        self.assertEqual(saved.revision, 2)
        configured = saved.state['configured_course']
        self.assertEqual(
            {key: configured[key] for key in ('cohort', 'code', 'title')},
            {'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing'},
        )
        self.assertEqual(configured['source_version'], 6)
        self.assertEqual(configured['institution_title'], 'NATIONAL INSTITUTE OF TRANSPORT')
        self.assertEqual(configured['source_label'], 'students.xlsx')
        self.assertEqual(configured['default_schedules'], indexed['courses'][0]['schedules'])
        self.assertEqual(saved.state['schedules'][0]['cohort'], 'CICT (65)')
        self.assertEqual(len(saved.state['schedules']), 1)

    def test_first_owner_course_publication_respects_positive_revision_constraint(self):
        source, _indexed = self._owner_course_catalogue_fixture()
        indexed = {'institution_title': 'NIT', 'courses': [
            {'cohort': 'CICT (65)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'schedules': [{'id': 's1', 'cohort': 'CICT (65)', 'code': 'ITT 05108',
                            'title': 'Computer Maintenance', 'day': 'Wednesday', 'startSlot': 4,
                            'duration': 2, 'venue': 'Lab 1'}]},
            {'cohort': 'CICT (65)', 'code': 'ITT 05109', 'title': 'Computer Networking',
             'schedules': [{'id': 's2', 'cohort': 'CICT (65)', 'code': 'ITT 05109',
                            'title': 'Computer Networking', 'day': 'Thursday', 'startSlot': 2,
                            'duration': 2, 'venue': 'Lab 2'}]},
        ]}
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/students.xlsx', 'original_filename': 'students.xlsx', 'version': 6},
            )
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.filter(pk=1).delete()
            # Production tenant schemas require revision >= 1. This catches the
            # former first-save INSERT that attempted to persist revision zero.
            with connection.cursor() as cursor:
                cursor.execute(
                    'ALTER TABLE "core_tenanttimetablestate" '
                    'ADD CONSTRAINT "test_timetable_revision_min_one" CHECK (revision >= 1)'
                )
        request = RequestFactory().put(
            '/api/timetable/configuration/',
            data=json.dumps({'cohort': 'CICT (65)', 'source_version': 6, 'expected_revision': 0}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed),
        ), schema_context(self.tenant.schema_name):
            with self.assertNumQueries(4):
                response = views.api_owner_timetable_configuration(request)
            saved = TenantTimetableState.objects.get(pk=1)
        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['revision'], 1)
        self.assertEqual(payload['schedule_count'], 2)
        self.assertEqual(saved.revision, 1)
        self.assertEqual(len(saved.state['configured_course']['modules']), 2)
        self.assertEqual(len(saved.state['schedules']), 2)
        self.assertEqual(saved.state['configured_course']['source_version'], 6)
        self.assertEqual(saved.state['configured_course']['default_schedules'], [
            schedule for course in indexed['courses'] for schedule in course['schedules']
        ])

    def test_owner_course_catalogue_failures_return_unique_error_ids(self):
        errors = []
        for _ in range(2):
            request = RequestFactory().get('/api/timetable/catalogue/')
            request.tenant = self.tenant
            request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', return_value=(None, None)
            ):
                response = views.api_owner_timetable_catalogue(request)
            errors.append(json.loads(response.content))
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response['X-Error-ID'], errors[-1]['error_id'])
        self.assertNotEqual(errors[0]['error_id'], errors[1]['error_id'])

    def test_timetable_state_is_owner_writable_and_query_bounded(self):
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={
                    'file': 'system/timetables/test.xlsx',
                    'original_filename': 'test.xlsx',
                    'version': 1,
                },
            )
        request = RequestFactory().get('/api/timetable/state/')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=4, schema_switches=4):
                response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['ETag'].startswith('"timetable-1-0-'))
        request = RequestFactory().get(
            '/api/timetable/state/', HTTP_IF_NONE_MATCH=response['ETag'],
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=4, schema_switches=4):
                unchanged = views.api_timetable_state(request)
        self.assertEqual(unchanged.status_code, 304)

        with schema_context(self.tenant.schema_name):
            self.assertFalse(TenantTimetableState.objects.filter(pk=1).exists())
            with connection.cursor() as cursor:
                cursor.execute(
                    'ALTER TABLE "core_tenanttimetablestate" '
                    'ADD CONSTRAINT "test_timetable_revision_min_one" CHECK (revision >= 1)'
                )

        request = RequestFactory().put(
            '/api/timetable/state/',
            data=json.dumps({'expected_revision': 0, 'state': {'cohort': 'BAE (54)', 'schedules': [{
                'id': 'lesson-monday-0800', 'status': 'HAKIPO', 'cohort': 'BAE (54)', 'code': 'AEU 08101',
                'title': 'Architecture', 'lecturer': 'Dr Example', 'venue': 'Room 1',
                'day': 'Monday', 'startSlot': 0, 'duration': 1, 'temp': False,
                'isActivity': True, 'swapType': 'temporary', 'swapPairId': 'pair-1',
                'originalDay': 'Tuesday', 'originalStartSlot': 3,
            }], 'venues': [], 'published': True}, 'source_version': 1}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with self.assertNumQueries(18):
                response = views.api_timetable_state(request)
            self.assertEqual(response.status_code, 200)
            saved_schedule = TenantTimetableState.objects.get(pk=1).state['schedules'][0]
            self.assertTrue(saved_schedule['isActivity'])
            self.assertEqual(saved_schedule['swapPairId'], 'pair-1')
            self.assertEqual(saved_schedule['originalDay'], 'Tuesday')
            self.assertEqual(saved_schedule['originalStartSlot'], 3)
            self.assertEqual(saved_schedule['status'], 'HAKIPO')
            self.assertEqual(saved_schedule['venue'], 'Room 1')
            self.assertEqual(saved_schedule['title'], 'Architecture')
            self.assertEqual(saved_schedule['lecturer'], 'Dr Example')
            self.assertEqual(saved_schedule['cohort'], 'BAE (54)')
            self.assertEqual((saved_schedule['day'], saved_schedule['startSlot'], saved_schedule['duration']), ('Monday', 0, 1))
            self.assertFalse(saved_schedule['temp'])
            self.assertEqual(TenantTimetableState.objects.get(pk=1).revision, 1)

        configured_course = {
            'cohort': 'BAE (54)',
            'modules': [{'code': 'AEU 08101', 'title': 'Architecture'}],
            'source_version': 1,
            'institution_title': 'NIT',
            'source_label': 'students.xlsx',
            'default_schedules': [{
                'id': 'lesson-monday-0800', 'cohort': 'BAE (54)', 'code': 'AEU 08101',
                'title': 'Architecture', 'lecturer': 'Dr Example', 'venue': 'Room 1',
                'day': 'Tuesday', 'startSlot': 3, 'duration': 2,
            }],
        }
        with schema_context(self.tenant.schema_name):
            state_row = TenantTimetableState.objects.get(pk=1)
            state_row.state = {**state_row.state, 'configured_course': configured_course}
            state_row.save(update_fields=['state'])

        venue_update = RequestFactory().put(
            '/api/timetable/state/',
            data=json.dumps({'expected_revision': 1, 'state': {'cohort': 'BAE (54)', 'schedules': [{
                'id': 'lesson-monday-0800', 'status': 'HAKIPO', 'cohort': 'BAE (54)', 'code': 'AEU 08101',
                'title': 'Architecture', 'lecturer': 'Dr Example', 'venue': 'Room 2',
                'day': 'Monday', 'startSlot': 0, 'duration': 1, 'temp': False,
                'isActivity': True, 'swapType': 'temporary', 'swapPairId': 'pair-1',
                'originalDay': 'Tuesday', 'originalStartSlot': 3,
            }], 'venues': [], 'published': True}, 'source_version': 1}),
            content_type='application/json',
        )
        venue_update.tenant = self.tenant
        venue_update.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=6, schema_switches=6):
                updated = views.api_timetable_state(venue_update)
            self.assertEqual(TenantTimetableState.objects.get(pk=1).state['configured_course'], configured_course)
            self.assertEqual(updated.status_code, 200)
            updated_schedules = TenantTimetableState.objects.get(pk=1).state['schedules']
            self.assertEqual(len(updated_schedules), 1)
            self.assertEqual(updated_schedules[0]['venue'], 'Room 2')
            self.assertEqual(updated_schedules[0]['title'], 'Architecture')
            self.assertEqual(updated_schedules[0]['lecturer'], 'Dr Example')
            self.assertEqual(updated_schedules[0]['cohort'], 'BAE (54)')
            self.assertEqual((updated_schedules[0]['day'], updated_schedules[0]['startSlot'], updated_schedules[0]['duration']), ('Monday', 0, 1))
            self.assertFalse(updated_schedules[0]['temp'])

        request = RequestFactory().get('/api/timetable/state/')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'member', 'member_id': 1, 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            tenant_state = TenantTimetableState.objects.get(pk=1)
            tenant_state.state['schedules'].append({
                'id': 'other-cohort', 'cohort': 'BCIT (20)', 'day': 'Tuesday',
                'startSlot': 2, 'duration': 1, 'code': 'BCIT 101', 'venue': 'Room X',
            })
            tenant_state.save(update_fields=['state'])
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                member_response = views.api_timetable_state(request)
        member_data = json.loads(member_response.content)
        self.assertEqual(member_data['timetable_status'], 'published')
        self.assertEqual(member_data['data']['schedules'][0]['status'], 'HAKIPO')
        self.assertEqual(member_data['data']['schedules'][0]['venue'], 'Room 2')
        self.assertEqual({item['cohort'] for item in member_data['data']['schedules']}, {'BAE (54)'})
        self.assertEqual(member_data['data']['venues'], ['Room 2'])
        self.assertNotIn('default_schedules', member_data['data']['configured_course'])
        self.assertNotIn('source_version', member_data['data']['configured_course'])

        public_request = RequestFactory().get('/api/timetable/state/')
        public_request.tenant = SimpleNamespace(schema_name='public')
        public_request.session = {}
        public_reader = views.api_timetable_state(public_request)
        self.assertIsNone(json.loads(public_reader.content)['data'])

        stale_save = RequestFactory().put(
            '/api/timetable/state/',
            data=json.dumps({'expected_revision': 1, 'source_version': 1, 'state': {
                'schedules': [{'id': 'lesson-monday-0800', 'day': 'Monday', 'startSlot': 0, 'duration': 1, 'status': 'KIPO'}],
                'venues': [], 'published': True,
            }}),
            content_type='application/json',
        )
        stale_save.tenant = self.tenant
        stale_save.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            conflict = views.api_timetable_state(stale_save)
            persisted = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(persisted.revision, 2)
        self.assertEqual(persisted.state['schedules'][0]['status'], 'HAKIPO')
        self.assertEqual(persisted.state['schedules'][0]['venue'], 'Room 2')

    def test_student_timetable_metadata_exposes_supplementary_and_etag_version(self):
        with schema_context('public'):
            FounderExamTimetableSource.objects.create(
                type='supplementary', file='', original_filename='',
                version=1, uploaded_by_id=None,
            )
        request = RequestFactory().get('/api/timetable/state/')
        request.tenant = self.tenant
        request.session = {
            'service_user': {
                'user_type': 'member', 'member_id': 1,
                'owner_id': self.owner.id,
            },
        }
        with schema_context(self.tenant.schema_name):
            with self.assertNumQueries(6):
                first = views.api_timetable_state(request)
        first_payload = json.loads(first.content)
        self.assertEqual(
            set(first_payload['exam_sources']),
            {'test1', 'test2', 'ue', 'supplementary'},
        )
        self.assertEqual(
            first_payload['exam_sources']['supplementary'],
            {
                'type': 'supplementary',
                'filename': None,
                'version': 1,
                'uploaded_at': first_payload['exam_sources']['supplementary']['uploaded_at'],
                'has_file': False,
            },
        )
        with schema_context('public'):
            FounderExamTimetableSource.objects.filter(type='supplementary').update(
                file='system/exam_timetables/supplementary.xlsx',
                original_filename='supplementary.xlsx',
                version=2,
            )
        second_request = RequestFactory().get('/api/timetable/state/')
        second_request.tenant = self.tenant
        second_request.session = request.session
        with schema_context(self.tenant.schema_name):
            with self.assertNumQueries(6):
                second = views.api_timetable_state(second_request)
        second_payload = json.loads(second.content)
        supplementary = second_payload['exam_sources']['supplementary']
        self.assertTrue(supplementary['has_file'])
        self.assertEqual(supplementary['filename'], 'supplementary.xlsx')
        self.assertEqual(supplementary['version'], 2)
        self.assertNotEqual(first['ETag'], second['ETag'])
        self.assertNotIn('url', second_payload['source'] if second_payload['source'] else {})

    def test_tenant_timetable_is_hidden_until_source_and_owner_publish(self):
        request = RequestFactory().get('/api/timetable/state/')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'member', 'member_id': 1, 'owner_id': self.owner.id}}
        with schema_context('public'):
            FounderTimetableSource.objects.filter(pk=1).delete()
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                missing = views.api_timetable_state(request)
        missing_data = json.loads(missing.content)
        self.assertEqual(missing_data['timetable_status'], 'not_provided')
        self.assertIsNone(missing_data['data'])

        with schema_context('public'):
            FounderTimetableSource.objects.create(
                pk=1,
                file='system/timetables/test.xlsx',
                original_filename='test.xlsx',
                version=3,
            )
        draft_state = {'schedules': [{'day': 'Monday', 'startSlot': 0, 'duration': 1}], 'published': False}
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.update_or_create(
                pk=1,
                defaults={'state': draft_state, 'source_version': 3},
            )
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                hidden = views.api_timetable_state(request)
        hidden_data = json.loads(hidden.content)
        self.assertEqual(hidden_data['timetable_status'], 'owner_setup')
        self.assertIsNone(hidden_data['data'])

        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=4, schema_switches=4):
                owner_view = views.api_timetable_state(request)
        owner_data = json.loads(owner_view.content)
        self.assertEqual(owner_data['timetable_status'], 'owner_setup')
        self.assertEqual(owner_data['data'], draft_state)
        self.assertIn('url', owner_data['source'])

        published_state = {**draft_state, 'published': True}
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.filter(pk=1).update(state=published_state)
        request.session = {'service_user': {'user_type': 'member', 'member_id': 1, 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                visible = views.api_timetable_state(request)
        visible_data = json.loads(visible.content)
        self.assertEqual(visible_data['timetable_status'], 'published')
        self.assertEqual(visible_data['data'], {**published_state, 'schedules': [], 'venues': []})
        self.assertNotIn('url', visible_data['source'])

    def test_published_timetable_reads_are_isolated_between_tenant_schemas(self):
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/test.xlsx', 'original_filename': 'test.xlsx', 'version': 7},
            )

        schemas = [f'timetable_a_{uuid.uuid4().hex[:10]}', f'timetable_b_{uuid.uuid4().hex[:10]}']
        for schema_name in schemas:
            quoted_schema = connection.ops.quote_name(schema_name)
            with connection.cursor() as cursor:
                cursor.execute(f'CREATE SCHEMA {quoted_schema}')
            with schema_context(schema_name):
                with connection.schema_editor() as editor:
                    editor.create_model(TenantTimetableState)
                TenantTimetableState.objects.create(
                    pk=1,
                    source_version=7,
                    revision=1,
                    state={'published': True, 'schedules': [{
                        'id': f'lesson-{schema_name}', 'cohort': 'BAE', 'code': 'AEU 08101',
                        'title': 'Architecture', 'lecturer': 'Dr Example', 'venue': f'{schema_name}-room',
                        'day': 'Monday', 'startSlot': 0, 'duration': 1,
                    }]},
                )

        responses = []
        for schema_name in schemas:
            request = RequestFactory().get('/api/timetable/state/')
            request.tenant = SimpleNamespace(schema_name=schema_name)
            request.session = {}
            with schema_context(schema_name):
                response = views.api_timetable_state(request)
                responses.append(json.loads(response.content))

        self.assertEqual(responses[0]['data']['schedules'][0]['venue'], f'{schemas[0]}-room')
        self.assertEqual(responses[1]['data']['schedules'][0]['venue'], f'{schemas[1]}-room')
        self.assertNotIn(schemas[0] + '-room', json.dumps(responses[1]))

    def test_timetable_state_rejects_member_and_invalid_schedule(self):
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/test.xlsx', 'original_filename': 'test.xlsx', 'version': 1},
            )
        request = RequestFactory().put(
            '/api/timetable/state/', data=json.dumps({'state': {'schedules': []}}), content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'member', 'member_id': 1, 'owner_id': self.owner.id}}
        request.META['HTTP_X_REQUESTED_WITH'] = 'XMLHttpRequest'
        with schema_context(self.tenant.schema_name):
            denied = views.api_timetable_state(request)
        self.assertEqual(denied.status_code, 403)

        request = RequestFactory().put(
            '/api/timetable/state/',
            data=json.dumps({'expected_revision': 0, 'state': {'schedules': [{'id': 'invalid-slot', 'day': 'Monday', 'startSlot': 13, 'duration': 2}]}}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            invalid = views.api_timetable_state(request)
        self.assertEqual(invalid.status_code, 400)

        request = RequestFactory().put('/api/timetable/state/', data=b'\xff', content_type='application/json')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        malformed = views.api_timetable_state(request)
        self.assertEqual(malformed.status_code, 400)

        duplicate = {'expected_revision': 0, 'state': {'schedules': [
            {'id': 'same-id', 'day': 'Monday', 'startSlot': 0, 'duration': 1},
            {'id': 'same-id', 'day': 'Tuesday', 'startSlot': 0, 'duration': 1},
        ], 'venues': [], 'published': True}, 'source_version': 1}
        request = RequestFactory().put(
            '/api/timetable/state/', data=json.dumps(duplicate), content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        duplicate_response = views.api_timetable_state(request)
        self.assertEqual(duplicate_response.status_code, 400)

    def test_timetable_state_write_rejects_cross_tenant_and_inactive_owner(self):
        payload = json.dumps({'state': {'schedules': [], 'venues': [], 'published': False}, 'source_version': 1})
        request = RequestFactory().put('/t/other/999/key/api/timetable/state/', data=payload, content_type='application/json')
        request.tenant = SimpleNamespace(
            schema_name='other_tenant_schema', owner_id=self.owner.id + 1, is_active=True,
        )
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._get_owner_by_id', return_value=self.owner), self.assertNumQueries(0):
            cross_tenant = views.api_timetable_state(request)
        self.assertEqual(cross_tenant.status_code, 403)

        request.tenant = self.tenant
        with patch('service.views._get_owner_by_id', return_value=None), self.assertNumQueries(0):
            inactive_owner = views.api_timetable_state(request)
        self.assertEqual(inactive_owner.status_code, 403)

    def test_timetable_owner_cannot_save_before_founder_upload(self):
        with schema_context('public'):
            FounderTimetableSource.objects.filter(pk=1).delete()
        request = RequestFactory().put(
            '/api/timetable/state/',
            data=json.dumps({'state': {'schedules': [], 'venues': [], 'published': False}, 'source_version': 0}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 409)
        self.assertIn('provider has not supplied', json.loads(response.content)['error'])

    def test_founder_timetable_source_endpoint_is_staff_only_and_query_bounded(self):
        request = RequestFactory().get('/api/founder/timetable-source/')
        request.user = get_user_model()(is_active=True, is_staff=False)
        request.tenant = SimpleNamespace(schema_name='public')
        denied = views.api_founder_timetable_source(request)
        self.assertEqual(denied.status_code, 403)

        request.user = get_user_model()(is_active=True, is_staff=True)
        request.tenant = SimpleNamespace(schema_name='public')
        with schema_context('public'):
            FounderTimetableSource.objects.filter(pk=1).delete()
            with self.assertNumQueries(4):
                response = views.api_founder_timetable_source(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['X-Request-ID'])

    def test_tenant_staff_cannot_access_founder_timetable_source_api(self):
        request = RequestFactory().get('/api/founder/timetable-source/')
        request.user = get_user_model()(is_active=True, is_staff=True)
        request.tenant = SimpleNamespace(schema_name='tenant_a')
        response = views.api_founder_timetable_source(request)
        self.assertEqual(response.status_code, 403)

    def test_founder_timetable_delete_keeps_version_monotonic_for_reupload(self):
        with schema_context('public'):
            FounderTimetableSource.objects.create(
                pk=1,
                file='system/timetables/original.xlsx',
                original_filename='original.xlsx',
                version=7,
            )
        user = get_user_model()(is_active=True, is_staff=True, id=9001)
        request = RequestFactory().delete('/api/founder/timetable-source/')
        request.user = user
        request.tenant = SimpleNamespace(schema_name='public')
        with schema_context('public'):
            with assert_application_queries(self, application_queries=4, schema_switches=4):
                response = views.api_founder_timetable_source(request)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(json.loads(response.content)['data'])
        with schema_context('public'):
            source = FounderTimetableSource.objects.get(pk=1)
            self.assertEqual(source.version, 8)
            self.assertEqual(source.student_sheet_name, '')
            self.assertFalse(source.file)

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            from openpyxl import Workbook
            workbook_bytes = BytesIO()
            workbook = Workbook()
            workbook.active.title = 'students'
            workbook.active.append(['NATIONAL INSTITUTE OF TRANSPORT'])
            workbook.create_sheet('Lecturer').append(['Lecturer-only data'])
            workbook.save(workbook_bytes)
            long_filename = 'First Semester Teaching Timetable_2026_2027_Second Draft.xlsx'
            upload = SimpleUploadedFile(long_filename, workbook_bytes.getvalue())
            request = RequestFactory().post('/api/founder/timetable-source/', {
                'file': upload,
                'student_sheet_name': 'students',
            })
            request.user = user
            request.tenant = SimpleNamespace(schema_name='public')
            stored_workbook = {}
            def capture_reduced_upload(content, **kwargs):
                stored_workbook['bytes'] = content.read()
                content.seek(0)
                stored_workbook['cloudinary_public_id'] = kwargs['public_id']
                return {'public_id': kwargs['public_id']}

            with patch('core.storage.cloudinary.uploader.upload', side_effect=capture_reduced_upload):
                with schema_context('public'):
                    with assert_application_queries(self, application_queries=5, schema_switches=5):
                        response = views.api_founder_timetable_source(request)
            self.assertEqual(response.status_code, 200)
            from openpyxl import load_workbook
            reduced = load_workbook(BytesIO(stored_workbook['bytes']), read_only=True, data_only=True)
            self.assertEqual(reduced.sheetnames, ['students'])
            reduced.close()
            with schema_context('public'):
                saved_source = FounderTimetableSource.objects.get(pk=1)
                self.assertEqual(saved_source.original_filename, long_filename)
                self.assertEqual(saved_source.file.name, stored_workbook['cloudinary_public_id'])
                self.assertLessEqual(
                    len(saved_source.file.name),
                    FounderTimetableSource._meta.get_field('file').max_length,
                )
        self.assertGreater(json.loads(response.content)['data']['version'], 8)
        self.assertEqual(json.loads(response.content)['data']['student_sheet_name'], 'students')
        self.assertEqual(json.loads(response.content)['processing']['worksheet_count_before'], 2)
        self.assertEqual(json.loads(response.content)['processing']['worksheet_count_after'], 1)
        with schema_context('public'):
            saved_source = FounderTimetableSource.objects.get(pk=1)
            self.assertEqual(saved_source.student_sheet_name, 'students')

    def test_founder_timetable_upload_rejects_missing_student_sheet_and_non_xlsx(self):
        from openpyxl import Workbook

        user = get_user_model()(is_active=True, is_staff=True, id=9002)
        workbook_bytes = BytesIO()
        workbook = Workbook()
        workbook.active.title = 'Lecturer'
        workbook.active.append(['Lecture schedule'])
        workbook.save(workbook_bytes)
        request = RequestFactory().post('/api/founder/timetable-source/', {
            'file': SimpleUploadedFile('lecturers.xlsx', workbook_bytes.getvalue()),
            'student_sheet_name': 'Lecturer',
        })
        request.user = user
        request.tenant = SimpleNamespace(schema_name='public')
        with schema_context('public'):
            response = views.api_founder_timetable_source(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Lecturer', json.loads(response.content)['error'])
        self.assertTrue(response['X-Request-ID'])

        request = RequestFactory().post('/api/founder/timetable-source/', {
            'file': SimpleUploadedFile('legacy.xls', b'not-an-xlsx'),
            'student_sheet_name': 'students',
        })
        request.user = user
        request.tenant = SimpleNamespace(schema_name='public')
        response = views.api_founder_timetable_source(request)
        self.assertEqual(response.status_code, 400)

    def test_tenant_users_api_rejects_member_and_other_tenant_owner_sessions(self):
        path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/users/"
        session = self.client.session
        session["service_user"] = {"user_type": "member", "member_id": 1, "owner_id": self.owner.id}
        session.save()
        member_response = self.client.get(path, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

        other_owner = OwnerUser.objects.create(
            email="different-owner@example.com",
            program_name="Different",
            password="hash",
            is_owner=True,
            is_active=True,
        )
        session = self.client.session
        session["service_user"] = {"user_type": "owner", "owner_id": other_owner.id}
        session.save()
        other_owner_response = self.client.get(path, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

        for response in (member_response, other_owner_response):
            self.assertEqual(response.status_code, 403)
            self.assertJSONEqual(
                response.content,
                {"success": False, "error": "Owner login required for this tenant system"},
            )

    def test_tenant_users_api_returns_only_current_owner_records(self):
        other_owner = OwnerUser.objects.create(
            email="owner-other@example.com",
            program_name="Other",
            password="hash",
            is_owner=True,
            is_active=True,
        )
        User.objects.create(full_name="Owner One User", registration_number="BCIT-001", created_by=self.owner.id)
        User.objects.create(full_name="Other User", registration_number="OTHER-001", created_by=other_owner.id)

        response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/users/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(len(payload["data"]), 1)
        self.assertEqual(payload["data"][0]["registration_number"], "BCIT-001")

    def test_bulk_clear_users_and_groups_is_bounded_and_tenant_scoped(self):
        other_owner = OwnerUser.objects.create(
            email="bulk-clear-other@example.com",
            program_name="Other",
            password="hash",
            is_owner=True,
            is_active=True,
        )
        own_user = User.objects.create(
            full_name="Delete Me", registration_number="CLEAR-001", created_by=self.owner.id,
        )
        other_user = User.objects.create(
            full_name="Keep Me", registration_number="CLEAR-OTHER-001", created_by=other_owner.id,
        )
        own_group = UserGroup.objects.create(group_name="Clear Group", created_by=self.owner.id)
        other_group = UserGroup.objects.create(group_name="Other Group", created_by=other_owner.id)
        own_membership = UserGroupMember.objects.create(user_id=own_user.id, group_id=own_group.id)
        other_membership = UserGroupMember.objects.create(user_id=other_user.id, group_id=other_group.id)

        request = RequestFactory().post(
            "/api/users/clear-all/",
            data=json.dumps({"include_groups": True}),
            content_type="application/json",
        )
        request.tenant = self.tenant
        request.session = {"service_user": {"user_type": "owner", "owner_id": self.owner.id}}

        with schema_context(self.tenant.schema_name):
            with self.assertNumQueries(14):
                response = views.api_users_clear_all(request)

        self.assertEqual(response.status_code, 200)
        result = json.loads(response.content)
        self.assertEqual(result["users_deleted"], 1)
        self.assertEqual(result["groups_deleted"], 1)
        self.assertFalse(User.objects.filter(id=own_user.id).exists())
        self.assertTrue(User.objects.filter(id=other_user.id).exists())
        self.assertFalse(UserGroup.objects.filter(id=own_group.id).exists())
        self.assertTrue(UserGroup.objects.filter(id=other_group.id).exists())
        self.assertFalse(UserGroupMember.objects.filter(id=own_membership.id).exists())
        self.assertTrue(UserGroupMember.objects.filter(id=other_membership.id).exists())

    def test_owner_admin_login_can_create_then_list_users_on_ready_tenant(self):
        tenant_path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}"
        login_response = self.client.post(
            f"{tenant_path}/api/owner-admin-login/",
            data=json.dumps({
                "email": self.owner.email,
                "password": "secret123",
                "tenant_slug": self.tenant.subdomain,
                "tenant_id": self.tenant.id,
            }),
            content_type="application/json",
        )
        self.assertEqual(login_response.status_code, 200, login_response.content)

        create_response = self.client.post(
            f"{tenant_path}/api/users/",
            data=json.dumps({
                "full_name": "Owner Created User",
                "registration_number": "BCIT-OWNER-001",
            }),
            content_type="application/json",
        )
        self.assertEqual(create_response.status_code, 201, create_response.content)

        for suffix in ("", "?page_size=100&page=1"):
            with self.subTest(suffix=suffix):
                response = self.client.get(f"{tenant_path}/api/users/{suffix}")
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()["data"][0]["registration_number"], "BCIT-OWNER-001")

    def test_tenant_signup_setting_get_is_public(self):
        self.client.post(f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/", follow=True)

        response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/signup-setting/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["success"])

    def test_groups_page_and_groups_api_get_are_public(self):
        self.client.post(f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/", follow=True)

        page_response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/groups/",
        )
        api_response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/groups/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(page_response.status_code, 200)
        self.assertContains(page_response, 'const OWNER_DIRECTORY_ACCESS = false;')
        self.assertNotContains(page_response, 'Group summaries are available')
        self.assertNotContains(page_response, 'Owner sign-in is required')
        self.assertEqual(api_response.status_code, 200)
        payload = json.loads(api_response.content)
        self.assertTrue(payload["success"])

    def test_owner_groups_page_receives_same_tenant_directory_and_groups(self):
        tenant_path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}"
        group_response = self.client.post(
            f"{tenant_path}/api/groups/",
            data=json.dumps({"group_name": "System Group", "max_members": 10}),
            content_type="application/json",
        )
        self.assertEqual(group_response.status_code, 201, group_response.content)
        user_response = self.client.post(
            f"{tenant_path}/api/users/",
            data=json.dumps({
                "full_name": "System Member",
                "registration_number": "SYSTEM-001",
                "group_name": "System Group",
            }),
            content_type="application/json",
        )
        self.assertEqual(user_response.status_code, 201, user_response.content)

        page_response = self.client.get(f"{tenant_path}/groups/")
        groups_response = self.client.get(f"{tenant_path}/api/groups/?include_members=1")
        users_response = self.client.get(f"{tenant_path}/api/users/?page_size=100&page=1")

        self.assertEqual(page_response.status_code, 200)
        self.assertContains(page_response, 'const OWNER_DIRECTORY_ACCESS = true;')
        self.assertNotContains(page_response, 'Group summaries are available')
        self.assertEqual(users_response.status_code, 200)
        self.assertEqual(users_response.json()["data"][0]["registration_number"], "SYSTEM-001")
        self.assertEqual(groups_response.status_code, 200)
        self.assertEqual(groups_response.json()["data"][0]["members"][0]["display_name"], "System Member")

    def test_public_group_member_summary_has_contact_details_for_group_members(self):
        group = UserGroup.objects.create(
            group_name="Public Group", max_members=10, created_by=self.owner.id
        )
        user = User.objects.create(
            full_name="Visible Group Member",
            registration_number="PUBLIC-GROUP-001",
            email="private@example.com",
            phone="123456",
            created_by=self.owner.id,
            group_name=group.group_name,
        )
        UserGroupMember.objects.create(user_id=user.id, group_id=group.id, status="active")

        self.client.post(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/",
            follow=True,
        )
        path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/groups/?include_members=1"
        # django-tenants emits four schema switches and pagination counts the
        # group queryset. The final bulk user-name query makes this bounded at
        # ten queries, regardless of how many members the group contains.
        with self.assertNumQueries(10):
            response = self.client.get(path, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

        self.assertEqual(response.status_code, 200)
        member = response.json()["data"][0]["members"][0]
        self.assertEqual(member["display_name"], "Visible Group Member")
        self.assertEqual(member["registration_number"], "PUBLIC-GROUP-001")
        self.assertEqual(member["phone"], "123456")
        self.assertEqual(member["group_name"], "Public Group")

    def test_public_members_endpoint_lists_active_member_fields_without_owner_auth(self):
        User.objects.create(
            full_name="Public Directory Member",
            registration_number="PUBLIC-002",
            phone="5550100",
            case_info="Needs follow-up",
            created_by=self.owner.id,
        )
        self.client.post(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/",
            follow=True,
        )
        response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/public-members/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        member = response.json()["data"][0]
        self.assertEqual(member["full_name"], "Public Directory Member")
        self.assertEqual(member["phone"], "5550100")
        self.assertEqual(member["case_info"], "Needs follow-up")

    def test_properties_and_external_tables_pages_are_public(self):
        self.client.post(f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/", follow=True)

        properties_response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/properties/",
        )
        tables_response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/external-tables/",
        )

        self.assertEqual(properties_response.status_code, 200)
        self.assertEqual(tables_response.status_code, 200)

    def test_public_service_external_tables_page_returns_200(self):
        response = self.client.get('/service/external-tables/')
        self.assertEqual(response.status_code, 200)

    def test_public_service_external_tables_api_returns_empty_list(self):
        response = self.client.get('/service/api/external-tables/', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload['success'])
        self.assertEqual(payload['data'], [])
        self.assertEqual(payload['meta']['total_count'], 0)

    def test_tenant_properties_api_persists_to_database_and_is_publicly_readable(self):
        create_response = self.client.post(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/properties/",
            data=json.dumps(
                {
                    "item_name": "Black Wallet",
                    "description": "Wallet found near the hall",
                    "category": "other",
                    "location": "Main Hall",
                    "date_found": "2026-04-16",
                    "image_url": "https://example.com/wallet.jpg",
                    "contact_info": "finder@example.com",
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(create_response.status_code, 201)

        self.client.post(f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/", follow=True)

        list_response = self.client.get(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/properties/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(list_response.status_code, 200)
        payload = json.loads(list_response.content)
        self.assertTrue(payload["success"])
        self.assertEqual(len(payload["data"]), 1)
        self.assertEqual(payload["data"][0]["item_name"], "Black Wallet")

    def test_user_group_assignment_and_move_keep_memberships_in_sync(self):
        base_path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api"
        first_group = UserGroup.objects.create(
            group_name="Group A", max_members=10, created_by=self.owner.id
        )
        second_group = UserGroup.objects.create(
            group_name="Group B", max_members=10, created_by=self.owner.id
        )

        create_response = self.client.post(
            f"{base_path}/users/",
            data=json.dumps({
                "full_name": "Grouped Member",
                "registration_number": "GROUP-001",
                "group_name": first_group.group_name,
            }),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(create_response.status_code, 201)
        user_id = create_response.json()["data"]["id"]

        first_group.refresh_from_db()
        self.assertEqual(first_group.current_members, 1)
        self.assertTrue(UserGroupMember.objects.filter(
            user_id=user_id, group_id=first_group.id, status="active"
        ).exists())

        move_response = self.client.post(
            f"{base_path}/groups/move-member/",
            data=json.dumps({"user_id": user_id, "target_group_id": second_group.id}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(move_response.status_code, 200)
        self.assertFalse(UserGroupMember.objects.filter(
            user_id=user_id, group_id=first_group.id, status="active"
        ).exists())
        self.assertTrue(UserGroupMember.objects.filter(
            user_id=user_id, group_id=second_group.id, status="active"
        ).exists())
        self.assertEqual(User.objects.get(id=user_id).group_name, second_group.group_name)

        # The system-index "add member" action uses this user update endpoint.
        # It must recreate the canonical membership rather than only changing
        # the legacy group_name string.
        update_response = self.client.put(
            f"{base_path}/users/{user_id}/",
            data=json.dumps({"group_name": first_group.group_name}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(update_response.status_code, 200)
        membership = UserGroupMember.objects.get(user_id=user_id, group_id=first_group.id)
        self.assertEqual(User.objects.get(id=user_id).group_name, first_group.group_name)

        # Removing that membership must also clear the denormalized user field
        # so the groups and user-management screens cannot disagree.
        remove_response = self.client.delete(
            f"{base_path}/group-members/{membership.id}/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(remove_response.status_code, 200)
        self.assertEqual(User.objects.get(id=user_id).group_name, "")

        groups_response = self.client.get(
            f"{base_path}/groups/?include_members=1", HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        groups_by_id = {group["id"]: group for group in groups_response.json()["data"]}
        self.assertEqual(groups_by_id[first_group.id]["members"], [])
        self.assertEqual(groups_by_id[second_group.id]["members"], [])

    def test_public_property_claim_cannot_change_owner_managed_fields(self):
        prop = Property.objects.create(
            item_name="Original Wallet",
            description="Found by reception",
            category="other",
            location="Reception",
            created_by=self.owner.id,
        )
        path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/properties/{prop.id}/"
        self.client.post(f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/logout/", follow=True)

        response = self.client.put(
            path,
            data=json.dumps({
                "status": "claimed",
                "claimant_name": "Claimant",
                "claimant_contact": "claimant@example.com",
                "claim_proof": "Receipt",
                "item_name": "Attempted overwrite",
                "location": "Attempted overwrite",
            }),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200)
        prop.refresh_from_db()
        self.assertEqual(prop.status, "claimed")
        self.assertEqual(prop.claimant_name, "Claimant")
        self.assertEqual(prop.item_name, "Original Wallet")
        self.assertEqual(prop.location, "Reception")

    def test_manual_membership_add_keeps_existing_group_and_enforces_owner_scope(self):
        user = User.objects.create(full_name="Multi Group User", registration_number="MULTI-001", created_by=self.owner.id)
        first = UserGroup.objects.create(group_name="Existing Group", created_by=self.owner.id)
        target = UserGroup.objects.create(group_name="Additional Group", created_by=self.owner.id)
        other_owner = OwnerUser.objects.create(email="multi-other@example.com", program_name="Other", password="hash", is_owner=True, is_active=True)
        outside = UserGroup.objects.create(group_name="Outside Scope", created_by=other_owner.id)
        UserGroupMember.objects.create(user_id=user.id, group_id=first.id, status="active")
        base = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/group-members/"

        response = self.client.post(base, data=json.dumps({"user_id": user.id, "group_id": target.id}), content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(set(UserGroupMember.objects.filter(user_id=user.id, status="active").values_list("group_id", flat=True)), {first.id, target.id})
        denied = self.client.post(base, data=json.dumps({"user_id": user.id, "group_id": outside.id}), content_type="application/json")
        self.assertEqual(denied.status_code, 404)

    def test_excel_import_skips_duplicates_and_preserves_multiple_group_memberships(self):
        from io import BytesIO
        from openpyxl import Workbook, load_workbook
        from django.core.files.uploadedfile import SimpleUploadedFile

        existing = User.objects.create(full_name="Existing", registration_number="EXCEL-DUP", created_by=self.owner.id)
        existing_group = UserGroup.objects.create(group_name="Prior Group", created_by=self.owner.id)
        UserGroupMember.objects.create(user_id=existing.id, group_id=existing_group.id, status="active")
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["Full Name", "Registration Number", "Phone Number", "Groups"])
        sheet.append(["Duplicate Original", "EXCEL-DUP", "111", "Review Group"])
        sheet.append(["New Person", "EXCEL-NEW", "222", "Review Group, Second Group"])
        source = BytesIO()
        workbook.save(source)
        upload = SimpleUploadedFile("users.xlsx", source.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        base = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/users/excel/"

        response = self.client.post(base, {"file": upload}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["summary"], {"total_rows_processed": 2, "successfully_imported": 1, "duplicates_skipped": 1, "validation_errors": 0})
        existing.refresh_from_db()
        self.assertEqual(existing.full_name, "Existing")
        imported = User.objects.get(registration_number="EXCEL-NEW")
        imported_group_ids = set(UserGroupMember.objects.filter(user_id=imported.id, status="active").values_list("group_id", flat=True))
        self.assertEqual(len(imported_group_ids), 2)
        report = self.client.get(base + "?report=skipped")
        report_sheet = load_workbook(BytesIO(report.content), read_only=True).active
        self.assertEqual(list(report_sheet.iter_rows(min_row=2, values_only=True))[0], ("Duplicate Original", "EXCEL-DUP", "111", "Review Group"))
        export = self.client.get(base)
        export_sheet = load_workbook(BytesIO(export.content), read_only=False).active
        self.assertEqual(tuple(cell.value for cell in export_sheet[1]), ("Full Name", "Registration Number", "Phone Number", "Groups"))
        self.assertEqual(export_sheet["A1"].fill.fgColor.rgb, "FFD1FAE5")
        self.assertEqual(export_sheet["A1"].font.color.rgb, "FF047857")
        self.assertEqual(export_sheet.freeze_panes, "A2")
        self.assertEqual(export_sheet.auto_filter.ref, export_sheet.dimensions)
        self.assertEqual(len(list(export_sheet.iter_rows(min_row=2, values_only=True))), 2)
