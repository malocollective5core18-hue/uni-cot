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
from django_tenants.utils import schema_context
from django.contrib.auth.hashers import check_password, make_password
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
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
        self.tenant = SimpleNamespace(
            id=501,
            schema_name='bcit',
            subdomain='bcit',
            tenant_key='B' * 20,
            is_active=True,
            owner_id=73,
        )
        self.source = {'filename': 'students.xlsx', 'student_sheet_name': 'Students', 'version': 12}
        self.indexed = {'institution_title': 'NIT', 'courses': []}

    def _request(self, path='/api/timetable/catalogue/', **headers):
        request = RequestFactory().get(path, **headers)
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
        return request

    def test_tenant_prefixed_configuration_route_dispatches_and_unprefixed_remains_supported(self):
        route_path = (
            f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
            '/api/timetable/configuration/'
        )
        for path in (route_path, '/api/timetable/configuration/'):
            request = RequestFactory().put(path, data='{}', content_type='application/json')
            request.tenant = self.tenant
            request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
            matched = resolve(path)
            with patch('service.views._has_owner_admin_access', return_value=True):
                response = matched.func(request, **matched.kwargs)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.content)['error_code'], 'INVALID_CONFIGURATION')

    def test_tenant_prefixed_configuration_rejects_route_identity_mismatch_before_authorization(self):
        path = f'/t/other/{self.tenant.id}/{self.tenant.tenant_key}/api/timetable/configuration/'
        request = RequestFactory().put(path, data='{}', content_type='application/json')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
        matched = resolve(path)
        with patch(
            'service.views._has_owner_admin_access',
            side_effect=AssertionError('route mismatch must fail before authorization'),
        ):
            response = matched.func(request, **matched.kwargs)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)['error_code'], 'CONFIGURATION_TENANT_MISMATCH')

    def test_missing_tenant_state_is_a_successful_unconfigured_result(self):
        request = self._request()
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(views.TenantTimetableState.objects, 'filter', return_value=Mock(first=Mock(return_value=None))):
            response = views.api_owner_timetable_catalogue(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['revision'], 1)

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
        payload = json.loads(response.content)
        self.assertEqual(payload['total_matches'], 3)
        self.assertTrue(payload['cohort_suggestions_complete'])
        self.assertEqual(payload['total_cohorts'], len(payload['cohort_suggestions']))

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

    def test_unhandled_exception_traceback_and_response_share_same_error_id(self):
        from django.core.handlers.exception import response_for_exception

        client_id = 'UNI-TT-CLIENT-TRACEBACK-0001'
        request = self._request(
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{'B' * 20}/api/timetable/catalogue/",
            HTTP_X_CLIENT_REQUEST_ID=client_id,
        )
        with override_settings(DEBUG=False):
            try:
                raise RuntimeError('simulated exception before catalogue view')
            except RuntimeError as error:
                with self.assertLogs('core.timetable_diagnostics', level='ERROR') as captured:
                    response = response_for_exception(request, error)

        error_id = request._timetable_error_id
        log_output = '\n'.join(captured.output)
        payload = json.loads(response.content)

        self.assertIn(error_id, log_output)
        self.assertIn(client_id, log_output)
        self.assertIn('RuntimeError: simulated exception before catalogue view', log_output)
        self.assertEqual(response['X-Error-ID'], error_id)
        self.assertEqual(payload['error_id'], error_id)
        self.assertEqual(payload['client_request_id'], client_id)

    def test_unhandled_error_handler_does_not_reread_a_failed_session_store(self):
        request = self._request(HTTP_X_CLIENT_REQUEST_ID='UNI-TT-CLIENT-SESSION-FAIL-0001')
        request.session = Mock()
        request.session.get.side_effect = RuntimeError('session cache unavailable')

        response = views.timetable_catalogue_server_error(request)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content)['client_request_id'], 'UNI-TT-CLIENT-SESSION-FAIL-0001')

    def test_public_service_and_tenant_prefixed_catalogue_urls_resolve(self):
        paths = (
            '/api/timetable/catalogue/',
            '/service/api/timetable/catalogue/',
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{'B' * 20}/api/timetable/catalogue/",
        )
        for path in paths:
            self.assertIs(resolve(path).func, views.api_owner_timetable_catalogue)

    def test_tenant_prefixed_catalogue_dispatch_accepts_route_arguments(self):
        path = f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/timetable/catalogue/"
        request = self._request(path)
        matched = resolve(path)

        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ) as read_catalogue, patch.object(
            views.TenantTimetableState.objects,
            'filter',
            return_value=Mock(first=Mock(return_value=None)),
        ):
            response = matched.func(request, **matched.kwargs)

        self.assertEqual(response.status_code, 200)
        read_catalogue.assert_called_once_with(request)

    def test_tenant_prefixed_catalogue_search_queries_reach_processing_logic(self):
        path_template = (
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}"
            '/api/timetable/catalogue/'
        )
        for query in ('C', 'CI', 'CIC', 'CICT'):
            request = self._request(f'{path_template}?q={query}')
            matched = resolve(path_template)
            with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
                views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
            ) as read_catalogue:
                response = matched.func(request, **matched.kwargs)

            payload = json.loads(response.content)
            self.assertEqual(response.status_code, 200)
            self.assertIs(payload['success'], True)
            self.assertEqual(payload['total_matches'], 0)
            read_catalogue.assert_called_once_with(request)

    def test_tenant_prefixed_catalogue_with_state_remains_compatible(self):
        path_template = (
            f"/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}"
            '/api/timetable/catalogue/'
        )
        path = f'{path_template}?with_state=1'
        request = self._request(path)
        matched = resolve(path_template)

        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(
            views.TenantTimetableState.objects,
            'filter',
            return_value=Mock(first=Mock(return_value=None)),
        ):
            response = matched.func(request, **matched.kwargs)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['revision'], 1)

    def test_unprefixed_catalogue_route_remains_compatible(self):
        request = self._request('/api/timetable/catalogue/')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, self.indexed)
        ), patch.object(
            views.TenantTimetableState.objects,
            'filter',
            return_value=Mock(first=Mock(return_value=None)),
        ):
            response = views.api_owner_timetable_catalogue(request)

        self.assertEqual(response.status_code, 200)

    def test_manipulated_tenant_route_identity_is_rejected(self):
        mismatches = (
            ('wrong', self.tenant.id, self.tenant.tenant_key),
            (self.tenant.subdomain, 502, self.tenant.tenant_key),
            (self.tenant.subdomain, self.tenant.id, 'C' * 20),
        )
        for tenant_slug, tenant_id, tenant_key in mismatches:
            request = self._request(
                f"/t/{tenant_slug}/{tenant_id}/{tenant_key}/api/timetable/catalogue/"
            )
            with patch(
                'service.views._has_owner_admin_access',
                side_effect=AssertionError('tenant mismatch must fail before authorization'),
            ):
                response = views.api_owner_timetable_catalogue(
                    request,
                    tenant_slug=tenant_slug,
                    tenant_id=tenant_id,
                    tenant_key=tenant_key,
                )

            payload = json.loads(response.content)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(payload['error_code'], 'CATALOGUE_TENANT_MISMATCH')

    def test_catalogue_groups_all_modules_under_the_matching_cohort(self):
        indexed = {'institution_title': 'NIT', 'courses': [
            {'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'availability': [{'day': 'Wednesday', 'time': '11:00–13:00', 'venue': 'Lab 1'}], 'schedules': []},
            {'cohort': 'CICT (140)', 'code': 'ITT 05109', 'title': 'Computer Networking',
             'availability': [{'day': 'Thursday', 'time': '09:00–11:00', 'venue': 'Lab 2'}], 'schedules': []},
            {'cohort': 'BCIT (120)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'availability': [{'day': 'Friday', 'time': '11:00–13:00', 'venue': 'Lab 3'}], 'schedules': []},
        ]}
        request = self._request('/api/timetable/catalogue/?q=ITT%2005109')
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
        ):
            response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['total_cohorts'], 1)
        self.assertEqual(payload['cohort_suggestions'][0]['cohort'], 'CICT (140)')
        self.assertEqual(
            {module['code'] for module in payload['cohort_suggestions'][0]['modules']},
            {'ITT 05108', 'ITT 05109'},
        )

    def test_cohort_configuration_publishes_all_modules_without_weakening_validation(self):
        from contextlib import nullcontext

        indexed = {'institution_title': 'NIT', 'courses': [
            {'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
             'schedules': [{'id': 's1', 'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
                            'day': 'Wednesday', 'startSlot': 4, 'duration': 2, 'venue': 'Lab 1'}]},
            {'cohort': 'CICT (140)', 'code': 'ITT 05109', 'title': 'Computer Networking',
             'schedules': [{'id': 's2', 'cohort': 'CICT (140)', 'code': 'ITT 05109', 'title': 'Computer Networking',
                            'day': 'Thursday', 'startSlot': 2, 'duration': 2, 'venue': 'Lab 2'}]},
        ]}
        path = (
            f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
            '/api/timetable/configuration/'
        )
        request = RequestFactory().put(
            path,
            data=json.dumps({'cohort': 'CICT (140)', 'source_version': 12, 'expected_revision': 1}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
        matched = resolve(path)

        source_query = Mock()
        source_query.values_list.return_value.first.return_value = 12
        state_row = SimpleNamespace(
            state={'schedules': [], 'published': False}, revision=1, source_version=12, save=Mock()
        )
        tenant_state_lock = Mock()
        tenant_state_lock.get_or_create.return_value = (state_row, False)
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
        ), patch.object(views.transaction, 'atomic', return_value=nullcontext()), patch.object(
            views, 'schema_context', return_value=nullcontext()
        ), patch.object(
            views.FounderTimetableSource.objects, 'select_for_update', return_value=Mock(filter=Mock(return_value=source_query))
        ), patch.object(
            views.TenantTimetableState.objects, 'select_for_update', return_value=tenant_state_lock
        ):
            response = matched.func(request, **matched.kwargs)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['schedule_count'], 2)
        self.assertEqual(state_row.state['configured_course']['cohort'], 'CICT (140)')
        self.assertEqual(len(state_row.state['configured_course']['modules']), 2)
        self.assertEqual({item['code'] for item in state_row.state['schedules']}, {'ITT 05108', 'ITT 05109'})
        state_row.save.assert_called_once()

    def test_cohort_configuration_rejects_unknown_timetable_titles(self):
        path = (
            f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
            '/api/timetable/configuration/'
        )
        request = RequestFactory().put(
            path,
            data=json.dumps({'cohort': 'NOT A REAL COURSE', 'source_version': 12, 'expected_revision': 1}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.tenant.owner_id}}
        matched = resolve(path)
        indexed = {'institution_title': 'NIT', 'courses': [{
            'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance',
            'schedules': [{'id': 's1', 'cohort': 'CICT (140)', 'code': 'ITT 05108', 'title': 'Computer Maintenance'}],
        }]}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(self.source, indexed)
        ):
            response = matched.func(request, **matched.kwargs)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['error_code'], 'COURSE_NOT_IN_SOURCE')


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
        "https://34.35.47.111:3000",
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

    def test_index_showcase_renders_before_blog_without_queries(self):
        self._assert_showcase("index.html")

    def test_welcome_showcase_renders_before_blog_without_queries(self):
        self._assert_showcase("welcome.html")


class TenantLivePollingTemplateTests(SimpleTestCase):
    def test_user_management_zoom_scales_table_like_external_tables(self):
        dashboard = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        external_tables = (settings.BASE_DIR / 'templates' / 'external_tables.html').read_text()
        user_table = dashboard[dashboard.index('.user-table {'):dashboard.index('.user-table th {')]
        external_table_start = external_tables.index('        .data-table {')
        external_table_end = external_tables.index('        .data-table th {', external_table_start)
        external_table = external_tables[external_table_start:external_table_end]

        self.assertIn('width: calc(100% / var(--user-table-zoom));', user_table)
        self.assertIn('transform: scale(var(--user-table-zoom));', user_table)
        self.assertIn('transform-origin: top left;', user_table)
        self.assertIn('font-size: var(--user-table-font-base);', user_table)
        self.assertIn('font-size: 0.95rem;', dashboard)
        self.assertIn('font-size: 0.92rem;', dashboard)
        self.assertIn('Math.max(0.4, zoom)', dashboard)
        self.assertIn('Math.max(0.4, Number(zoom) || 0.88)', dashboard)
        self.assertIn('width: calc(100% / var(--table-zoom));', external_table)
        self.assertIn('transform: scale(var(--table-zoom));', external_table)
        self.assertIn('onclick="changeUserManagementTableZoom(-0.1)"', dashboard)
        self.assertIn('onclick="changeUserManagementTableZoom(0.1)"', dashboard)
        self.assertIn("const USER_MANAGEMENT_TABLE_ZOOM_KEY = 'user_management_table_zoom';", dashboard)

    def test_selected_timetable_course_is_used_in_footer_and_download_title(self):
        dashboard = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        scripts = (settings.BASE_DIR / 'templates' / 'timetable/_scripts.html').read_text()
        self.assertIn('id="selectedCourseFooter"', dashboard)
        self.assertIn('selectedCourseName || selectedCourseFooter.dataset.defaultCourse', scripts)
        self.assertIn('${state.cohort} Academic Timetable', scripts)
        self.assertIn('document.title = `${String(state.cohort', scripts)

    def test_founder_exam_upload_has_real_progress_cancel_and_error_id_controls(self):
        source = (settings.BASE_DIR / 'templates' / 'admin_only/founder_SAAS_system_control.html').read_text()
        self.assertIn('new XMLHttpRequest()', source)
        self.assertIn('xhr.upload.onprogress', source)
        self.assertIn('100% transferred · validating workbook, inspecting exam sections, and saving securely', source)
        self.assertIn('data-exam-cancel="{{ source.type }}"', source)
        self.assertIn('activeRequest.xhr.abort()', source)
        self.assertIn('refreshExamSourceAfterCancel', source)
        self.assertIn('data-copy-exam-error="{{ source.type }}"', source)
        self.assertIn('navigator.clipboard.writeText(errorId)', source)
        self.assertIn('exam-download-button[aria-busy="true"]::after', (settings.BASE_DIR / 'templates/timetable/_styles.html').read_text())
        self.assertIn('data-exam-download="supplementary"', (settings.BASE_DIR / 'templates/timetable/_content.html').read_text())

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
        self.assertIn('Configure academic timetable', owner)

        timetable_content = (templates / 'timetable/_content.html').read_text()
        self.assertIn('id="openCourseCatalogueBtn"', timetable_content)
        self.assertIn('id="courseCatalogueDialog"', timetable_content)
        self.assertIn('id="courseCatalogueSearch"', timetable_content)
        self.assertIn('course code, course name or cohort', timetable_content)
        self.assertIn('function renderCourseCatalogue(query = \'\')', timetable_scripts)
        self.assertIn('function selectCatalogueCourse(scheduleId)', timetable_scripts)
        self.assertIn('handleScheduleClick(selected.id)', timetable_scripts)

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
        scripts = (templates / 'timetable/_scripts.html').read_text()
        styles = (templates / 'timetable/_styles.html').read_text()
        content = (templates / 'timetable/_content.html').read_text()
        for template in (dashboard, standalone, founder):
            self.assertIn("vendor/xlsx.full.min.js", template)
            self.assertNotIn('cdn.sheetjs.com', template)
        self.assertIn("if (!window.XLSX || typeof window.XLSX.read !== 'function')", scripts)
        self.assertIn('await init();', scripts)
        self.assertIn('state.timetableLoadError', scripts)
        for obsolete_popup_reference in (
            'courseCatalogue', 'course-catalogue-', 'openCourseCatalogueBtn',
            'renderCourseCatalogue', 'selectCatalogueCourse',
        ):
            self.assertNotIn(obsolete_popup_reference, scripts)
            self.assertNotIn(obsolete_popup_reference, styles)
            self.assertNotIn(obsolete_popup_reference, content)

    def test_schedule_management_uses_native_timetable_section(self):
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        section = source[source.index('id="timetableDashboardSection"'):source.index('<!-- Image Slider Container -->')]
        self.assertIn('{% include "timetable/_content.html" %}', section)
        self.assertIn('hidden', section)
        self.assertNotIn('id="scheduleManagementFrame"', source)
        self.assertNotIn('scheduleManagementFrame', source)
        self.assertNotIn('uni-cot-timetable-frame-height', source)
        opener = source[source.index('async function openScheduleManagement()'):source.index('async function openSystemSettings()')]
        self.assertLess(opener.index("ensureOwnerAdminSectionAccess('Schedule and Venue Management')"), opener.index('activateIntegratedTimetable(true)'))
        self.assertIn("classList.add('timetable-section-open')", source)
        self.assertIn("classList.remove('timetable-section-open'", source)

    def test_timetable_navigation_permission_flow_executes_without_global_permission(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required to execute the dashboard navigation functions.')
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        module_source = (settings.BASE_DIR / 'templates' / 'timetable' / '_scripts.html').read_text()

        def extract_function(name):
            start = source.index(f'async function {name}(')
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
            'openTimetableShortcut', 'openScheduleManagement',
        ))
        self.assertNotIn('CAN_MANAGE', functions)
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
  setManagementAccess: async (value) => { calls.push(['set', value]); managerGranted = value && canManage; return managerGranted; },
  getManagementAccessError: () => 'Platform administrator authentication is required.'
} };
const document = { getElementById: (id) => id === 'timetablePermissionNotice'
  ? { set hidden(value) { noticeShown = !value; } }
  : id === 'timetablePermissionMessage' ? { set textContent(value) {} }
  : { classList: { remove() {} } } };
async function hasOwnerAdminSession() { return ownerSession; }
async function ensureOwnerAdminSectionAccess() { gateChecks++; return ownerGate; }
function activateIntegratedTimetable(edit) { if (edit) managementOpened = true; else readerOpened = true; }
'''
        scenarios = r'''
(async () => {
  // Public visitors open the integrated reader without an owner prompt or edit grant.
  await openTimetableShortcut();
  assert.equal(readerOpened, true); assert.equal(managerGranted, false); assert.equal(gateChecks, 0);

  // An unauthenticated tenant owner stays a reader from the shortcut.
  readerOpened = false; IS_OWNER_TENANT_CONTEXT = true; ownerSession = false;
  await openTimetableShortcut();
  assert.equal(readerOpened, true); assert.equal(managerGranted, false);

  // The admin card gates access; an authenticated owner proceeds to the backend check.
  ownerSession = true; readerOpened = false; ownerGate = true;
  await openScheduleManagement();
  assert.equal(gateChecks, 1); assert.equal(managementOpened, true);
  assert.equal(managerGranted, false); assert.equal(noticeShown, true);

  // A server-authorized platform admin bypasses the tenant-owner login gate.
  IS_OWNER_TENANT_CONTEXT = true; canManage = true; ownerSession = false; gateChecks = 0;
  await openScheduleManagement();
  assert.equal(gateChecks, 0); assert.equal(managerGranted, true);

  // A denied owner is stopped before the timetable is opened.
  ownerGate = false; canManage = false; managementOpened = false;
  await openScheduleManagement();
  assert.equal(managementOpened, false);
  console.log('timetable navigation scenarios passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(
            [node, '-e', harness + '\n' + functions + '\n' + scenarios],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('scenarios passed', result.stdout)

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
        self.assertIn('exam_tt_seen_${examType}', rendered)
        self.assertIn("contentType.includes('application/pdf')", rendered)

        self.assertIn('expected_revision: stateRevision', rendered)
        self.assertIn('const overrides = new Map();', rendered)
        self.assertIn('overrides.get(key(item))?.shift()', rendered)
        self.assertIn('id="managerCohortNav"', rendered)
        self.assertIn("document.getElementById('cohortHeading').textContent = `${state.cohort} • ${state.week}`;", rendered)
        self.assertIn("button.setAttribute('aria-label', `Select ${cohort}`);", rendered)
        self.assertIn('button.active.has-period-badge .cohort-nav-label{display:none}', rendered)
        self.assertNotIn('button.active .cohort-nav-label{display:none}', rendered)
        self.assertIn("cohortLabel.className = 'cohort-nav-label';", rendered)
        self.assertIn('#printTimetableBtn{margin-left:auto;white-space:nowrap;height:24px;min-height:24px;padding:0 7px;font-size:.62rem;gap:3px;border-radius:6px}', rendered)
        self.assertIn('getNextPeriodForCohort', rendered)
        self.assertIn("badge.textContent = cancelled ? 'NOT HELD' : period.venue || 'Venue TBC';", rendered)
        self.assertIn('max-width:min(30vw,180px)', rendered)
        self.assertIn("badge.setAttribute('aria-label', badge.title);", rendered)
        self.assertIn('!tempHides(item)', rendered)
        self.assertIn('if (!REAL_TENANT || !window.TenantLive) return;', rendered)
        self.assertIn('NOT HELD', rendered)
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

    def test_timetable_shortcut_and_admin_schedule_card_are_hit_testable_and_keyboard_accessible(self):
        source = (settings.BASE_DIR / 'templates' / 'system_index.html').read_text()
        shortcut = source[source.index('class="timetable-shortcut"'):source.index('<!-- Image Slider Container -->')]
        self.assertIn('onclick="openTimetableShortcut()"', shortcut)
        self.assertIn('z-index:1001;', shortcut)
        self.assertIn('cursor:pointer;pointer-events:auto', shortcut)
        slider_start = source.index('.image-slider-container {')
        slider_end = source.index('.image-slider-container.open', slider_start)
        slider_styles = source[slider_start:slider_end]
        slider_z = int(re.search(r'z-index:\s*(\d+)', slider_styles).group(1))
        shortcut_z = int(re.search(r'z-index:(\d+)', shortcut).group(1))
        self.assertGreater(shortcut_z, slider_z)

        card_start = source.index('<a class="admin-dashboard-card menu-card timetable-admin-card"')
        card_end = source.index('</a>', card_start) + len('</a>')
        card = source[card_start:card_end]
        self.assertIn('href="#timetable"', card)
        self.assertIn('aria-label="Open Schedule and Venue Management"', card)
        self.assertIn('onclick="event.preventDefault(); openScheduleManagement()"', card)
        self.assertIn("ensureOwnerAdminSectionAccess('Schedule and Venue Management')", source)
        self.assertIn('.timetable-shortcut:focus-visible,.timetable-admin-card:focus-visible', source)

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

    def test_manager_cohort_label_is_hidden_only_when_its_period_badge_is_rendered(self):
        response = views.timetable(RequestFactory().get('/timetable/?demo=1'))
        rendered = response.content.decode()
        nav_renderer = rendered[
            rendered.index('function renderManagerCohortNav()'):rendered.index('function getNextPeriodForCohort(')
        ]
        period_block = nav_renderer[
            nav_renderer.index('if (period) {'):nav_renderer.index("button.addEventListener('click'")
        ]

        self.assertIn('button.classList.toggle(\'active\', isSelectedCohort);', nav_renderer)
        self.assertIn('if (period) {', nav_renderer)
        self.assertLess(
            period_block.index('button.appendChild(badge);'),
            period_block.index("button.classList.add('has-period-badge');"),
        )
        self.assertIn("const cancelled = period.status === 'HAKIPO';", period_block)
        self.assertIn("cancelled ? 'NOT HELD'", period_block)
        self.assertIn('nav.replaceChildren();', nav_renderer)
        self.assertIn('state.cohort = cohort;', nav_renderer)
        self.assertIn('render();', nav_renderer)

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
            for key in ('test1', 'test2', 'ue')
        }

    def test_mock_based_reader_put_is_rejected(self):
        """Mock-based authorization check; it does not exercise the database."""
        request = RequestFactory().put('/t/tenant/1/key/api/timetable/state/', data=b'{}')
        request.tenant = self._tenant()
        request.session = {'service_user': {'user_type': 'member', 'owner_id': 12}}
        with patch('core.views.is_platform_admin_request', return_value=False):
            response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 403)

    def test_mock_based_unauthenticated_put_is_rejected(self):
        """Mock-based unauthenticated check; it does not exercise the database."""
        request = RequestFactory().put('/t/tenant/1/key/api/timetable/state/', data=b'{}')
        request.tenant = self._tenant()
        request.session = {}
        with patch('core.views.is_platform_admin_request', return_value=False):
            response = views.api_timetable_state(request)
        self.assertEqual(response.status_code, 403)

    def test_mock_based_malformed_and_invalid_utf8_json_are_rejected(self):
        """Mock-based payload checks; they do not exercise the database."""
        with patch('core.views.is_platform_admin_request', return_value=True), patch.object(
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
        with query_context, patch('core.views.is_platform_admin_request', return_value=True), patch.object(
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
            for key in ('test1', 'test2', 'ue')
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

        anonymous_demo = self.client.get('/timetable/?demo=1&manage=1&tenant_key=forged')
        self.assertEqual(anonymous_demo.status_code, 200)
        self.assertContains(anonymous_demo, 'class="timetable-component timetable-reader"')
        self.assertContains(anonymous_demo, 'let CAN_MANAGE = false;')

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

        founder_demo = self.client.get('/timetable/?demo=1&manage=1&tenant_key=forged')
        self.assertEqual(founder_demo.status_code, 200)
        self.assertContains(founder_demo, 'class="timetable-component timetable-manager"')
        self.assertContains(founder_demo, 'let CAN_MANAGE = true;')
        self.assertEqual(self.client.get('/api/founder/timetable-source/?tenant_key=forged').status_code, 200)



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
        ), patch.object(views, '_invalidate_api_cache'):
            response = views.api_signup_setting(request)

        self.assertEqual(queries, [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['data']['signup_allowed'], True)
        self.assertEqual(setting.setting_value, 'true')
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
            # django-tenants emits six schema switches; transaction.atomic()
            # emits a savepoint/release pair in TestCase, alongside five
            # bounded business queries.
            self.assertNumQueries(14),
        ):
            response = views.api_external_table_signup(request)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            ExternalTableRecord.objects.get(table=table).data["course"],
            "Computer Science",
        )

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

    def test_owner_routes_keep_reader_view_and_course_publication_workflow(self):
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/test.xlsx', 'original_filename': 'test.xlsx', 'version': 6},
            )
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.filter(pk=1).delete()

        prefix = f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
        dashboard = self.client.get(prefix + '/owner-dashboard/')
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, 'id="ownerCourseSearchPanel"')
        self.assertContains(dashboard, 'saveOwnerCourseConfiguration')

        timetable = self.client.get(prefix + '/timetable/?manage=1&setup=1&tenant_key=forged')
        self.assertEqual(timetable.status_code, 200)
        self.assertContains(timetable, 'class="timetable-component timetable-reader real-tenant"')
        self.assertContains(timetable, 'let CAN_MANAGE = false;')
        self.assertNotContains(timetable, 'id="publishTimetableBtn"')

        integrated = self.client.get(prefix + '/system/')
        self.assertEqual(integrated.status_code, 200)
        self.assertContains(integrated, 'let CAN_MANAGE = false;')

        owner_check = self.client.get(prefix + '/api/timetable/state/?owner_check=1')
        self.assertEqual(owner_check.status_code, 403)
        self.assertEqual(self.client.get(prefix + '/api/founder/timetable-source/').status_code, 403)
        self.assertEqual(self.client.get(prefix + '/api/founder/exam-timetable-source/test1/').status_code, 403)

        source, indexed = self._owner_course_catalogue_fixture()
        with patch.object(views, '_read_owner_course_catalogue', return_value=(source, indexed)):
            catalogue = self.client.get(prefix + '/api/timetable/catalogue/')
        self.assertEqual(catalogue.status_code, 200)
        self.assertGreater(json.loads(catalogue.content)['total_cohorts'], 0)

        with patch.object(views, '_read_owner_course_catalogue', return_value=(source, indexed)):
            publication = self.client.put(
                prefix + '/api/timetable/configuration/',
                data=json.dumps({'cohort': 'CICT (65)', 'source_version': 6, 'expected_revision': 1}),
                content_type='application/json',
            )
        self.assertEqual(publication.status_code, 200)
        self.assertEqual(json.loads(publication.content)['revision'], 2)
        with schema_context(self.tenant.schema_name):
            published = TenantTimetableState.objects.get(pk=1)
        self.assertTrue(published.state['published'])
        self.assertEqual(published.state['cohort'], 'CICT (65)')

        legacy_write = self.client.put(
            prefix + '/api/timetable/state/',
            data=json.dumps({'expected_revision': 2, 'source_version': 6, 'state': {'published': True, 'schedules': []}}),
            content_type='application/json',
        )
        self.assertEqual(legacy_write.status_code, 403)
        with schema_context(self.tenant.schema_name):
            published.refresh_from_db()
        self.assertEqual(published.revision, 2)

    def test_member_and_visitor_timetable_routes_remain_read_only(self):
        prefix = f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
        session = self.client.session
        session['service_user'] = {
            'user_type': 'member', 'member_id': 1, 'owner_id': self.owner.id,
        }
        session.save()

        member_response = self.client.get(prefix + '/timetable/?manage=1&setup=1')
        self.assertEqual(member_response.status_code, 200)
        self.assertContains(member_response, 'class="timetable-component timetable-reader real-tenant"')
        self.assertContains(member_response, 'let CAN_MANAGE = false;')
        self.assertNotContains(member_response, 'id="publishTimetableBtn"')

        self.client.logout()
        visitor_response = self.client.get(prefix + '/timetable/?manage=1&tenant_key=forged')
        self.assertEqual(visitor_response.status_code, 200)
        self.assertContains(visitor_response, 'class="timetable-component timetable-reader real-tenant"')
        self.assertContains(visitor_response, 'let CAN_MANAGE = false;')

    def test_owner_cannot_open_another_tenants_admin_timetable(self):
        from customers.models import TenantSubscription

        other_owner = OwnerUser.objects.create(
            email='other-tenant-owner@example.com',
            program_name='Other tenant',
            password=make_password('other-secret'),
            is_owner=True,
            is_active=True,
        )
        other_tenant = CRTenant.objects.create(
            name='Other tenant',
            schema_name='other_timetable_security',
            subdomain='other-timetable-security',
            tenant_key='otherkey012345678901',
            owner=other_owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_READY,
            is_trial=True,
        )
        TenantSubscription.objects.create(
            tenant=other_tenant,
            plan='trial',
            status=TenantSubscription.STATUS_TRIAL,
            start_date=other_tenant.created_on,
            end_date=other_tenant.created_on + timedelta(days=14),
            is_active=True,
        )

        other_path = f'/t/{other_tenant.subdomain}/{other_tenant.id}/{other_tenant.tenant_key}/timetable/?manage=1'
        response = self.client.get(other_path)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="timetable-component timetable-reader real-tenant"')
        self.assertContains(response, 'let CAN_MANAGE = false;')
        self.assertNotContains(response, 'id="publishTimetableBtn"')

    def test_platform_staff_authentication_still_opens_tenant_admin_timetable(self):
        with schema_context('public'):
            admin_user = get_user_model().objects.create_user(
                username='timetable-platform-admin',
                email='timetable-platform-admin@example.com',
                password='admin-secret',
                is_staff=True,
                is_active=True,
            )
        self.client.logout()
        self.client.force_login(admin_user)
        prefix = f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'

        timetable = self.client.get(prefix + '/timetable/?manage=1')
        self.assertEqual(timetable.status_code, 200)
        self.assertContains(timetable, 'class="timetable-component timetable-manager real-tenant"')
        self.assertContains(timetable, 'let CAN_MANAGE = true;')

        admin_check = self.client.get(prefix + '/api/timetable/state/?owner_check=1')
        self.assertEqual(admin_check.status_code, 200)
        self.assertTrue(json.loads(admin_check.content)['owner_access'])

    def test_timetable_setup_query_never_grants_owner_management(self):
        request = RequestFactory().get('/timetable/?manage=1&setup=1&demo=1&tenant_key=forged')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            response = views.timetable(request)
        self.assertContains(response, 'class="timetable-component timetable-reader real-tenant"')
        self.assertContains(response, 'let CAN_MANAGE = false;')
        self.assertContains(response, 'let OWNER_SETUP_MODE = false;')
        self.assertNotContains(response, 'id="publishTimetableBtn"')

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
                    'cohort': 'CICT (65)', 'code': 'ITT 05109', 'title': 'Fundamentals of Computer Networking',
                    'availability': [{'day': 'Tuesday', 'time': '09:00–11:00', 'venue': 'Room 3'}],
                    'schedules': [{
                        'id': 'imp-3', 'cohort': 'CICT (65)', 'code': 'ITT 05109',
                        'title': 'Fundamentals of Computer Networking', 'lecturer': 'Dr Example',
                        'day': 'Tuesday', 'startSlot': 2, 'duration': 2, 'venue': 'Room 3', 'status': None,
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
        for query, expected_cohorts, expected_matches in (
            (' BCIT   08101 ', {'CICT (65)', 'BCIT (54)'}, 2),
            ('INTRODUCTION   TO COMPUTING', {'CICT (65)', 'BCIT (54)'}, 2),
            ('cict', {'CICT (65)'}, 2),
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
            self.assertEqual(payload['total_matches'], expected_matches)
            self.assertEqual({course['cohort'] for course in payload['courses']}, expected_cohorts)
            self.assertTrue(payload['courses'][0]['availability'])

    def test_search_suggests_one_cohort_with_all_its_modules(self):
        source, indexed = self._owner_course_catalogue_fixture()
        request = RequestFactory().get('/api/timetable/catalogue/', {'q': 'ITT 05109'})
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            with self.assertNumQueries(0):
                response = views.api_owner_timetable_catalogue(request)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['total_cohorts'], 1)
        self.assertEqual(len(payload['cohort_suggestions']), 1)
        suggestion = payload['cohort_suggestions'][0]
        self.assertEqual(suggestion['cohort'], 'CICT (65)')
        self.assertEqual(
            {module['code'] for module in suggestion['modules']},
            {'BCIT 08101', 'ITT 05109'},
        )

    def test_owner_cohort_configuration_publishes_all_validated_modules(self):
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
        path = (
            f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
            '/api/timetable/configuration/'
        )
        request = RequestFactory().put(
            path,
            data=json.dumps({'cohort': 'CICT (65)', 'source_version': 6, 'expected_revision': 1}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        matched = resolve(path)
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=5, schema_switches=5):
                response = matched.func(request, **matched.kwargs)
            saved = TenantTimetableState.objects.get(pk=1)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['schedule_count'], 2)
        self.assertEqual(saved.state['configured_course']['cohort'], 'CICT (65)')
        self.assertEqual(len(saved.state['configured_course']['modules']), 2)
        self.assertEqual(
            {schedule['code'] for schedule in saved.state['schedules']},
            {'BCIT 08101', 'ITT 05109'},
        )

    def test_first_owner_course_publication_creates_revision_one_then_persists_revision_two(self):
        source, indexed = self._owner_course_catalogue_fixture()
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={'file': 'system/timetables/students.xlsx', 'original_filename': 'students.xlsx', 'version': 6},
            )
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.filter(pk=1).delete()
            self.assertFalse(TenantTimetableState.objects.filter(pk=1).exists())

        route_prefix = f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
        catalogue_path = route_prefix + '/api/timetable/catalogue/'
        catalogue_request = RequestFactory().get(catalogue_path, {'with_state': '1'})
        catalogue_request.tenant = self.tenant
        catalogue_request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        catalogue_route = resolve(catalogue_path)
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            initial_catalogue = catalogue_route.func(catalogue_request, **catalogue_route.kwargs)
        self.assertEqual(initial_catalogue.status_code, 200)
        self.assertEqual(json.loads(initial_catalogue.content)['revision'], 1)

        configuration_path = route_prefix + '/api/timetable/configuration/'
        request = RequestFactory().put(
            configuration_path,
            data=json.dumps({'cohort': 'CICT (65)', 'source_version': 6, 'expected_revision': 1}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        configuration_route = resolve(configuration_path)
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=8, schema_switches=8):
                response = configuration_route.func(request, **configuration_route.kwargs)
            saved = TenantTimetableState.objects.get(pk=1)

        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['revision'], 2)
        self.assertEqual(saved.revision, 2)
        self.assertTrue(saved.state['published'])
        self.assertEqual(saved.state['configured_course']['cohort'], 'CICT (65)')

        original_state = saved.state.copy()
        stale_revision_request = RequestFactory().put(
            configuration_path,
            data=json.dumps({'cohort': 'BCIT (65)', 'source_version': 6, 'expected_revision': 1}),
            content_type='application/json',
        )
        stale_revision_request.tenant = self.tenant
        stale_revision_request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            stale_revision = configuration_route.func(stale_revision_request, **configuration_route.kwargs)
            after_stale_revision = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(stale_revision.status_code, 409)
        self.assertEqual(after_stale_revision.revision, 2)
        self.assertEqual(after_stale_revision.state, original_state)

        stale_source_request = RequestFactory().put(
            configuration_path,
            data=json.dumps({'cohort': 'BCIT (65)', 'source_version': 5, 'expected_revision': 2}),
            content_type='application/json',
        )
        stale_source_request.tenant = self.tenant
        stale_source_request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            stale_source = configuration_route.func(stale_source_request, **configuration_route.kwargs)
            after_stale_source = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(stale_source.status_code, 409)
        self.assertEqual(after_stale_source.revision, 2)
        self.assertEqual(after_stale_source.state, original_state)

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
        path = (
            f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}'
            '/api/timetable/configuration/'
        )
        request = RequestFactory().put(
            path,
            data=json.dumps({
                'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
                'source_version': 6, 'expected_revision': 1,
            }),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        matched = resolve(path)
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=5, schema_switches=5):
                response = matched.func(request, **matched.kwargs)
            saved = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)['published'])
        self.assertEqual(saved.revision, 2)
        self.assertEqual(saved.state['configured_course'], {
            'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
        })
        self.assertEqual(saved.state['schedules'][0]['cohort'], 'CICT (65)')
        self.assertEqual(len(saved.state['schedules']), 1)

        repeat_request = RequestFactory().put(
            path,
            data=json.dumps({
                'cohort': 'CICT (65)', 'code': 'BCIT 08101', 'title': 'Introduction to Computing',
                'source_version': 6, 'expected_revision': 2,
            }),
            content_type='application/json',
        )
        repeat_request.tenant = self.tenant
        repeat_request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._has_owner_admin_access', return_value=True), patch.object(
            views, '_read_owner_course_catalogue', return_value=(source, indexed)
        ), schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=5, schema_switches=5):
                repeated = matched.func(repeat_request, **matched.kwargs)
            republished = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(json.loads(repeated.content)['revision'], 3)
        self.assertEqual(republished.revision, 3)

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

    def test_timetable_state_is_reader_only_for_owner_sessions_and_write_is_denied(self):
        with schema_context('public'):
            FounderTimetableSource.objects.update_or_create(
                pk=1,
                defaults={
                    'file': 'system/timetables/test.xlsx',
                    'original_filename': 'test.xlsx',
                    'version': 1,
                },
            )
        state_path = f'/t/{self.tenant.subdomain}/{self.tenant.id}/{self.tenant.tenant_key}/api/timetable/state/'
        state_route = resolve(state_path)
        with schema_context(self.tenant.schema_name):
            TenantTimetableState.objects.update_or_create(
                pk=1,
                defaults={
                    'revision': 2,
                    'source_version': 1,
                    'state': {
                        'cohort': 'BAE (54)', 'published': True,
                        'schedules': [
                            {'id': 'own-cohort', 'cohort': 'BAE (54)', 'day': 'Monday', 'startSlot': 0, 'duration': 1, 'venue': 'Room 1'},
                            {'id': 'other-cohort', 'cohort': 'BCIT (20)', 'day': 'Tuesday', 'startSlot': 2, 'duration': 1, 'venue': 'Room 2'},
                        ],
                    },
                },
            )

        request = RequestFactory().get(state_path)
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=4, schema_switches=4):
                response = state_route.func(request, **state_route.kwargs)
        payload = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(payload['owner_access'])
        self.assertEqual([item['id'] for item in payload['data']['schedules']], ['own-cohort'])
        self.assertTrue(payload['source']['url'].endswith('/api/timetable/source-file/'))

        owner_check = RequestFactory().get(state_path, {'owner_check': '1', 'manage': '1', 'tenant_key': self.tenant.tenant_key})
        owner_check.tenant = self.tenant
        owner_check.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=3, schema_switches=3):
                denied_check = state_route.func(owner_check, **state_route.kwargs)
        self.assertEqual(denied_check.status_code, 403)

        write = RequestFactory().put(
            state_path,
            data=json.dumps({'expected_revision': 2, 'source_version': 1, 'state': {'cohort': 'BCIT (20)', 'published': True, 'schedules': []}}),
            content_type='application/json',
        )
        write.tenant = self.tenant
        write.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            with assert_application_queries(self, application_queries=0, schema_switches=0):
                denied_write = state_route.func(write, **state_route.kwargs)
            saved = TenantTimetableState.objects.get(pk=1)
        self.assertEqual(denied_write.status_code, 403)
        self.assertEqual(saved.revision, 2)
        self.assertEqual(saved.state['cohort'], 'BAE (54)')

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
        self.assertIsNone(owner_data['data'])
        self.assertTrue(owner_data['source']['url'].endswith('/api/timetable/source-file/'))
        self.assertFalse(owner_data['owner_access'])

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
                    state={'cohort': 'BAE', 'published': True, 'schedules': [{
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
            data=json.dumps({'expected_revision': 1, 'state': {'schedules': [{'id': 'invalid-slot', 'day': 'Monday', 'startSlot': 13, 'duration': 2}]}}),
            content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with schema_context(self.tenant.schema_name):
            invalid = views.api_timetable_state(request)
        self.assertEqual(invalid.status_code, 403)

        request = RequestFactory().put('/api/timetable/state/', data=b'\xff', content_type='application/json')
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        malformed = views.api_timetable_state(request)
        self.assertEqual(malformed.status_code, 403)

        duplicate = {'expected_revision': 1, 'state': {'schedules': [
            {'id': 'same-id', 'day': 'Monday', 'startSlot': 0, 'duration': 1},
            {'id': 'same-id', 'day': 'Tuesday', 'startSlot': 0, 'duration': 1},
        ], 'venues': [], 'published': True}, 'source_version': 1}
        request = RequestFactory().put(
            '/api/timetable/state/', data=json.dumps(duplicate), content_type='application/json',
        )
        request.tenant = self.tenant
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        duplicate_response = views.api_timetable_state(request)
        self.assertEqual(duplicate_response.status_code, 403)

    def test_timetable_state_write_rejects_cross_tenant_and_inactive_owner(self):
        payload = json.dumps({'state': {'schedules': [], 'venues': [], 'published': False}, 'source_version': 1})
        path = '/t/other/999/key/api/timetable/state/'
        request = RequestFactory().put(path, data=payload, content_type='application/json')
        matched = resolve(path)
        request.tenant = SimpleNamespace(
            schema_name='other_tenant_schema', owner_id=self.owner.id + 1, is_active=True,
        )
        request.session = {'service_user': {'user_type': 'owner', 'owner_id': self.owner.id}}
        with patch('service.views._get_owner_by_id', return_value=self.owner), self.assertNumQueries(0):
            cross_tenant = matched.func(request, **matched.kwargs)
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
        self.assertEqual(response.status_code, 403)
        self.assertIn('Platform administrator authentication', json.loads(response.content)['error'])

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
