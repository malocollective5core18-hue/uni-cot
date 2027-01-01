import json
import logging
import re
import threading
import uuid
from collections import OrderedDict
from hashlib import sha256
from datetime import datetime
from pathlib import Path
from time import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login as auth_login, logout as auth_logout
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, OperationalError, ProgrammingError, connection, transaction
from django.db.models import Avg, Count, F, Prefetch, Q, Sum
from django.db.models.functions import Greatest
from django.http import FileResponse, HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_http_methods
from django_tenants.utils import schema_context
from mysite.mysite.rate_limit import is_rate_limited

from .models import (
    CountdownCard,
    ExternalTable,
    ExternalTableRecord,
    FounderTimetableSource,
    ImagePost,
    Property,
    RegistrationFormField,
    SystemSetting,
    TenantTimetableState,
    User,
    UserGroup,
    UserGroupMember,
)
from .permissions import is_public_founder_staff_request
from .student_workbooks import StudentWorkbookError, prepare_student_workbook
from customers.models import (
    CRTenant,
    Domain,
    TenantDashboardMetric,
    TenantSubscription,
    create_owner_tenant,
    create_tenant_subscription,
    resolve_subscription_status,
)
from service.models import Comment, Member, OwnerUser


logger = logging.getLogger(__name__)
_TIMETABLE_CATALOGUE_CLIENT_ID_RE = re.compile(r'^[A-Za-z0-9._:-]{8,80}$')
_TIMETABLE_CATALOGUE_LOCAL_CACHE = OrderedDict()
_TIMETABLE_CATALOGUE_LOCAL_CACHE_LOCK = threading.RLock()
_TIMETABLE_CATALOGUE_LOCAL_CACHE_LIMIT = 2

EXCEL_USER_HEADERS = ('Full Name', 'Registration Number', 'Phone Number', 'Groups')


def _user_excel_workbook(rows):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Users'
    sheet.append(EXCEL_USER_HEADERS)
    header_fill = PatternFill(fill_type='solid', fgColor='FFD1FAE5')
    header_font = Font(name='Calibri', size=12, bold=True, color='FF047857')
    header_border = Border(*(Side(style='thin', color='FF10B981') for _ in range(4)))
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = header_border
    sheet.row_dimensions[1].height = 24
    for row in rows:
        sheet.append([str(value or '') for value in row])
        for cell in sheet[sheet.max_row]:
            cell.font = Font(name='Calibri', size=11, color='FF000000')
            cell.alignment = Alignment(vertical='center', wrap_text=(cell.column == 4))
    for column, width in zip('ABCD', (40, 28, 22, 42)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    return workbook


def _user_excel_response(rows, filename):
    from io import BytesIO
    output = BytesIO()
    _user_excel_workbook(rows).save(output)
    response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    return response

# ---------------------------------------------------------------------------
# Constants  (defined at module level so all views can reference them)
# ---------------------------------------------------------------------------

PUBLIC_DEMO_COUNTDOWN_KEY = "public_demo"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _build_access_domain(domain):
    if not domain:
        return None
    if settings.DEBUG and domain.endswith('.localhost') and ':' not in domain:
        return f'{domain}:8000'
    return domain


def _rate_limit(request, key, limit=10, window_seconds=60, account=""):
    return is_rate_limited(
        request, key, limit=limit, window_seconds=window_seconds, account=account
    )


def _rate_limited_json_response(message, window_seconds):
    response = JsonResponse({'success': False, 'error': message}, status=429)
    response['Retry-After'] = str(window_seconds)
    return response


def _tenant_owner_session_error(request):
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/t/'):
        return JsonResponse({'success': False, 'error': 'Owner login required for this tenant system'}, status=403)
    messages.error(request, 'Please log in as the owner to access this system.')
    return redirect('service:welcome')


def _has_owner_system_access(request):
    tenant = getattr(request, 'tenant', None)
    if not tenant or getattr(tenant, 'schema_name', None) in (None, '', 'public'):
        return True

    user = request.session.get('service_user') or {}
    if user.get('user_type') != 'owner':
        return False

    owner_id = user.get('owner_id')
    tenant_owner_id = getattr(tenant, 'owner_id', None)
    if tenant_owner_id is None and getattr(tenant, 'owner', None) is not None:
        tenant_owner_id = getattr(tenant.owner, 'id', None)
    if not owner_id or not tenant_owner_id or owner_id != tenant_owner_id:
        return False

    return True


def _ensure_owner_system_access(request):
    if _has_owner_system_access(request):
        return None
    return _tenant_owner_session_error(request)


def _get_product_owner_id(request):
    tenant = getattr(request, 'tenant', None)
    if tenant and getattr(tenant, 'owner_id', None):
        return tenant.owner_id
    return None


def _cache_scope(request):
    tenant = getattr(request, 'tenant', None)
    schema = getattr(tenant, 'schema_name', 'public') or 'public'
    tenant_id = getattr(tenant, 'id', 'public') or 'public'
    owner_id = _get_product_owner_id(request) or 'public'
    return f'{schema}:{tenant_id}:{owner_id}'


def _cache_version_key(request, family):
    return f'ring0:v1:{_cache_scope(request)}:{family}:version'


def _cache_payload_key(request, family):
    version = cache.get(_cache_version_key(request, family), 1)
    query = request.GET.urlencode()
    raw = f'{_cache_scope(request)}:{family}:{version}:{request.path}:{query}'
    digest = sha256(raw.encode('utf-8')).hexdigest()
    return f'ring0:v1:payload:{digest}'


def _cached_json_response(request, family, payload_builder, ttl=None):
    if request.method != 'GET' or request.GET.get('cache') == 'refresh':
        return JsonResponse(payload_builder())

    version = str(cache.get(_cache_version_key(request, family), 1))
    etag = f'"{sha256(f"{_cache_scope(request)}:{family}:{version}:{request.GET.urlencode()}".encode()).hexdigest()}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
        response['ETag'] = etag
        return response

    cache_key = _cache_payload_key(request, family)
    payload = cache.get(cache_key)
    if payload is None:
        payload = payload_builder()
        cache.set(cache_key, payload, ttl or getattr(settings, 'RING0_API_CACHE_TTL', 20))
    response = JsonResponse(payload)
    response['ETag'] = etag
    return response


def _invalidate_api_cache(request, *families):
    for family in families:
        cache.set(_cache_version_key(request, family), time(), None)


def _publish_tenant_resource(request, resource):
    """Notify authorized realtime clients after a successful tenant write."""
    tenant_key = getattr(getattr(request, 'tenant', None), 'tenant_key', None)
    if not tenant_key:
        return
    try:
        from mysite.realtime import publish_changed
        publish_changed(tenant_key, resource)
    except Exception:
        # Realtime delivery is best-effort; the committed write must win.
        logger.exception('Could not schedule realtime resource notification.')


def _tenant_base_path(request):
    tenant = getattr(request, 'tenant', None)
    if (
        tenant
        and getattr(tenant, 'schema_name', None) != 'public'
        and getattr(tenant, 'subdomain', None)
        and getattr(tenant, 'id', None)
        and getattr(tenant, 'tenant_key', None)
    ):
        return f"/t/{tenant.subdomain}/{tenant.id}/{tenant.tenant_key}"
    return ''


def _drop_tenant_schema(schema_name):
    """Drop a tenant schema only after confirming it exists in the catalogue."""
    if not schema_name or schema_name == 'public':
        return

    with connection.cursor() as cursor:
        # Verify the schema actually exists before issuing destructive DDL.
        cursor.execute(
            "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s",
            [schema_name],
        )
        if not cursor.fetchone():
            logger.warning("_drop_tenant_schema: schema %r not found, skipping.", schema_name)
            return
        cursor.execute(
            f'DROP SCHEMA IF EXISTS {connection.ops.quote_name(schema_name)} CASCADE'
        )


def _get_tenant_owner(tenant):
    if not tenant:
        return None

    owner_id = getattr(tenant, 'owner_id', None)
    if not owner_id:
        return None

    with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
        return OwnerUser.objects.filter(id=owner_id, is_active=True).first()


def _get_tenant_data_summary(tenant):
    """
    Read tenant-local service records for founder visibility.
    Django admin/public schema only sees public rows, while signed-up members
    live in each tenant schema by design.
    """
    summary = {
        'member_count': 0,
        'review_count': 0,
        'pending_review_count': 0,
        'avg_rating': None,
        'schema_error': '',
    }

    schema_name = getattr(tenant, 'schema_name', None)
    if not schema_name or schema_name == 'public':
        return summary

    try:
        with schema_context(schema_name):
            tenant_owner = OwnerUser.objects.filter(id=getattr(tenant, 'owner_id', None)).first()
            if not tenant_owner:
                summary['schema_error'] = 'Tenant owner row missing'
                return summary

            comments = Comment.objects.filter(owner=tenant_owner)
            summary.update({
                'member_count': Member.objects.filter(owner=tenant_owner).count(),
                'review_count': comments.count(),
                'pending_review_count': comments.filter(status='pending').count(),
                'avg_rating': comments.aggregate(avg=Avg('rating'))['avg'],
            })
    except Exception as error:
        logger.warning(
            "Could not read tenant-local summary for schema %s: %s",
            schema_name,
            error,
        )
        summary['schema_error'] = str(error)

    return summary


def _founder_tenant_page(page_number):
    """Return one bounded founder dashboard page without schema fan-out."""
    tenant_qs = (
        CRTenant.objects
        .select_related('owner')
        .prefetch_related(
            Prefetch('domains', queryset=Domain.objects.order_by('-is_primary', 'domain'), to_attr='ordered_domains'),
            Prefetch(
                'subscriptions',
                queryset=TenantSubscription.objects.filter(is_active=True).order_by('-created_at'),
                to_attr='active_subscriptions',
            ),
        )
        .order_by('-created_on', '-id')
    )
    page = Paginator(tenant_qs, 25).get_page(page_number)
    metric_by_tenant_id = {
        metric.tenant_id: metric
        for metric in TenantDashboardMetric.objects.filter(tenant_id__in=[tenant.id for tenant in page])
    }
    return page, metric_by_tenant_id


def _scope_users_queryset(request):
    owner_id = _get_product_owner_id(request)
    queryset = User.objects.all()
    if owner_id is not None:
        queryset = queryset.filter(created_by=owner_id)
    return queryset


def _scope_groups_queryset(request):
    owner_id = _get_product_owner_id(request)
    queryset = UserGroup.objects.all()
    if owner_id is not None:
        queryset = queryset.filter(created_by=owner_id)
    return queryset


def _scope_group_members_queryset(request):
    owner_id = _get_product_owner_id(request)
    queryset = UserGroupMember.objects.all()
    if owner_id is not None:
        scoped_user_ids = _scope_users_queryset(request).values_list('id', flat=True)
        scoped_group_ids = _scope_groups_queryset(request).values_list('id', flat=True)
        queryset = queryset.filter(user_id__in=scoped_user_ids, group_id__in=scoped_group_ids)
    return queryset


def _scope_properties_queryset(request):
    owner_id = _get_product_owner_id(request)
    queryset = Property.objects.all()
    if owner_id is not None:
        queryset = queryset.filter(created_by=owner_id)
    return queryset


def _scope_system_settings_queryset(request):
    owner_id = _get_product_owner_id(request)
    queryset = SystemSetting.objects.all()
    if owner_id is not None:
        queryset = queryset.filter(created_by=owner_id)
    else:
        queryset = queryset.filter(created_by__isnull=True)
    return queryset


def _scope_external_tables_queryset(request):
    if getattr(settings, 'USE_TENANT_INFRA', False) and not getattr(request, 'tenant', None):
        return ExternalTable.objects.none()

    owner_id = _get_product_owner_id(request)
    queryset = ExternalTable.objects.all()
    if owner_id is not None:
        queryset = queryset.filter(created_by=owner_id)
    return queryset


def normalize_record(schema, data):
    """
    Normalize record data against current schema.
    Adds missing fields with None if schema defines them.
    Preserves extra fields not in schema (forward compatibility).
    """
    if not isinstance(data, dict):
        data = {}
    if not isinstance(schema, list):
        schema = []

    normalized = data.copy()
    for field in schema:
        field_key = field.get('key', field.get('name', ''))
        if field_key and field_key not in normalized:
            normalized[field_key] = None

    return normalized


def _parse_json_field(value, default):
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, (list, dict)) else default
        except json.JSONDecodeError:
            return default
    return default


def _parse_datetime_input(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except Exception:
            parsed_date = parse_date(raw)
            if parsed_date:
                return datetime.combine(parsed_date, datetime.min.time())
    return None


def _serialize_property(prop):
    return {
        'id': prop.id,
        'item_name': prop.item_name,
        'description': prop.description,
        'category': prop.category,
        'location': prop.location or '',
        'date_found': prop.date_found.isoformat() if prop.date_found else None,
        'image_url': prop.image_url or '',
        'property_type': prop.property_type or '',
        'registration_number': prop.registration_number or '',
        'contact_info': prop.contact_info or '',
        'status': prop.status,
        'claimed_by': prop.claimed_by,
        'claimant_name': prop.claimant_name or '',
        'claimant_contact': prop.claimant_contact or '',
        'claim_proof': prop.claim_proof or '',
        'claimed_at': prop.claimed_at.isoformat() if prop.claimed_at else None,
        'created_at': prop.created_at.isoformat() if prop.created_at else None,
    }


USER_RESERVED_FIELDS = {
    'id', 'uuid', 'full_name', 'name', 'fullName', 'display_name',
    'registration_number', 'registration number', 'reg_no', 'regNo', 'regNumber',
    'email', 'email_address', 'phone', 'phone_number', 'contact_phone',
    'group_name', 'group', 'role', 'status', 'case_info', 'caseInfo',
    'is_verified', 'is_active', 'is_admin', 'created_at', 'updated_at',
    'created_by', 'last_login', 'login_count', 'password_hash',
}


def _extract_user_custom_fields(payload):
    custom_fields = {}
    if not isinstance(payload, dict):
        return custom_fields
    for key, value in payload.items():
        if key in USER_RESERVED_FIELDS or key.startswith('_'):
            continue
        custom_fields[key] = value
    return custom_fields


def _serialize_user(user):
    custom_fields = _parse_json_field(getattr(user, 'custom_fields', {}), {})
    base = {
        'id': user.id,
        'full_name': user.full_name,
        'registration_number': user.registration_number,
        'email': user.email or '',
        'phone': user.phone or '',
        'status': user.status,
        'role': user.role,
        'group_name': user.group_name or '',
        'case_info': getattr(user, 'case_info', '') or '',
        'is_verified': user.is_verified,
        'created_at': user.created_at.isoformat() if user.created_at else None,
        'custom_fields': custom_fields,
    }
    base.update(custom_fields)
    return base


def _serialize_external_table(table):
    return {
        'id': table.id,
        'table_name': table.table_name,
        'fields_schema': table.fields_schema,
        'hidden_columns': table.hidden_columns or [],
        'created_at': table.created_at.isoformat() if table.created_at else None,
        'updated_at': table.updated_at.isoformat() if table.updated_at else None,
        'record_count': table.record_count,
        'is_visible': table.is_visible,
        'is_active': table.is_active,
    }


def _serialize_external_record(record):
    data = record.data
    # JSONField should already return a dict; guard against legacy string storage.
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            data = {}
    return {
        'id': record.id,
        'data': data if isinstance(data, dict) else {},
        'record_data': data if isinstance(data, dict) else {},
        'created_at': record.created_at.isoformat() if record.created_at else None,
        'table_id': record.table_id,
    }


def _serialize_group(group, members=None):
    data = {
        'id': group.id,
        'group_name': group.group_name,
        'group_code': group.group_code or '',
        'description': group.description or '',
        'max_members': group.max_members,
        'assignment_mode': group.assignment_mode,
        'current_members': group.current_members,
        'is_flagged': group.is_flagged,
        'leader_id': group.leader_id,
        'created_at': group.created_at.isoformat() if group.created_at else None,
    }
    if members is not None:
        data['members'] = members
    return data


def _increment_external_table_record_count(table):
    ExternalTable.objects.filter(pk=table.pk).update(record_count=F('record_count') + 1)


def _decrement_external_table_record_count(table):
    ExternalTable.objects.filter(pk=table.pk).update(
        record_count=Greatest(F('record_count') - 1, 0)
    )


def _user_schema_error_response(error):
    error_text = str(error)
    logger.exception("User schema/database error: %s", error_text)
    message = 'User data schema is not up to date on this server.'
    if 'custom_fields' in error_text:
        message = (
            'User data schema is missing the custom_fields column. '
            'Run the latest core migrations on the server.'
        )
    return JsonResponse({'success': False, 'error': message}, status=500)


def _unexpected_api_error():
    """Do not expose exception text; callers already logged the traceback."""
    return JsonResponse(
        {'success': False, 'error': 'Unable to complete this request. Please try again later.'},
        status=500,
    )


def _paginate_queryset(request, queryset, default_page_size=100):
    """Return a page of results based on ?page= and ?page_size= query params."""
    try:
        page_size = max(1, min(int(request.GET.get('page_size', default_page_size)), 100))
    except (ValueError, TypeError):
        page_size = default_page_size
    paginator = Paginator(queryset, page_size)
    try:
        page_number = int(request.GET.get('page', 1))
    except (ValueError, TypeError):
        page_number = 1
    page = paginator.get_page(page_number)
    return page, {
        'page': page.number,
        'page_size': page_size,
        'total_pages': paginator.num_pages,
        'total_count': paginator.count,
    }


# ---------------------------------------------------------------------------
# Page views
# ---------------------------------------------------------------------------

@ensure_csrf_cookie
def index(request, *args, **kwargs):
    tenant = getattr(request, 'tenant', None)
    if tenant and getattr(tenant, 'schema_name', None) != 'public':
        tenant_base_path = _tenant_base_path(request)
        if tenant_base_path:
            return redirect(f'{tenant_base_path}/system/')
        return redirect('/system/')
    from service.views import welcome as service_welcome
    return service_welcome(request, *args, **kwargs)


@ensure_csrf_cookie
def groups(request, *args, **kwargs):
    tenant = getattr(request, 'tenant', None)
    owner_directory_access = bool(
        tenant
        and getattr(tenant, 'schema_name', None) not in (None, '', 'public')
        and _has_owner_system_access(request)
    )
    return render(request, 'groups.html', {
        'tenant_base_path': _tenant_base_path(request),
        'owner_directory_access': owner_directory_access,
    })


@ensure_csrf_cookie
def properties(request, *args, **kwargs):
    tenant = getattr(request, 'tenant', None)
    owner_admin_authenticated = False
    if tenant and getattr(tenant, 'schema_name', None) not in (None, '', 'public'):
        from service.views import _has_owner_admin_access
        owner_admin_authenticated = _has_owner_admin_access(request, tenant)
    return render(request, 'properties.html', {
        'tenant_base_path': _tenant_base_path(request),
        'owner_admin_authenticated': owner_admin_authenticated,
    })


@ensure_csrf_cookie
def external_tables(request, *args, **kwargs):
    framework_fields = []
    if not getattr(settings, 'USE_TENANT_INFRA', False) or getattr(request, 'tenant', None):
        try:
            framework_fields = [{
                'id': field.id,
                'name': field.field_label,
                'key': field.field_key,
                'type': field.field_type,
                'required': 'yes' if field.is_required else 'no',
                'placeholder': field.placeholder or '',
                'options': field.options or '',
                'order': field.display_order,
            } for field in RegistrationFormField.objects.filter(is_active=True).order_by('display_order', 'id')]
        except (DatabaseError, OperationalError, ProgrammingError):
            framework_fields = []

    return render(request, 'external_tables.html', {
        'framework_fields': framework_fields,
        'tenant_base_path': _tenant_base_path(request),
    })


@ensure_csrf_cookie
@xframe_options_sameorigin
def timetable(request, *args, **kwargs):
    tenant = getattr(request, 'tenant', None)
    is_public_system = not tenant or getattr(tenant, 'schema_name', None) in {None, '', 'public'}
    is_real_tenant = bool(tenant and getattr(tenant, 'schema_name', None) not in {None, '', 'public'})
    demo_mode = is_public_system and request.GET.get('demo') == '1'
    can_manage = False
    if is_real_tenant:
        from service.views import _has_owner_admin_access
        can_manage = _has_owner_admin_access(request, tenant)
    elif demo_mode:
        can_manage = is_public_founder_staff_request(request)
    owner_setup_mode = bool(can_manage and is_real_tenant and _tenant_timetable_requires_setup(tenant))
    return render(request, 'timetable.html', {
        'tenant': tenant,
        'tenant_base_path': _tenant_base_path(request),
        'is_real_timetable_tenant': is_real_tenant,
        'owner_timetable_setup_mode': owner_setup_mode,
        'can_manage_timetable': can_manage,
        'demo_timetable': demo_mode,
    })


def _tenant_timetable_requires_setup(tenant):
    """Show first-time/reconciliation controls only when persisted state is not current."""
    schema_name = getattr(tenant, 'schema_name', None)
    if not schema_name or schema_name == 'public':
        return False

    try:
        with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
            source = FounderTimetableSource.objects.filter(pk=1).values('file', 'version').first()
            if not source or not source['file']:
                return False
            source_version = source['version']

        with schema_context(schema_name):
            tenant_state = TenantTimetableState.objects.filter(pk=1).values('state', 'source_version').first()
    except (DatabaseError, OperationalError, ProgrammingError):
        logger.exception('Could not determine whether owner timetable setup is required for schema=%s', schema_name)
        return False

    if not tenant_state:
        return True
    state = tenant_state['state']
    return not bool(
        tenant_state['source_version'] == source_version
        and isinstance(state, dict)
        and state.get('published', True)
        and isinstance(state.get('schedules'), list)
        and state['schedules']
    )


def _founder_timetable_source_payload():
    source = FounderTimetableSource.objects.filter(pk=1).first()
    if not source or not source.file:
        return None
    return {
        'filename': source.original_filename,
        'student_sheet_name': source.student_sheet_name,
        'version': source.version,
        'uploaded_at': source.uploaded_at.isoformat() if source.uploaded_at else None,
    }


def _timetable_client_request_id(request):
    supplied = str(request.headers.get('X-Client-Request-ID', '') or '').strip()
    if _TIMETABLE_CATALOGUE_CLIENT_ID_RE.fullmatch(supplied):
        return supplied
    return f"UNI-TT-CLIENT-{uuid.uuid4().hex[:20].upper()}"


def _timetable_diagnostic_response(request, operation, error_code, message, status, exception=None, source_version=None):
    created = timezone.now()
    diagnostic_context = getattr(request, '_catalogue_diagnostic_context', None)
    error_id = (
        diagnostic_context.get('error_id') if diagnostic_context
        else f"UNI-TT-{created:%Y%m%d}-{uuid.uuid4().hex.upper()}"
    )
    client_request_id = (
        diagnostic_context.get('client_request_id') if diagnostic_context
        else _timetable_client_request_id(request)
    ) or _timetable_client_request_id(request)
    if source_version is None and exception is not None:
        source_version = getattr(exception, 'source_version', None)
    tenant = getattr(request, 'tenant', None)
    try:
        user = getattr(request, 'session', {}).get('service_user') or {}
    except Exception:
        # Session storage (Redis in production) can be the failing dependency;
        # diagnostics must still return JSON without retrying a failed session read.
        user = {}
    context = {
        'error_id': error_id,
        'error_code': error_code,
        'operation': operation,
        'path': request.path,
        'tenant_id': getattr(tenant, 'id', None),
        'tenant_schema': getattr(tenant, 'schema_name', None),
        'user_id': user.get('owner_id'),
        'source_version': source_version,
        'client_request_id': client_request_id,
        'timestamp': created.isoformat(),
        'exception_type': type(exception).__name__ if exception else None,
    }
    logger_method = logger.error if exception else logger.warning
    logger_method(
        'Timetable operation failed: %s', context,
        exc_info=(type(exception), exception, exception.__traceback__) if exception else None,
    )
    response = JsonResponse({
        'success': False,
        'error': message,
        'error_id': error_id,
        'error_code': error_code,
        'operation': operation,
        'timestamp': created.isoformat(),
        'client_request_id': client_request_id,
    }, status=status)
    response['X-Error-ID'] = error_id
    response['X-Client-Request-ID'] = client_request_id
    response['Cache-Control'] = 'private, no-store'
    return response


def timetable_catalogue_server_error(request):
    """Keep timetable API failures JSON and preserve Django's HTML fallback for pages."""
    if '/api/timetable/exam-pdf/' in (request.path or ''):
        from exams.views import exam_pdf_unhandled_server_error
        return exam_pdf_unhandled_server_error(request)
    if '/api/timetable/catalogue/' in (request.path or ''):
        diagnostic_context = getattr(request, '_catalogue_diagnostic_context', None) or {}
        return _timetable_diagnostic_response(
            request, diagnostic_context.get('stage', 'course_catalogue_pipeline'),
            'UNHANDLED_CATALOGUE_SERVER_ERROR',
            'The course catalogue request failed before it could be completed. Share this error ID with support.',
            500,
        )
    from django.views.defaults import server_error
    return server_error(request)


def _log_timetable_cache_fallback(request, source_version, operation, exception=None):
    created = timezone.now()
    context = {
        'error_id': f"UNI-TT-{created:%Y%m%d}-{uuid.uuid4().hex.upper()}",
        'client_request_id': _timetable_client_request_id(request) if request else None,
        'operation': operation,
        'path': request.path if request else None,
        'tenant_id': getattr(getattr(request, 'tenant', None), 'id', None) if request else None,
        'tenant_schema': getattr(getattr(request, 'tenant', None), 'schema_name', None) if request else None,
        'source_version': source_version,
        'timestamp': created.isoformat(),
        'exception_type': type(exception).__name__ if exception else None,
    }
    logger.warning(
        'Timetable catalogue cache fallback: %s', context,
        exc_info=(type(exception), exception, exception.__traceback__) if exception else None,
    )


def _valid_owner_course_index(indexed):
    if not isinstance(indexed, dict) or not isinstance(indexed.get('courses'), list):
        return False
    return all(
        isinstance(item, dict)
        and all(isinstance(item.get(key), str) for key in ('cohort', 'code', 'title'))
        and isinstance(item.get('availability'), list)
        and isinstance(item.get('schedules'), list)
        for item in indexed['courses']
    )


def _remember_local_timetable_catalogue(cache_key, indexed):
    with _TIMETABLE_CATALOGUE_LOCAL_CACHE_LOCK:
        _TIMETABLE_CATALOGUE_LOCAL_CACHE[cache_key] = indexed
        _TIMETABLE_CATALOGUE_LOCAL_CACHE.move_to_end(cache_key)
        while len(_TIMETABLE_CATALOGUE_LOCAL_CACHE) > _TIMETABLE_CATALOGUE_LOCAL_CACHE_LIMIT:
            _TIMETABLE_CATALOGUE_LOCAL_CACHE.popitem(last=False)


def _get_local_timetable_catalogue(cache_key):
    with _TIMETABLE_CATALOGUE_LOCAL_CACHE_LOCK:
        indexed = _TIMETABLE_CATALOGUE_LOCAL_CACHE.get(cache_key)
        if indexed is not None:
            _TIMETABLE_CATALOGUE_LOCAL_CACHE.move_to_end(cache_key)
        return indexed


def _read_owner_course_catalogue(request=None):
    """Use the processed students-only source and cache parsing by source version."""
    from .timetable_catalogue import (
        TimetableCatalogueError,
        TimetableCatalogueStorageError,
        parse_student_timetable,
    )

    _set_catalogue_diagnostic_stage(request, 'public_source_lookup')
    with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
        source = FounderTimetableSource.objects.filter(pk=1).first()
        if not source or not source.file:
            return None, None
        source_version = source.version
        source_name = source.file.name
        cache_key = f"owner_timetable_catalogue:v2:{source_version}:{sha256(source_name.encode()).hexdigest()[:16]}"
        cache_available = True
        try:
            _set_catalogue_diagnostic_stage(request, 'catalogue_cache_lookup')
            indexed = cache.get(cache_key)
        except Exception as error:
            cache_available = False
            _log_timetable_cache_fallback(request, source_version, 'cache_read', error)
            indexed = None
        if indexed is not None and not _valid_owner_course_index(indexed):
            _log_timetable_cache_fallback(request, source_version, 'cache_invalid_payload')
            indexed = None
        if indexed is None:
            indexed = _get_local_timetable_catalogue(cache_key)
        if indexed is None:
            try:
                _set_catalogue_diagnostic_stage(request, 'workbook_storage_open')
                file_handle = source.file.open('rb')
            except Exception as error:
                raise TimetableCatalogueStorageError('The timetable source file could not be opened.') from error
            try:
                try:
                    _set_catalogue_diagnostic_stage(request, 'workbook_parse')
                    indexed = parse_student_timetable(file_handle, source.student_sheet_name)
                except TimetableCatalogueError:
                    raise
                except Exception as error:
                    raise TimetableCatalogueError(
                        'The timetable workbook could not be processed.',
                        category='STUDENT_WORKBOOK_PARSE_FAILED',
                    ) from error
            finally:
                try:
                    file_handle.close()
                except Exception as error:
                    raise TimetableCatalogueStorageError('The timetable source file could not be closed.') from error
            if not _valid_owner_course_index(indexed):
                raise TimetableCatalogueError(
                    'The timetable parser returned an invalid course index.',
                    category='STUDENT_WORKBOOK_PARSE_FAILED',
                )
            _remember_local_timetable_catalogue(cache_key, indexed)
            if cache_available:
                try:
                    _set_catalogue_diagnostic_stage(request, 'catalogue_cache_store')
                    cache.set(cache_key, indexed, 60 * 60)
                except Exception as error:
                    _log_timetable_cache_fallback(request, source_version, 'cache_write', error)
        else:
            _remember_local_timetable_catalogue(cache_key, indexed)
        return {
            'filename': source.original_filename,
            'student_sheet_name': source.student_sheet_name,
            'version': source_version,
        }, indexed


def _set_catalogue_diagnostic_stage(request, stage):
    context = getattr(request, '_catalogue_diagnostic_context', None) if request else None
    if context is not None:
        context['stage'] = stage


def _normalized_timetable_identity(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip().casefold()


@require_http_methods(['GET'])
def api_owner_timetable_catalogue(request, *args, **kwargs):
    try:
        return _api_owner_timetable_catalogue(request)
    except ProgrammingError as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue', 'CATALOGUE_DATABASE_SCHEMA_UNAVAILABLE',
            'A database schema required by the course catalogue is unavailable. Retry shortly or share this error ID with support.',
            503, exception=error,
        )
    except DatabaseError as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue', 'CATALOGUE_DATABASE_QUERY_FAILED',
            'The course catalogue could not be loaded because a database query failed. Retry shortly or share this error ID with support.',
            503, exception=error,
        )
    except Exception as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue', 'CATALOGUE_UNEXPECTED_FAILURE',
            'The course catalogue could not be loaded because an unexpected server error occurred. Share this error ID with support.',
            500, exception=error,
        )


def _api_owner_timetable_catalogue(request):
    """Search actual student courses; workbook processing is cached per source version."""
    diagnostic_context = getattr(request, '_catalogue_diagnostic_context', None)
    if diagnostic_context is not None:
        diagnostic_context['stage'] = 'owner_authorization'
    tenant = getattr(request, 'tenant', None)
    from service.views import _has_owner_admin_access
    try:
        owner_access = bool(
            tenant
            and getattr(tenant, 'schema_name', None) not in {None, '', 'public'}
            and _has_owner_admin_access(request, tenant)
        )
    except ProgrammingError as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue_authorization', 'OWNER_ACCESS_SCHEMA_UNAVAILABLE',
            'Your owner access could not be checked because tenant registry tables are unavailable. Retry shortly or share this error ID with support.',
            503, exception=error,
        )
    except DatabaseError as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue_authorization', 'OWNER_ACCESS_DATABASE_FAILED',
            'Your owner access could not be checked because a database query failed. Retry shortly or share this error ID with support.',
            503, exception=error,
        )
    if not owner_access:
        return _timetable_diagnostic_response(
            request, 'course_catalogue', 'OWNER_PERMISSION_DENIED',
            'Your owner session could not access this tenant course catalogue.', 403,
        )
    if diagnostic_context is not None:
        diagnostic_context['stage'] = 'public_source_lookup'
    try:
        source, indexed = _read_owner_course_catalogue(request)
    except ProgrammingError as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue_source', 'STUDENT_SOURCE_SCHEMA_UNAVAILABLE',
            'The uploaded student timetable source table is unavailable. Retry shortly or share this error ID with support.',
            503, exception=error,
        )
    except DatabaseError as error:
        return _timetable_diagnostic_response(
            request, 'course_catalogue_source', 'STUDENT_SOURCE_DATABASE_FAILED',
            'The student timetable source could not be checked because a database query failed. Retry shortly or share this error ID with support.',
            503, exception=error,
        )
    except Exception as error:
        from .timetable_catalogue import TimetableCatalogueError, TimetableCatalogueStorageError
        if isinstance(error, TimetableCatalogueStorageError):
            error_code = 'STUDENT_WORKBOOK_STORAGE_FAILED'
            message = 'The uploaded student timetable exists but its file storage could not open it. Retry shortly or share this error ID with support.'
        elif isinstance(error, TimetableCatalogueError):
            error_code = error.category
            message = 'The uploaded student timetable could not be processed. Check the selected Students worksheet or share this error ID with support.'
        else:
            error_code = 'STUDENT_WORKBOOK_READ_FAILED'
            message = 'Unable to read the processed student timetable. Retry or share this error ID with support.'
        return _timetable_diagnostic_response(
            request, 'course_catalogue_source', error_code, message,
            503, exception=error,
        )
    if not source:
        return _timetable_diagnostic_response(
            request, 'course_catalogue', 'STUDENT_WORKBOOK_MISSING',
            'The student timetable has not been uploaded yet.', 404,
        )

    query = re.sub(r'\s+', ' ', request.GET.get('q', '')).strip().casefold()
    if len(query) > 200:
        return _timetable_diagnostic_response(
            request, 'course_search', 'SEARCH_QUERY_TOO_LONG',
            'Keep the course search under 200 characters and retry.', 400,
            source_version=source['version'],
        )
    matching = []
    for item in indexed.get('courses', []):
        searchable = re.sub(
            r'\s+', ' ', f"{item['code']} {item['title']} {item['cohort']}"
        ).strip().casefold()
        if not query or query in searchable:
            matching.append(item)
    matching.sort(key=lambda item: (item['cohort'].casefold(), item['code'].casefold(), item['title'].casefold()))

    matching_cohorts = {_normalized_timetable_identity(item['cohort']) for item in matching}
    cohort_suggestions = []
    all_courses = indexed.get('courses', [])
    for cohort_key in sorted(matching_cohorts):
        cohort_courses = [
            item for item in all_courses
            if _normalized_timetable_identity(item.get('cohort')) == cohort_key
        ]
        cohort_courses.sort(key=lambda item: (item['code'].casefold(), item['title'].casefold()))
        if not cohort_courses:
            continue
        modules = []
        schedule_count = 0
        for item in cohort_courses:
            availability = item.get('availability', [])
            item_schedules = item.get('schedules', [])
            schedule_count += len(item_schedules)
            modules.append({
                'code': item['code'],
                'title': item['title'],
                'availability': availability[:4],
                'availability_count': len(availability),
            })
        cohort_suggestions.append({
            'cohort': cohort_courses[0]['cohort'],
            'modules': modules,
            'module_count': len(modules),
            'availability_count': schedule_count,
        })

    include_state = not query or request.GET.get('with_state') == '1'
    configuration_available = True if include_state else None
    configuration_error = None
    try:
        if diagnostic_context is not None:
            diagnostic_context['stage'] = 'tenant_state_lookup'
        state_row = TenantTimetableState.objects.filter(pk=1).first() if include_state else None
    except ProgrammingError as error:
        diagnostic = _timetable_diagnostic_response(
            request, 'course_catalogue_tenant_state', 'TENANT_TIMETABLE_STATE_SCHEMA_UNAVAILABLE',
            'The course list is available, but this tenant timetable state table is unavailable. Course publishing is paused until the tenant schema is repaired.',
            503, exception=error, source_version=source['version'],
        )
        diagnostic_payload = json.loads(diagnostic.content)
        configuration_available = False
        configuration_error = {
            'error_id': diagnostic_payload['error_id'],
            'error_code': diagnostic_payload['error_code'],
            'message': diagnostic_payload['error'],
            'client_request_id': diagnostic_payload['client_request_id'],
        }
        state_row = None
    except DatabaseError as error:
        diagnostic = _timetable_diagnostic_response(
            request, 'course_catalogue_tenant_state', 'TENANT_TIMETABLE_STATE_DATABASE_FAILED',
            'The course catalogue is available, but this tenant timetable state could not be checked. Retry shortly or share this error ID with support.',
            503, exception=error, source_version=source['version'],
        )
        diagnostic_payload = json.loads(diagnostic.content)
        configuration_available = False
        configuration_error = {
            'error_id': diagnostic_payload['error_id'],
            'error_code': diagnostic_payload['error_code'],
            'message': diagnostic_payload['error'],
            'client_request_id': diagnostic_payload['client_request_id'],
        }
        state_row = None
    state_data = state_row.state if state_row and isinstance(state_row.state, dict) else {}
    schedules = state_data.get('schedules', []) if isinstance(state_data.get('schedules'), list) else []
    selected = state_data.get('configured_course')
    first_schedule = next((item for item in schedules if isinstance(item, dict)), None)
    if not isinstance(selected, dict) and first_schedule:
        selected = {
            'cohort': first_schedule.get('cohort', ''),
            'code': first_schedule.get('code', ''),
            'title': first_schedule.get('title', ''),
        }
    if isinstance(selected, dict):
        selected = {
            key: value for key, value in selected.items()
            if key not in {'default_schedules', 'source_version', 'institution_title', 'source_label'}
        }
    if diagnostic_context is not None:
        diagnostic_context['stage'] = 'response_serialization'
    response = JsonResponse({
        'success': True,
        'source_version': source['version'],
        'source_filename': source['filename'],
        'student_sheet_name': source['student_sheet_name'],
        'revision': None if not include_state or not configuration_available else (state_row.revision if state_row else 0),
        'configured_course': selected,
        'configuration_available': configuration_available,
        'configuration_error': configuration_error,
        'total_matches': len(matching),
        'total_cohorts': len(cohort_suggestions),
        'cohort_suggestions': cohort_suggestions,
        'courses': [{
            'cohort': item['cohort'],
            'code': item['code'],
            'title': item['title'],
            'availability': item['availability'][:4],
            'availability_count': len(item['availability']),
        } for item in matching[:50]],
        'truncated': len(matching) > 50,
    })
    response['Cache-Control'] = 'private, no-store'
    response['X-Client-Request-ID'] = _timetable_client_request_id(request)
    if configuration_error:
        response['X-State-Error-ID'] = configuration_error['error_id']
    return response


@require_http_methods(['PUT'])
def api_owner_timetable_configuration(request, *args, **kwargs):
    """Save and publish one validated cohort timetable to this tenant."""
    tenant = getattr(request, 'tenant', None)
    from service.views import _has_owner_admin_access
    if not tenant or getattr(tenant, 'schema_name', None) in {None, '', 'public'} or not _has_owner_admin_access(request, tenant):
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'OWNER_PERMISSION_DENIED',
            'Your owner session could not save this tenant timetable.', 403,
        )
    try:
        if len(request.body) > 65536:
            return _timetable_diagnostic_response(
                request, 'save_and_publish', 'REQUEST_TOO_LARGE',
                'The course configuration request was too large.', 413,
            )
        body = json.loads(request.body or b'{}')
        if not isinstance(body, dict):
            raise ValueError('Expected a JSON object.')
        cohort = str(body.get('cohort') or '').strip()
        code = str(body.get('code') or '').strip()
        title = str(body.get('title') or '').strip()
        cohort_only_selection = not code and not title
        if isinstance(body.get('source_version'), bool) or isinstance(body.get('expected_revision'), bool):
            raise ValueError('Boolean values are not valid revisions.')
        source_version = int(body.get('source_version'))
        expected_revision = int(body.get('expected_revision'))
        if not cohort or bool(code) != bool(title) or source_version < 1 or expected_revision < 0:
            raise ValueError('Required course identity or revision is invalid.')
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as error:
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'INVALID_CONFIGURATION',
            'Choose a course and retry saving its timetable.', 400, exception=error,
        )

    try:
        source, indexed = _read_owner_course_catalogue()
    except Exception as error:
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'STUDENT_WORKBOOK_READ_FAILED',
            'The selected timetable could not be published because the source could not be read. Your previous configuration is unchanged.',
            503, exception=error,
        )
    if not source:
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'STUDENT_WORKBOOK_MISSING',
            'The timetable could not be published because the student source is missing. Your previous configuration is unchanged.',
            409,
        )
    if source['version'] != source_version:
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'STALE_STUDENT_SOURCE',
            'The timetable source changed. Refresh the course list before saving. Your previous configuration is unchanged.',
            409, source_version=source['version'],
        )

    if cohort_only_selection:
        selected_courses = [
            item for item in indexed.get('courses', [])
            if _normalized_timetable_identity(item.get('cohort')) == _normalized_timetable_identity(cohort)
            and item.get('schedules')
        ]
        wanted = (_normalized_timetable_identity(cohort),)
    else:
        wanted = tuple(_normalized_timetable_identity(value) for value in (cohort, code, title))
        selected = next((item for item in indexed.get('courses', []) if tuple(
            _normalized_timetable_identity(item.get(key)) for key in ('cohort', 'code', 'title')
        ) == wanted), None)
        selected_courses = [selected] if selected and selected.get('schedules') else []
    if not selected_courses:
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'COURSE_NOT_IN_SOURCE',
            'That course is no longer present in the student timetable. Refresh the catalogue. Your previous configuration is unchanged.',
            409, source_version=source_version,
        )

    try:
        with transaction.atomic():
            with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
                locked_source = FounderTimetableSource.objects.select_for_update().filter(pk=1).values_list('version', flat=True).first()
            if locked_source != source_version:
                return _timetable_diagnostic_response(
                    request, 'save_and_publish', 'STALE_STUDENT_SOURCE',
                    'The timetable source changed before publication. Refresh the course list; your previous configuration is unchanged.',
                    409, source_version=locked_source,
                )
            state_row, state_created = TenantTimetableState.objects.select_for_update().get_or_create(
                pk=1, defaults={'revision': 1},
            )
            if state_created:
                if expected_revision != 0:
                    return _timetable_diagnostic_response(
                        request, 'save_and_publish', 'REVISION_CONFLICT',
                        'Another timetable change was saved. Refresh the configuration and try again; the previous timetable is unchanged.',
                        409, source_version=source_version,
                    )
                # Revision zero represents the absent row in GET responses. Keep
                # the inserted row constraint-safe, then advance it to revision 1.
                state_row.revision = 0
            elif state_row.revision != expected_revision:
                return _timetable_diagnostic_response(
                    request, 'save_and_publish', 'REVISION_CONFLICT',
                    'Another timetable change was saved. Refresh the configuration and try again; the previous timetable is unchanged.',
                    409, source_version=source_version,
                )

            previous = state_row.state if isinstance(state_row.state, dict) else {}
            previous_selection = previous.get('configured_course')
            if not isinstance(previous_selection, dict):
                existing = previous.get('schedules', [])
                existing = existing if isinstance(existing, list) else []
                previous_selection = {
                    'cohort': existing[0].get('cohort', '') if existing and isinstance(existing[0], dict) else '',
                    'code': existing[0].get('code', '') if existing and isinstance(existing[0], dict) else '',
                    'title': existing[0].get('title', '') if existing and isinstance(existing[0], dict) else '',
                }
            if cohort_only_selection:
                same_course = (
                    _normalized_timetable_identity(previous_selection.get('cohort')) == wanted[0]
                )
            else:
                same_course = tuple(
                    _normalized_timetable_identity(previous_selection.get(key))
                    for key in ('cohort', 'code', 'title')
                ) == wanted
            prior_schedules = previous.get('schedules', []) if isinstance(previous.get('schedules'), list) else []
            previous_by_identity = {}
            if same_course and state_row.source_version == source_version:
                for item in prior_schedules:
                    if not isinstance(item, dict):
                        continue
                    identity = (
                        _normalized_timetable_identity(item.get('cohort')),
                        _normalized_timetable_identity(item.get('code')),
                        _normalized_timetable_identity(item.get('title')),
                        item.get('originalDay') or item.get('day'),
                        item.get('originalStartSlot', item.get('startSlot')),
                    )
                    previous_by_identity[identity] = item

            published_schedules = []
            for schedule in (
                schedule
                for selected_item in selected_courses
                for schedule in selected_item['schedules']
            ):
                identity = (
                    _normalized_timetable_identity(schedule.get('cohort')),
                    _normalized_timetable_identity(schedule.get('code')),
                    _normalized_timetable_identity(schedule.get('title')),
                    schedule.get('day'), schedule.get('startSlot'),
                )
                saved = dict(schedule)
                old = previous_by_identity.get(identity)
                if old:
                    for key in (
                        'venue', 'status', 'venueObtained', 'needsVenue', 'swapType',
                        'swapUntil', 'swapPairId', 'originalDay', 'originalStartSlot',
                    ):
                        if key in old:
                            saved[key] = old[key]
                    if old.get('swapType'):
                        saved['day'] = old.get('day', saved['day'])
                        saved['startSlot'] = old.get('startSlot', saved['startSlot'])
                published_schedules.append(saved)

            venues = sorted({
                str(item.get('venue')).strip()
                for item in published_schedules
                if item.get('venue')
            })
            configured_course = {
                'cohort': selected_courses[0]['cohort'],
                'code': selected_courses[0]['code'],
                'title': selected_courses[0]['title'],
                # Keep the owner's published workbook-derived structure as the
                # reset baseline. The editable state can change independently.
                'source_version': source_version,
                'institution_title': str(indexed.get('institution_title') or '')[:255],
                'source_label': str(source['filename'] or 'Founder timetable')[:255],
                'default_schedules': [
                    dict(schedule)
                    for selected_item in selected_courses
                    for schedule in selected_item['schedules']
                ],
            }
            if cohort_only_selection:
                configured_course['modules'] = [
                    {'code': item['code'], 'title': item['title']}
                    for item in selected_courses
                ]
            new_state = {
                'institutionTitle': str(indexed.get('institution_title') or '')[:255],
                'sourceLabel': str(source['filename'] or 'Founder timetable')[:255],
                'cohort': selected_courses[0]['cohort'][:100],
                'configured_course': configured_course,
                'schedules': published_schedules,
                'venues': venues[:500],
                'lastSundayReview': previous.get('lastSundayReview') if same_course else None,
                'published': True,
                'sourceVersion': source_version,
            }
            state_row.state = new_state
            state_row.source_version = source_version
            state_row.updated_by_owner_id = getattr(tenant, 'owner_id', None)
            state_row.revision += 1
            state_row.save(update_fields=[
                'state', 'source_version', 'updated_by_owner_id', 'revision', 'updated_at',
            ])
    except Exception as error:
        return _timetable_diagnostic_response(
            request, 'save_and_publish', 'TIMETABLE_SAVE_FAILED',
            'The selected timetable could not be published. Your previous configuration is unchanged. Share this error ID with support.',
            500, exception=error, source_version=source_version,
        )

    response = JsonResponse({
        'success': True,
        'published': True,
        'revision': state_row.revision,
        'source_version': source_version,
        'configured_course': new_state['configured_course'],
        'schedule_count': len(published_schedules),
    })
    response['Cache-Control'] = 'private, no-store'
    return response


def _founder_timetable_json(request_id, payload, status=200):
    response = JsonResponse(payload, status=status)
    response['X-Request-ID'] = request_id
    return response


def _delete_old_timetable_source(storage, name, request_id):
    """Best-effort cleanup after commit; never turn a committed save into a failure."""
    try:
        storage.delete(name)
    except Exception:
        logger.exception('Could not remove replaced timetable workbook; request_id=%s', request_id)


def _validate_student_timetable_workbook(upload, selected_sheet_name):
    """Validate a workbook using the same reduction path as the upload endpoint."""
    return prepare_student_workbook(upload, selected_sheet_name).sheet_name


@require_http_methods(['GET', 'PUT'])
def api_timetable_state(request, *args, **kwargs):
    """Read the current tenant timetable; only its owner can save changes."""
    tenant = getattr(request, 'tenant', None)
    if request.method == 'GET':
        source_data = None
        exam_sources = {}
        source_lookup_failed = False
        source_lookup_diagnostic = None
        try:
            with schema_context('public'):
                source_data = _founder_timetable_source_payload()
                from exams.services import exam_sources_metadata
                exam_sources = exam_sources_metadata()
        except (DatabaseError, OperationalError, ProgrammingError) as error:
            source_lookup_failed = True
            error_id = f"UNI-TT-{timezone.now():%Y%m%d}-{uuid.uuid4().hex.upper()}"
            source_lookup_diagnostic = {
                'error_id': error_id,
                'error_code': 'STUDENT_SOURCE_LOOKUP_FAILED',
                'error': 'The shared student timetable source could not be checked.',
            }
            tenant = getattr(request, 'tenant', None)
            user = request.session.get('service_user') or {}
            logger.exception(
                'Timetable operation failed: %s', {
                    **source_lookup_diagnostic,
                    'operation': 'timetable_state_read',
                    'path': request.path,
                    'tenant_id': getattr(tenant, 'id', None),
                    'tenant_schema': getattr(tenant, 'schema_name', None),
                    'user_id': user.get('owner_id'),
                    'timestamp': timezone.now().isoformat(),
                },
            )

        is_real_tenant = bool(tenant and getattr(tenant, 'schema_name', None) not in {None, '', 'public'})
        state_row = TenantTimetableState.objects.filter(pk=1).first() if is_real_tenant else None
        state_data = state_row.state if state_row and isinstance(state_row.state, dict) else None
        if is_real_tenant:
            from service.views import _has_owner_admin_access
            owner_access = _has_owner_admin_access(request, tenant)
        else:
            owner_access = False
        if request.GET.get('owner_check') == '1' and is_real_tenant and not owner_access:
            return _timetable_diagnostic_response(
                request, 'owner_timetable_access', 'OWNER_PERMISSION_DENIED',
                'Your owner session could not be verified for this tenant. Sign in as the tenant owner and retry.',
                403,
            )
        state_matches_source = bool(
            state_row and source_data and state_row.source_version == source_data['version']
        )
        published = bool(
            state_matches_source
            and state_data
            and state_data.get('published', True)
            and isinstance(state_data.get('schedules'), list)
            and state_data['schedules']
        )
        response_source = source_data
        timetable_status = 'available'
        response_data = state_data
        if owner_access and source_data:
            response_source = {
                **source_data,
                'url': f"{_tenant_base_path(request)}/api/timetable/source-file/",
            }
        elif source_data:
            response_source = {key: value for key, value in source_data.items() if key != 'url'}
        if is_real_tenant:
            if source_lookup_failed:
                timetable_status = 'unavailable'
                response_data = None
                published = False
            elif not source_data:
                timetable_status = 'not_provided'
                response_data = None
                published = False
            elif not published:
                timetable_status = 'owner_setup'
                response_data = state_data if owner_access else None
            else:
                timetable_status = 'published'
                if not owner_access and state_data:
                    selected_cohort = str(state_data.get('cohort') or '').strip()
                    reader_state = dict(state_data)
                    reader_state['schedules'] = [
                        schedule for schedule in state_data.get('schedules', [])
                        if isinstance(schedule, dict)
                        and selected_cohort
                        and str(schedule.get('cohort') or '').strip() == selected_cohort
                    ] if isinstance(state_data.get('schedules'), list) else []
                    reader_state['venues'] = sorted({
                        str(schedule.get('venue')).strip()
                        for schedule in reader_state['schedules']
                        if schedule.get('venue')
                    })
                    configured_course = reader_state.get('configured_course')
                    if isinstance(configured_course, dict):
                        reader_state['configured_course'] = {
                            key: value for key, value in configured_course.items()
                            if key not in {'default_schedules', 'source_version', 'institution_title', 'source_label'}
                        }
                    response_data = reader_state
        response_data = {
            'success': True,
            'data': response_data,
            'revision': state_row.revision if state_row else 0,
            'source_version': source_data['version'] if source_data else 0,
            'source': response_source,
            'exam_sources': exam_sources,
            'timetable_status': timetable_status,
            'published': published,
            'owner_access': owner_access,
        }
        if source_lookup_diagnostic:
            response_data.update(source_lookup_diagnostic)
        access_scope = 'owner' if owner_access else 'reader'
        exam_versions = '-'.join(
            f'{source_type}{source.get("version", 0)}{int(bool(source.get("has_file")))}'
            for source_type, source in sorted(exam_sources.items())
        )
        etag = f'"timetable-{response_data["source_version"]}-{response_data["revision"]}-{timetable_status}-{access_scope}-{exam_versions}-{int(bool(source_lookup_diagnostic))}"'
        if request.headers.get('If-None-Match') == etag:
            response = HttpResponseNotModified()
            response['ETag'] = etag
            return response
        response = JsonResponse(response_data)
        response['ETag'] = etag
        response['Cache-Control'] = 'private, no-cache'
        if source_lookup_diagnostic:
            response['X-Error-ID'] = source_lookup_diagnostic['error_id']
        return response

    if not tenant or getattr(tenant, 'schema_name', None) == 'public':
        return JsonResponse({'success': False, 'error': 'A tenant workspace is required'}, status=400)
    from service.views import _has_owner_admin_access
    if not _has_owner_admin_access(request, tenant):
        return _tenant_owner_session_error(request)
    try:
        with schema_context('public'):
            current_source = _founder_timetable_source_payload()
    except (DatabaseError, OperationalError, ProgrammingError):
        logger.exception('Could not verify the shared timetable source before saving tenant state')
        return JsonResponse({'success': False, 'error': 'The shared timetable source is unavailable'}, status=503)
    if not current_source:
        return JsonResponse({'success': False, 'error': 'Your provider has not supplied a timetable yet'}, status=409)
    try:
        if len(request.body) > 20 * 1024 * 1024:
            return JsonResponse({'success': False, 'error': 'Timetable data exceeds the 20 MB limit'}, status=413)
        body = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON payload'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'success': False, 'error': 'Timetable payload must be an object'}, status=400)
    if 'expected_revision' not in body:
        return JsonResponse({
            'success': False,
            'error': 'Reload the timetable before saving so the current version can be checked.',
        }, status=428)
    state = body.get('state')
    schedules = state.get('schedules') if isinstance(state, dict) else None
    if not isinstance(schedules, list) or len(schedules) > 20000:
        return JsonResponse({'success': False, 'error': 'Timetable state must contain a valid schedules list'}, status=400)
    published = state.get('published', True)
    if not isinstance(published, bool):
        return JsonResponse({'success': False, 'error': 'Published must be true or false'}, status=400)
    if published and not schedules:
        return JsonResponse({'success': False, 'error': 'A timetable must contain at least one schedule before it can be shared'}, status=400)
    expected_revision = None
    if 'expected_revision' in body:
        value = body['expected_revision']
        if isinstance(value, bool):
            return JsonResponse({'success': False, 'error': 'Invalid timetable revision'}, status=400)
        try:
            expected_revision = int(value)
        except (TypeError, ValueError):
            return JsonResponse({'success': False, 'error': 'Invalid timetable revision'}, status=400)
        if expected_revision < 0:
            return JsonResponse({'success': False, 'error': 'Invalid timetable revision'}, status=400)

    allowed_days = {'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'}
    allowed_schedule_keys = {
        'id', 'cohort', 'code', 'title', 'lecturer', 'day', 'startSlot', 'duration',
        'venue', 'status', 'needsVenue', 'venueObtained', 'temp', 'tempId', 'dateLabel',
        'expiresAt', 'swapType', 'swapUntil', 'swapPairId', 'originalDay', 'originalStartSlot',
        'isActivity', 'activityType', 'leader', 'agenda',
    }
    clean_schedules = []
    schedule_ids = set()
    for item in schedules:
        if not isinstance(item, dict):
            return JsonResponse({'success': False, 'error': 'Every schedule entry must be an object'}, status=400)
        if item.get('day') not in allowed_days:
            return JsonResponse({'success': False, 'error': 'Schedule entry has an invalid day'}, status=400)
        try:
            if isinstance(item.get('startSlot'), bool) or isinstance(item.get('duration'), bool):
                raise ValueError
            start_slot = int(item.get('startSlot'))
            duration = int(item.get('duration'))
        except (TypeError, ValueError):
            return JsonResponse({'success': False, 'error': 'Schedule entry has an invalid time slot'}, status=400)
        if not 0 <= start_slot < 14 or not 1 <= duration <= 14 - start_slot:
            return JsonResponse({'success': False, 'error': 'Schedule entry is outside the timetable hours'}, status=400)
        clean_item = {key: value for key, value in item.items() if key in allowed_schedule_keys}
        schedule_id = clean_item.get('id')
        if not isinstance(schedule_id, (str, int)) or isinstance(schedule_id, bool):
            return JsonResponse({'success': False, 'error': 'Every schedule entry must have a unique identifier'}, status=400)
        schedule_id = str(schedule_id).strip()
        if not schedule_id or len(schedule_id) > 120 or schedule_id in schedule_ids:
            return JsonResponse({'success': False, 'error': 'Every schedule entry must have a unique identifier'}, status=400)
        schedule_ids.add(schedule_id)
        clean_item['id'] = schedule_id
        if clean_item.get('status') not in (None, 'KIPO', 'HAKIPO'):
            return JsonResponse({'success': False, 'error': 'Schedule entry has an invalid attendance status'}, status=400)
        for key in ('id', 'cohort', 'code', 'title', 'lecturer', 'venue', 'status', 'swapType', 'swapUntil', 'swapPairId', 'activityType', 'leader', 'agenda'):
            if key in clean_item and clean_item[key] is not None:
                clean_item[key] = str(clean_item[key])[:500]
        if clean_item.get('originalDay') not in allowed_days:
            clean_item.pop('originalDay', None)
        if 'originalStartSlot' in clean_item:
            try:
                if isinstance(clean_item['originalStartSlot'], bool):
                    raise ValueError
                original_start_slot = int(clean_item['originalStartSlot'])
            except (TypeError, ValueError):
                clean_item.pop('originalStartSlot', None)
            else:
                if 0 <= original_start_slot < 14:
                    clean_item['originalStartSlot'] = original_start_slot
                else:
                    clean_item.pop('originalStartSlot', None)
        if clean_item.get('swapType') not in {'temporary', 'permanent'}:
            clean_item.pop('swapType', None)
        for flag in ('isActivity', 'needsVenue', 'venueObtained', 'temp'):
            if flag in clean_item and not isinstance(clean_item[flag], bool):
                clean_item.pop(flag)
        clean_item['startSlot'] = start_slot
        clean_item['duration'] = duration
        clean_schedules.append(clean_item)

    raw_venues = state.get('venues', [])
    if not isinstance(raw_venues, list):
        return JsonResponse({'success': False, 'error': 'Venues must be a list'}, status=400)
    try:
        raw_source_version = body.get('source_version')
        if isinstance(raw_source_version, bool):
            raise ValueError
        source_version = max(0, int(raw_source_version or 0))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid timetable source version'}, status=400)
    if source_version != current_source['version']:
        return JsonResponse({'success': False, 'error': 'The provider updated the timetable. Reload it before saving.'}, status=409)
    clean_state = {
        'institutionTitle': str(state.get('institutionTitle') or '')[:255],
        'sourceLabel': str(state.get('sourceLabel') or 'Founder timetable')[:255],
        'cohort': str(state.get('cohort') or '')[:100],
        'schedules': clean_schedules,
        'venues': [str(value)[:255] for value in raw_venues if isinstance(value, (str, int, float))][:500],
        'lastSundayReview': state.get('lastSundayReview'),
        'published': published,
        'sourceVersion': source_version,
    }
    with transaction.atomic():
        state_row, state_created = TenantTimetableState.objects.select_for_update().get_or_create(
            pk=1,
            defaults={'revision': 1},
        )
        if state_created:
            if expected_revision not in (None, 0):
                return JsonResponse({
                    'success': False,
                    'error': 'Another administrator saved a newer timetable. Reload before saving again.',
                    'revision': state_row.revision,
                }, status=409)
            # An absent row is exposed as revision zero, but persisted rows must
            # satisfy the tenant schema's revision >= 1 constraint.
            state_row.revision = 0
        elif expected_revision is not None and state_row.revision != expected_revision:
            return JsonResponse({
                'success': False,
                'error': 'Another administrator saved a newer timetable. Reload before saving again.',
                'revision': state_row.revision,
            }, status=409)
        existing_state = state_row.state if isinstance(state_row.state, dict) else {}
        configured_course = existing_state.get('configured_course')
        if isinstance(configured_course, dict):
            # The course selection is authoritative in the owner configuration
            # endpoint. Ordinary timetable edits must not erase or replace it.
            clean_state['configured_course'] = configured_course
        state_row.state = clean_state
        state_row.source_version = clean_state['sourceVersion']
        state_row.updated_by_owner_id = _get_product_owner_id(request)
        state_row.revision += 1
        state_row.save(update_fields=['state', 'source_version', 'updated_by_owner_id', 'revision', 'updated_at'])
    return JsonResponse({'success': True, 'revision': state_row.revision})


@require_http_methods(['GET'])
def api_tenant_timetable_source_file(request, *args, **kwargs):
    """Stream the shared workbook only to the active owner of this tenant."""
    tenant = getattr(request, 'tenant', None)
    if not tenant or getattr(tenant, 'schema_name', None) in {None, '', 'public'}:
        return JsonResponse({'success': False, 'error': 'A tenant workspace is required'}, status=400)
    from service.views import _has_owner_admin_access
    if not _has_owner_admin_access(request, tenant):
        return _timetable_diagnostic_response(
            request, 'student_workbook_download', 'OWNER_PERMISSION_DENIED',
            'Your owner session could not download this tenant timetable source.', 403,
        )

    try:
        with schema_context('public'):
            source = FounderTimetableSource.objects.filter(pk=1).first()
            if not source or not source.file:
                return _timetable_diagnostic_response(
                    request, 'student_workbook_download', 'STUDENT_WORKBOOK_MISSING',
                    'The student timetable source has not been uploaded.', 404,
                )
            file_handle = source.file.open('rb')
            filename = Path(source.original_filename or source.file.name).name
    except (DatabaseError, OperationalError, ProgrammingError) as error:
        return _timetable_diagnostic_response(
            request, 'student_workbook_download', 'STUDENT_WORKBOOK_LOOKUP_FAILED',
            'The student timetable source could not be located. Retry or share this error ID with support.',
            503, exception=error,
        )
    except Exception as error:
        return _timetable_diagnostic_response(
            request, 'student_workbook_download', 'STUDENT_WORKBOOK_OPEN_FAILED',
            'The student timetable file could not be opened. Retry or share this error ID with support.',
            503, exception=error,
        )

    content_type = (
        'application/vnd.ms-excel'
        if filename.lower().endswith('.xls')
        else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response = FileResponse(file_handle, as_attachment=True, filename=filename, content_type=content_type)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    response['X-Request-ID'] = f"UNI-TT-{timezone.now():%Y%m%d}-{uuid.uuid4().hex.upper()}"
    return response


@require_http_methods(['GET', 'POST', 'DELETE'])
def api_founder_timetable_source(request, *args, **kwargs):
    """Founder-only current XLSX source shared with all public timetable views."""
    request_id = uuid.uuid4().hex
    if not is_public_founder_staff_request(request):
        return _founder_timetable_json(request_id, {'success': False, 'error': 'Founder access required'}, status=403)

    if request.method == 'POST':
        upload = request.FILES.get('file')
        if not upload or not upload.name.lower().endswith('.xlsx'):
            return _founder_timetable_json(request_id, {'success': False, 'error': 'Choose a valid Excel .xlsx workbook.'}, status=400)
        if upload.size > 25 * 1024 * 1024:
            return _founder_timetable_json(request_id, {'success': False, 'error': 'Timetable files must be 25 MB or smaller.'}, status=413)
        student_sheet_name = request.POST.get('student_sheet_name', '').strip()
        if len(student_sheet_name) > 100:
            return _founder_timetable_json(request_id, {'success': False, 'error': 'The selected worksheet name is too long.'}, status=400)
        try:
            artifact = prepare_student_workbook(upload, student_sheet_name)
            student_sheet_name = artifact.sheet_name
        except StudentWorkbookError as exc:
            return _founder_timetable_json(request_id, {'success': False, 'error': str(exc)}, status=400)

        saved_name = None
        storage = None
        old_name = None
        current = None
        try:
            with schema_context('public'), transaction.atomic():
                current = FounderTimetableSource.objects.filter(pk=1).first()
                old_name = current.file.name if current and current.file else None
                if current is None:
                    current = FounderTimetableSource(pk=1, version=0)
                current.original_filename = upload.name[:255]
                current.student_sheet_name = student_sheet_name
                current.uploaded_by_id = request.user.id
                current.version = max(
                    (current.version or 0) + 1,
                    int(timezone.localdate().strftime('%Y%m%d')),
                )
                reduced_upload = ContentFile(artifact.content, name=upload.name)
                current.file = reduced_upload
                storage = current.file.storage
                current.save()
                saved_name = current.file.name
                storage = current.file.storage
                if old_name and old_name != saved_name:
                    transaction.on_commit(lambda: _delete_old_timetable_source(storage, old_name, request_id))
                payload = _founder_timetable_source_payload()
            return _founder_timetable_json(request_id, {
                'success': True,
                'data': payload,
                'processing': {
                    'original_bytes': artifact.original_bytes,
                    'stored_bytes': artifact.reduced_bytes,
                    'bytes_saved': artifact.bytes_saved,
                    'reduction_percent': artifact.reduction_percent,
                    'worksheet_count_before': artifact.worksheet_count_before,
                    'worksheet_count_after': artifact.worksheet_count_after,
                },
            })
        except DatabaseError:
            logger.exception('Founder timetable source database commit failed; request_id=%s', request_id)
            if not saved_name and current and current.file and current.file._committed:
                saved_name = current.file.name
            if storage and saved_name and saved_name != old_name:
                try:
                    storage.delete(saved_name)
                except Exception:
                    logger.exception('Could not clean up uncommitted timetable workbook; request_id=%s', request_id)
            return _founder_timetable_json(request_id, {
                'success': False,
                'error': f'The workbook could not be saved to the timetable record. The previous source remains active. Reference: {request_id}',
            }, status=503)
        except Exception:
            logger.exception('Founder timetable source storage failed; request_id=%s', request_id)
            if not saved_name and current and current.file and current.file._committed:
                saved_name = current.file.name
            if storage and saved_name and saved_name != old_name:
                try:
                    storage.delete(saved_name)
                except Exception:
                    logger.exception('Could not clean up failed timetable workbook; request_id=%s', request_id)
            return _founder_timetable_json(request_id, {
                'success': False,
                'error': f'The workbook could not be stored. The previous source remains active. Reference: {request_id}',
            }, status=502)

    try:
        with schema_context('public'):
            current = FounderTimetableSource.objects.filter(pk=1).first()
            if request.method == 'GET':
                return _founder_timetable_json(request_id, {'success': True, 'data': _founder_timetable_source_payload()})

            if current and current.file:
                file_name = current.file.name
                storage = current.file.storage
                current.file = ''
                current.original_filename = ''
                current.student_sheet_name = ''
                current.uploaded_by_id = None
                current.version = (current.version or 0) + 1
                with transaction.atomic():
                    current.save(update_fields=['file', 'original_filename', 'student_sheet_name', 'uploaded_by_id', 'version', 'uploaded_at'])
                    transaction.on_commit(lambda: _delete_old_timetable_source(storage, file_name, request_id))
        return _founder_timetable_json(request_id, {'success': True, 'data': None})
    except DatabaseError:
        logger.exception('Founder timetable source request failed; request_id=%s', request_id)
        return _founder_timetable_json(request_id, {
            'success': False,
            'error': f'The timetable source could not be updated. Reference: {request_id}',
        }, status=503)


# ---------------------------------------------------------------------------
# Founder / SaaS control panel
# ---------------------------------------------------------------------------

def founder_saas_system_control(request, *args, **kwargs):
    if request.method == 'POST' and request.POST.get('action') == 'founder_login':
        login_identifier = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        user_model = get_user_model()
        founder = user_model.objects.filter(
            Q(email__iexact=login_identifier) | Q(username__iexact=login_identifier)
        ).first()

        if not founder or not founder.is_active or not founder.is_staff or not founder.check_password(password):
            messages.error(request, 'Invalid founder email or password.')
            return render(request, 'admin_only/founder_login.html', status=403)

        auth_login(request, founder)
        messages.success(request, 'Founder access granted.')
        return redirect('founder_saas_system_control')

    if not request.user.is_authenticated or not request.user.is_active or not request.user.is_staff:
        return render(request, 'admin_only/founder_login.html', status=200)

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'founder_logout':
            auth_logout(request)
            messages.success(request, 'Founder logged out.')
            return redirect('founder_saas_system_control')

        if action == 'create_owner':
            program_name = request.POST.get('program_name', '').strip()
            email = request.POST.get('email', '').strip()
            password = request.POST.get('password', '')
            confirm_password = request.POST.get('confirm_password', '')

            if not program_name or not email or not password:
                messages.error(request, 'Program name, email, and password are required.')
                return redirect('founder_saas_system_control')

            if password != confirm_password:
                messages.error(request, 'Passwords do not match.')
                return redirect('founder_saas_system_control')

            if OwnerUser.objects.filter(email__iexact=email).exists():
                messages.error(request, 'That owner email is already registered.')
                return redirect('founder_saas_system_control')

            try:
                with transaction.atomic():
                    owner = OwnerUser.objects.create(
                        email=email,
                        program_name=program_name,
                        password=make_password(password),
                        is_owner=True,
                        is_active=True,
                    )
                    tenant = create_owner_tenant(owner)
            except Exception as error:
                logger.exception("Founder owner creation failed for %s", email)
                messages.error(request, f'Owner registration failed. Please try again. Error: {error}')
                return redirect('founder_saas_system_control')

            messages.success(request, f'Owner {email} registered for {tenant.name}.')
            return redirect('founder_saas_system_control')

        tenant_id = request.POST.get('tenant_id', '').strip()
        tenant = CRTenant.objects.filter(id=tenant_id).select_related('owner').first()

        if not tenant:
            messages.error(request, 'Tenant not found.')
            return redirect('founder_saas_system_control')

        if action == 'reset_owner_password':
            owner = tenant.owner if tenant.owner_id else None
            password = request.POST.get('new_password', '')
            confirm_password = request.POST.get('confirm_password', '')
            if not owner:
                messages.error(request, 'This tenant does not have an owner account.')
            elif len(password) < 8:
                messages.error(request, 'The new password must be at least 8 characters long.')
            elif password != confirm_password:
                messages.error(request, 'The new passwords do not match.')
            else:
                owner.password = make_password(password)
                owner.save(update_fields=['password', 'updated_at'])
                logger.info('Founder reset password for owner id=%s tenant id=%s', owner.id, tenant.id)
                messages.success(request, f'Password reset for {owner.email}.')
            return redirect('founder_saas_system_control')

        if action == 'update_access':
            paid_until = parse_date(request.POST.get('paid_until', '').strip())
            plan = request.POST.get('plan', 'basic').strip() or 'basic'
            set_active = request.POST.get('is_active') == 'on'
            mark_trial = request.POST.get('is_trial') == 'on'

            tenant.is_active = set_active
            tenant.is_trial = mark_trial
            tenant.paid_until = paid_until
            if paid_until and not tenant.subscription_start:
                tenant.subscription_start = timezone.now().date()
            tenant.save(update_fields=['is_active', 'is_trial', 'paid_until', 'subscription_start'])

            if paid_until:
                normalized_plan = plan if plan in dict(TenantSubscription.PLAN_CHOICES) else 'basic'
                subscription_status = (
                    TenantSubscription.STATUS_TRIAL
                    if mark_trial
                    else resolve_subscription_status(
                        plan=normalized_plan,
                        end_date=paid_until,
                        is_active=set_active,
                    )
                )
                create_tenant_subscription(
                    tenant,
                    plan=normalized_plan,
                    status=subscription_status,
                    start_date=tenant.subscription_start or timezone.now().date(),
                    end_date=paid_until,
                    is_active=set_active,
                )

            messages.success(request, f'Access settings updated for {tenant.name}.')
            return redirect('founder_saas_system_control')

        if action == 'activate_custom_domain':
            custom_domain = request.POST.get('custom_domain', '').strip().lower()
            make_primary = request.POST.get('make_primary') == 'on'

            if not custom_domain:
                messages.error(request, 'Custom domain is required.')
                return redirect('founder_saas_system_control')

            existing_domain = Domain.objects.filter(domain=custom_domain).select_related('tenant').first()
            if existing_domain and existing_domain.tenant_id != tenant.id:
                messages.error(request, f'{custom_domain} is already assigned to another tenant.')
                return redirect('founder_saas_system_control')

            if make_primary:
                tenant.domains.update(is_primary=False)

            domain, created = Domain.objects.update_or_create(
                domain=custom_domain,
                defaults={'tenant': tenant, 'is_primary': make_primary},
            )

            tenant.is_active = True
            tenant.save(update_fields=['is_active'])

            action_word = 'activated' if created else 'updated'
            messages.success(request, f'Custom domain {custom_domain} {action_word} for {tenant.name}.')
            return redirect('founder_saas_system_control')

        if action == 'delete_owner':
            confirmation = request.POST.get('confirm_owner_email', '').strip()
            owner = _get_tenant_owner(tenant)

            if not owner:
                messages.error(request, 'This tenant does not have an owner account to delete.')
                return redirect('founder_saas_system_control')

            if confirmation.lower() != owner.email.lower():
                messages.error(request, 'Deletion blocked. Confirm with the exact owner email address.')
                return redirect('founder_saas_system_control')

            tenant_name = tenant.name
            owner_email = owner.email
            schema_name = tenant.schema_name

            try:
                with transaction.atomic():
                    _drop_tenant_schema(schema_name)
                    tenant.delete()
                    owner.delete()
            except Exception as error:
                logger.exception("Owner deletion failed for %s", owner_email)
                messages.error(
                    request,
                    f'Owner deletion failed for {owner_email}. Nothing was fully removed. Error: {error}',
                )
                return redirect('founder_saas_system_control')

            messages.success(
                request,
                f'Owner {owner_email} and tenant {tenant_name} were permanently deleted.',
            )
            return redirect('founder_saas_system_control')

        messages.error(request, 'Unknown founder action.')
        return redirect('founder_saas_system_control')

    # GET — dashboard
    total_tenants = CRTenant.objects.count()
    active_tenants = CRTenant.objects.filter(is_active=True).count()
    paid_tenants = CRTenant.objects.filter(
        is_active=True,
        paid_until__isnull=False,
        paid_until__gte=timezone.now().date(),
    ).count()
    expired_tenants = CRTenant.objects.filter(
        Q(is_active=False) | Q(paid_until__lt=timezone.now().date())
    ).distinct().count()
    metric_totals = TenantDashboardMetric.objects.aggregate(
        total_reviews=Sum('review_count'),
        pending_reviews=Sum('pending_review_count'),
    )
    tenant_page, metric_by_tenant_id = _founder_tenant_page(request.GET.get('page'))
    tenants = list(tenant_page)
    owner_rows = []
    for tenant in tenants:
        owner = tenant.owner
        metrics = metric_by_tenant_id.get(tenant.id)
        tenant.latest_subscription = (tenant.active_subscriptions or [None])[0]
        tenant.all_domains = tenant.ordered_domains
        tenant.member_count = metrics.member_count if metrics else 0
        tenant.review_count = metrics.review_count if metrics else 0
        tenant.pending_review_count = metrics.pending_review_count if metrics else 0
        tenant.avg_rating = metrics.average_rating if metrics else None
        tenant.schema_data_error = ''
        primary_domain = next((domain.domain for domain in tenant.all_domains if domain.is_primary), None)
        tenant.access_domain = _build_access_domain(primary_domain or tenant.subdomain)
        owner_rows.append({
            'tenant_id': tenant.id,
            'owner_name': tenant.name,
            'owner_email': owner.email if owner else 'No owner email',
            'phone_number': owner.phone_number if owner else '',
            'domain_url': tenant.access_domain,
            'paid_until': tenant.paid_until,
            'days_remaining': tenant.days_remaining,
            'status': 'active' if tenant.is_subscription_active else 'expired',
            'is_active': tenant.is_active,
            'is_trial': tenant.is_trial,
            'plan': (
                tenant.latest_subscription.plan
                if tenant.latest_subscription
                else ('trial' if tenant.is_trial else 'basic')
            ),
        })

    reviews = Comment.objects.select_related('owner', 'owner__tenant', 'member').order_by('-created_at')
    review_signals = (
        Comment.objects.values('owner__program_name')
        .annotate(
            total_reviews=Count('id'),
            pending_reviews=Count('id', filter=Q(status='pending')),
            average_rating=Avg('rating'),
        )
        .order_by('-total_reviews')
    )

    context = {
        'total_tenants': total_tenants,
        'active_tenants': active_tenants,
        'paid_tenants': paid_tenants,
        'expired_tenants': expired_tenants,
        'total_reviews': metric_totals['total_reviews'] or 0,
        'pending_reviews': metric_totals['pending_reviews'] or 0,
        'tenants': tenants,
        'tenant_page': tenant_page,
        'owner_rows': owner_rows,
        'reviews': reviews,
        'review_signals': review_signals,
        'today': timezone.now().date(),
    }
    from exams.models import FounderExamTimetableSource
    exam_source_choices = tuple(FounderExamTimetableSource.TYPE_CHOICES)
    try:
        with schema_context('public'):
            context['founder_timetable_source'] = _founder_timetable_source_payload()
            from exams.services import exam_sources_metadata
            source_rows = exam_sources_metadata()
            context['founder_exam_sources'] = [
                {**source_rows[source_type], 'label': label}
                for source_type, label in exam_source_choices
            ]
    except (DatabaseError, OperationalError, ProgrammingError):
        context['founder_timetable_source'] = None
        context['founder_exam_sources'] = [
            {'type': source_type, 'label': label, 'filename': None, 'version': 0, 'uploaded_at': None, 'has_file': False}
            for source_type, label in exam_source_choices
        ]
    return render(request, 'admin_only/founder_SAAS_system_control.html', context)


# ---------------------------------------------------------------------------
# API — Slider Images
# ---------------------------------------------------------------------------

def api_slider_images(request, *args, **kwargs):
    """GET: list active images.  POST: create image (owner only)."""
    if request.method == 'GET':
        def build_payload():
            owner_id = _get_product_owner_id(request)
            images = ImagePost.objects.filter(status='active')
            if owner_id is not None:
                images = images.filter(created_by=owner_id)
            data = [{
                'id': img.id,
                'title': img.title,
                'description': img.description or '',
                'image_url': img.cloudinary_url,
                'image_data': img.cloudinary_url,
                'category': img.category,
                'target_url': img.target_url or '',
                'order': img.display_order,
                'status': img.status,
                'expires_at': img.expires_at.isoformat() if img.expires_at else None,
                'created_at': img.created_at.isoformat() if img.created_at else None,
            } for img in images]
            return {'success': True, 'data': data}

        return _cached_json_response(request, 'slider_images', build_payload)

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            image = ImagePost.objects.create(
                title=body.get('title', ''),
                description=body.get('description', ''),
                cloudinary_url=body.get('cloudinary_url', body.get('image_url', body.get('image_data', ''))),
                cloudinary_public_id=body.get('cloudinary_public_id', ''),
                cloudinary_format=body.get('cloudinary_format', ''),
                category=body.get('category', 'important'),
                display_order=body.get('order', body.get('display_order', 0)),
                target_url=body.get('target_url', ''),
                created_by=_get_product_owner_id(request),
            )
            _invalidate_api_cache(request, 'slider_images')
            _publish_tenant_resource(request, 'slider-images')
            return JsonResponse({
                'success': True,
                'message': 'Image created successfully',
                'data': {
                    'id': image.id,
                    'title': image.title,
                    'description': image.description,
                    'image_url': image.cloudinary_url,
                    'category': image.category,
                    'order': image.display_order,
                },
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_slider_images POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_slider_image_detail(request, image_id, *args, **kwargs):
    """GET / PUT / DELETE a single image (owner only except GET)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    try:
        owner_id = _get_product_owner_id(request)
        image_qs = ImagePost.objects.all()
        if owner_id is not None:
            image_qs = image_qs.filter(created_by=owner_id)
        image = image_qs.get(id=image_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Image not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'data': {
                'id': image.id,
                'title': image.title,
                'description': image.description,
                'image_url': image.cloudinary_url,
                'image_data': image.cloudinary_url,
                'category': image.category,
                'order': image.display_order,
                'status': image.status,
                'created_at': image.created_at.isoformat() if image.created_at else None,
            },
        })

    if request.method == 'PUT':
        try:
            body = json.loads(request.body)
            image.title = body.get('title', image.title)
            image.description = body.get('description', image.description)
            image.cloudinary_url = body.get('cloudinary_url', body.get('image_url', body.get('image_data', image.cloudinary_url)))
            image.cloudinary_public_id = body.get('cloudinary_public_id', image.cloudinary_public_id)
            image.cloudinary_format = body.get('cloudinary_format', image.cloudinary_format)
            image.category = body.get('category', image.category)
            image.display_order = body.get('order', body.get('display_order', image.display_order))
            if 'target_url' in body:
                image.target_url = body['target_url']
            if 'status' in body:
                image.status = body['status']
            image.save()
            _invalidate_api_cache(request, 'slider_images')
            _publish_tenant_resource(request, 'slider-images')
            return JsonResponse({
                'success': True,
                'message': 'Image updated successfully',
                'data': {
                    'id': image.id,
                    'title': image.title,
                    'description': image.description,
                    'image_url': image.cloudinary_url,
                    'category': image.category,
                    'order': image.display_order,
                },
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_slider_image_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        image.delete()
        _invalidate_api_cache(request, 'slider_images')
        _publish_tenant_resource(request, 'slider-images')
        return JsonResponse({'success': True, 'message': 'Image deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Countdown Cards
# ---------------------------------------------------------------------------

def api_countdown_cards(request, *args, **kwargs):
    """GET: list published cards.  POST: create card (owner only)."""
    if request.method == 'GET':
        def build_payload():
            owner_id = _get_product_owner_id(request)
            cards = CountdownCard.objects.filter(status='active', is_published=True)
            if owner_id is not None:
                cards = cards.filter(created_by=str(owner_id))
            else:
                cards = cards.filter(created_by=PUBLIC_DEMO_COUNTDOWN_KEY)
            data = [{
                'id': card.id,
                'title': card.title,
                'description': card.description,
                'file_url': card.file_url,
                'start_time': card.start_time.isoformat() if card.start_time else None,
                'end_time': card.end_time.isoformat() if card.end_time else None,
                'status': card.status,
                'created_by': card.created_by,
                'created_at': card.created_at.isoformat() if card.created_at else None,
            } for card in cards]
            return {'success': True, 'data': data}

        return _cached_json_response(request, 'countdown_cards', build_payload)

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            start_time = _parse_datetime_input(body.get('start_time'))
            end_time = _parse_datetime_input(body.get('end_time'))
            card = CountdownCard.objects.create(
                title=body.get('title', ''),
                description=body.get('description', ''),
                file_url=body.get('file_url', ''),
                start_time=start_time,
                end_time=end_time,
                created_by=str(_get_product_owner_id(request) or body.get('created_by', PUBLIC_DEMO_COUNTDOWN_KEY)),
            )
            _invalidate_api_cache(request, 'countdown_cards')
            _publish_tenant_resource(request, 'countdown-cards')
            return JsonResponse({
                'success': True,
                'message': 'Countdown card created successfully',
                'data': {
                    'id': card.id,
                    'title': card.title,
                    'description': card.description,
                    'file_url': card.file_url,
                    'start_time': card.start_time.isoformat() if card.start_time else None,
                    'end_time': card.end_time.isoformat() if card.end_time else None,
                },
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_countdown_cards POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_countdown_card_detail(request, card_id, *args, **kwargs):
    """GET / PUT / DELETE a single countdown card (owner only)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    try:
        owner_id = _get_product_owner_id(request)
        card_qs = CountdownCard.objects.all()
        if owner_id is not None:
            card_qs = card_qs.filter(created_by=str(owner_id))
        else:
            card_qs = card_qs.filter(created_by=PUBLIC_DEMO_COUNTDOWN_KEY)
        card = card_qs.get(id=card_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Countdown card not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'data': {
                'id': card.id,
                'title': card.title,
                'description': card.description,
                'file_url': card.file_url,
                'start_time': card.start_time.isoformat() if card.start_time else None,
                'end_time': card.end_time.isoformat() if card.end_time else None,
                'status': card.status,
                'created_by': card.created_by,
            },
        })

    if request.method == 'PUT':
        try:
            body = json.loads(request.body)
            card.title = body.get('title', card.title)
            card.description = body.get('description', card.description)
            card.file_url = body.get('file_url', card.file_url)
            if 'start_time' in body:
                card.start_time = _parse_datetime_input(body['start_time'])
            if 'end_time' in body:
                card.end_time = _parse_datetime_input(body['end_time'])
            if 'status' in body:
                card.status = body['status']
            if 'is_published' in body:
                card.is_published = body['is_published']
            card.save()
            _invalidate_api_cache(request, 'countdown_cards')
            _publish_tenant_resource(request, 'countdown-cards')
            return JsonResponse({
                'success': True,
                'message': 'Countdown card updated successfully',
                'data': {
                    'id': card.id,
                    'title': card.title,
                    'description': card.description,
                    'file_url': card.file_url,
                    'status': card.status,
                },
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_countdown_card_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        card.delete()
        _invalidate_api_cache(request, 'countdown_cards')
        _publish_tenant_resource(request, 'countdown-cards')
        return JsonResponse({'success': True, 'message': 'Countdown card deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Properties (Lost & Found)
# ---------------------------------------------------------------------------

def api_properties(request, *args, **kwargs):
    """GET: list properties.  POST: create property."""
    if request.method == 'GET':
        def build_payload():
            category = request.GET.get('category')
            status = request.GET.get('status')

            properties = _scope_properties_queryset(request)
            if category:
                properties = properties.filter(category=category)
            if status:
                properties = properties.filter(status=status)

            page, meta = _paginate_queryset(request, properties)
            data = [_serialize_property(prop) for prop in page]
            return {'success': True, 'data': data, 'meta': meta}

        return _cached_json_response(request, 'properties', build_payload)

    if request.method == 'POST':
        tenant = getattr(request, 'tenant', None)
        tenant_scoped_submission = bool(tenant and getattr(tenant, 'schema_name', None) not in (None, '', 'public'))

        denied = _ensure_owner_system_access(request)
        if denied and not tenant_scoped_submission:
            return denied
        try:
            body = json.loads(request.body)
            date_found = _parse_datetime_input(body.get('date_found'))
            created_by = _get_product_owner_id(request)
            if created_by is None and tenant_scoped_submission:
                created_by = getattr(tenant, 'owner_id', None)

            prop = Property.objects.create(
                item_name=body.get('item_name', ''),
                description=body.get('description', ''),
                category=body.get('category', 'other'),
                location=body.get('location', ''),
                date_found=date_found,
                image_url=body.get('image_url', ''),
                property_type=body.get('property_type', ''),
                registration_number=body.get('registration_number', ''),
                contact_info=body.get('contact_info', ''),
                reported_by=body.get('reported_by'),
                claimant_name=body.get('claimant_name', ''),
                claimant_contact=body.get('claimant_contact', ''),
                claim_proof=body.get('claim_proof', ''),
                claimed_at=_parse_datetime_input(body.get('claimed_at')),
                status=body.get('status', 'unclaimed'),
                created_by=created_by,
            )
            _invalidate_api_cache(request, 'properties')
            return JsonResponse({
                'success': True,
                'message': 'Property created successfully',
                'data': _serialize_property(prop),
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_properties POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_property_detail(request, property_id, *args, **kwargs):
    """GET / PUT / DELETE a single property."""
    try:
        prop = _scope_properties_queryset(request).get(id=property_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Property not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({'success': True, 'data': _serialize_property(prop)})

    if request.method == 'PUT':
        try:
            body = json.loads(request.body)
            is_claim_submission = (
                body.get('status') == 'claimed'
                and any(key in body for key in ['claimant_name', 'claimant_contact', 'claim_proof', 'claimed_at'])
            )
            if is_claim_submission:
                # Public claimants may submit evidence, but must never be able
                # to alter the owner-managed property details in the same PUT.
                if prop.status == 'claimed':
                    return JsonResponse(
                        {'success': False, 'error': 'Property has already been claimed'},
                        status=409,
                    )
                prop.status = 'claimed'
                prop.claimant_name = body.get('claimant_name') or ''
                prop.claimant_contact = body.get('claimant_contact') or ''
                prop.claim_proof = body.get('claim_proof') or ''
                prop.claimed_at = _parse_datetime_input(body.get('claimed_at'))
                prop.save(update_fields=[
                    'status', 'claimant_name', 'claimant_contact',
                    'claim_proof', 'claimed_at', 'updated_at',
                ])
                _invalidate_api_cache(request, 'properties')
                return JsonResponse({
                    'success': True,
                    'message': 'Property claim submitted successfully',
                    'data': _serialize_property(prop),
                })

            if not is_claim_submission:
                denied = _ensure_owner_system_access(request)
                if denied:
                    return denied

            prop.item_name = body.get('item_name', prop.item_name)
            prop.description = body.get('description', prop.description)
            prop.category = body.get('category', prop.category)
            prop.location = body.get('location', prop.location)
            if 'date_found' in body:
                prop.date_found = _parse_datetime_input(body['date_found'])
            prop.image_url = body.get('image_url', prop.image_url)
            prop.property_type = body.get('property_type', prop.property_type)
            prop.registration_number = body.get('registration_number', prop.registration_number)
            prop.contact_info = body.get('contact_info', prop.contact_info)
            if 'status' in body:
                prop.status = body['status']
            if 'claimed_by' in body:
                prop.claimed_by = body['claimed_by']
            if 'claimant_name' in body:
                prop.claimant_name = body.get('claimant_name') or ''
            if 'claimant_contact' in body:
                prop.claimant_contact = body.get('claimant_contact') or ''
            if 'claim_proof' in body:
                prop.claim_proof = body.get('claim_proof') or ''
            if 'claimed_at' in body:
                prop.claimed_at = _parse_datetime_input(body.get('claimed_at'))
            prop.save()
            _invalidate_api_cache(request, 'properties')
            return JsonResponse({
                'success': True,
                'message': 'Property updated successfully',
                'data': _serialize_property(prop),
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_property_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        prop.delete()
        _invalidate_api_cache(request, 'properties')
        return JsonResponse({'success': True, 'message': 'Property deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Users
# ---------------------------------------------------------------------------

def api_users(request, *args, **kwargs):
    """GET: list users.  POST: create user."""
    if request.method == 'GET':
        if not _has_owner_system_access(request):
            return JsonResponse({'success': False, 'error': 'Owner login required for this tenant system'}, status=403)
        try:
            def build_payload():
                users = (
                    _scope_users_queryset(request)
                    .filter(is_active=True)
                    .only(
                        'id',
                        'full_name',
                        'registration_number',
                        'email',
                        'phone',
                        'status',
                        'role',
                        'group_name',
                        'case_info',
                        'is_verified',
                        'created_at',
                        'custom_fields',
                    )
                )
                page, meta = _paginate_queryset(request, users)
                data = [_serialize_user(user) for user in page]
                return {'success': True, 'data': data, 'meta': meta}

            return _cached_json_response(request, 'users', build_payload)
        except (DatabaseError, OperationalError, ProgrammingError) as error:
            return _user_schema_error_response(error)

    if request.method == 'POST':
        tenant = getattr(request, 'tenant', None)
        tenant_scoped_submission = bool(tenant and getattr(tenant, 'schema_name', None) not in (None, '', 'public'))

        denied = _ensure_owner_system_access(request)
        if denied and not tenant_scoped_submission:
            return denied
        try:
            try:
                body = json.loads(request.body)
            except json.JSONDecodeError:
                return JsonResponse({'success': False, 'error': 'Invalid JSON in request body'}, status=400)

            owner_id = _get_product_owner_id(request)
            is_public_tenant_signup = denied is not None and tenant_scoped_submission

            if owner_id is None and tenant_scoped_submission:
                owner_id = getattr(tenant, 'owner_id', None)

            if is_public_tenant_signup:
                allowed_keys = {
                    'full_name', 'name', 'fullName', 'display_name',
                    'registration_number', 'reg_no', 'regNo', 'regNumber',
                    'email', 'phone', 'phone_number', 'contact_phone', 'role',
                }
                body = {key: value for key, value in body.items() if key in allowed_keys}
                body['role'] = 'member'
                body.pop('group_name', None)
                body.pop('case_info', None)
                body.pop('status', None)

            # Normalise field name aliases
            if 'full_name' not in body:
                for alias in ('name', 'fullName', 'display_name'):
                    if alias in body:
                        body['full_name'] = body[alias].strip()
                        break
            if 'registration_number' not in body:
                for alias in ('reg_no', 'regNo', 'regNumber'):
                    if alias in body:
                        body['registration_number'] = body[alias].strip()
                        break

            full_name = body.get('full_name', '').strip()
            registration_number = body.get('registration_number', '').strip()

            if not full_name:
                return JsonResponse(
                    {'success': False, 'error': 'full_name is required (provide full_name, name or fullName)'},
                    status=400,
                )
            if not registration_number:
                return JsonResponse(
                    {'success': False, 'error': 'registration_number is required (provide registration_number, reg_no or regNo)'},
                    status=400,
                )

            email = body.get('email', '').strip() or None
            if email and '@' not in email:
                return JsonResponse({'success': False, 'error': 'Invalid email format'}, status=400)

            requested_group_name = str(body.get('group_name', '')).strip()
            target_group = None
            if requested_group_name:
                try:
                    target_group = _scope_groups_queryset(request).get(group_name=requested_group_name)
                except ObjectDoesNotExist:
                    return JsonResponse({'success': False, 'error': 'Group not found'}, status=400)

            # Use get_or_create to avoid TOCTOU race on registration_number
            with transaction.atomic():
                existing = _scope_users_queryset(request).filter(registration_number=registration_number).first()
                if existing:
                    return JsonResponse(
                        {'success': False, 'error': 'A user with this registration number already exists'},
                        status=400,
                    )

                # Handle duplicate email: update existing rather than hard-fail
                if email:
                    existing_email_user = (
                        _scope_users_queryset(request)
                        .filter(email=email)
                        .exclude(registration_number=registration_number)
                        .first()
                    )
                    if existing_email_user:
                        existing_email_user.full_name = full_name
                        existing_email_user.registration_number = registration_number
                        existing_email_user.phone = body.get('phone', '').strip() or existing_email_user.phone
                        existing_email_user.role = body.get('role', 'member')
                        existing_custom = _parse_json_field(getattr(existing_email_user, 'custom_fields', {}), {})
                        existing_custom.update(_extract_user_custom_fields(body))
                        existing_email_user.custom_fields = existing_custom
                        existing_email_user.save()
                        if target_group:
                            _assign_user_to_group(request, existing_email_user, target_group)
                        _invalidate_api_cache(request, 'users', 'groups')
                        _publish_tenant_resource(request, 'members')
                        return JsonResponse(
                            {'success': True, 'message': 'User updated (duplicate email used)', 'data': _serialize_user(existing_email_user)},
                            status=200,
                        )

                user = User.objects.create(
                    full_name=full_name,
                    registration_number=registration_number,
                    email=email,
                    phone=body.get('phone', '').strip() or None,
                    role=body.get('role', 'member'),
                    group_name=body.get('group_name', '').strip() or None,
                    case_info=body.get('case_info', '').strip() or None,
                    custom_fields=_extract_user_custom_fields(body),
                    created_by=owner_id,
                )
                if target_group:
                    _assign_user_to_group(request, user, target_group)
            _invalidate_api_cache(request, 'users', 'groups')
            _publish_tenant_resource(request, 'members')
            return JsonResponse({
                'success': True,
                'message': 'User created successfully',
                'data': _serialize_user(user),
            }, status=201)
        except (DatabaseError, OperationalError, ProgrammingError) as error:
            return _user_schema_error_response(error)
        except Exception as e:
            logger.exception("api_users POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@require_http_methods(['GET', 'POST'])
def api_users_excel(request, *args, **kwargs):
    """Owner-only four-column workbook export/import and latest skipped report."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied
    if not request.session.session_key:
        request.session.save()
    tenant = getattr(request, 'tenant', None)
    scope_key = getattr(tenant, 'schema_name', 'public') or 'public'
    report_key = f'user-excel-skipped:{scope_key}:{_get_product_owner_id(request)}:{request.session.session_key}'

    if request.method == 'GET':
        if request.GET.get('report') == 'count':
            result = cache.get(report_key) or {'rows': [], 'count': 0}
            return JsonResponse({'success': True, 'count': result.get('count', 0)})
        if request.GET.get('report') == 'skipped':
            result = cache.get(report_key) or {'rows': []}
            return _user_excel_response(result['rows'], 'skipped_users.xlsx')
        users = list(_scope_users_queryset(request).filter(is_active=True).order_by('id'))
        user_ids = [user.id for user in users]
        group_ids = list(_scope_group_members_queryset(request).filter(
            user_id__in=user_ids, status='active'
        ).values_list('user_id', 'group_id'))
        groups_by_id = {group.id: group.group_name for group in _scope_groups_queryset(request).filter(
            id__in=[group_id for _user_id, group_id in group_ids]
        )}
        names_by_user = {}
        for user_id, group_id in group_ids:
            names_by_user.setdefault(user_id, []).append(groups_by_id[group_id])
        rows = [[user.full_name, user.registration_number, user.phone or '', ', '.join(names_by_user.get(user.id, []))]
                for user in users]
        return _user_excel_response(rows, 'users_export.xlsx')

    uploaded = request.FILES.get('file')
    if not uploaded or not uploaded.name.lower().endswith('.xlsx'):
        return JsonResponse({'success': False, 'error': 'Upload an .xlsx Excel file.'}, status=400)
    if uploaded.size > 10 * 1024 * 1024:
        return JsonResponse({'success': False, 'error': 'Excel file must be 10 MB or smaller.'}, status=400)
    try:
        from openpyxl import load_workbook
        workbook = load_workbook(uploaded, read_only=True, data_only=True)
        sheet = workbook.active
        header = tuple(str(value or '').strip() for value in next(sheet.iter_rows(min_row=1, max_row=1, values_only=True)))
        if header != EXCEL_USER_HEADERS:
            return JsonResponse({'success': False, 'error': 'Headers must be exactly: Full Name, Registration Number, Phone Number, Groups.'}, status=400)
        data_rows = sheet.iter_rows(min_row=2, values_only=True)
        skipped = []
        errors = []
        imported = 0
        processed = 0
        owner_id = _get_product_owner_id(request)
        for excel_row, values in enumerate(data_rows, start=2):
            original = list(values[:4]) + [''] * max(0, 4 - len(values))
            original = [value if value is not None else '' for value in original]
            full_name, registration_number, phone, group_cell = [str(value).strip() for value in original]
            if not any((full_name, registration_number, phone, group_cell)):
                continue
            processed += 1
            if not full_name or not registration_number:
                errors.append({'row': excel_row, 'error': 'Full Name and Registration Number are required.'})
                continue
            if len(full_name) > 255 or len(registration_number) > 100 or len(phone) > 50:
                errors.append({'row': excel_row, 'error': 'A value exceeds the allowed field length.'})
                continue
            if _scope_users_queryset(request).filter(registration_number=registration_number).exists():
                skipped.append(original)
                continue
            group_names = list(dict.fromkeys(name.strip() for name in group_cell.split(',') if name.strip()))
            if any(len(name) > 100 for name in group_names):
                errors.append({'row': excel_row, 'error': 'Group names must be 100 characters or fewer.'})
                continue
            try:
                with transaction.atomic():
                    groups_for_user = []
                    for name in group_names:
                        group, _created = _scope_groups_queryset(request).get_or_create(
                            group_name=name,
                            defaults={'created_by': owner_id, 'max_members': 50},
                        )
                        if group.assignment_mode == 'restrict':
                            count = _scope_group_members_queryset(request).filter(group_id=group.id, status='active').count()
                            if count >= group.max_members:
                                raise ValueError(f'Group "{name}" is full.')
                        groups_for_user.append(group)
                    user = User.objects.create(
                        full_name=full_name, registration_number=registration_number,
                        phone=phone or None, group_name=(groups_for_user[0].group_name if groups_for_user else None),
                        created_by=owner_id,
                    )
                    for group in groups_for_user:
                        UserGroupMember.objects.create(user_id=user.id, group_id=group.id, status='active')
                        group.current_members = _scope_group_members_queryset(request).filter(group_id=group.id, status='active').count()
                        group.save(update_fields=['current_members', 'updated_at'])
                imported += 1
            except (ValueError, IntegrityError) as error:
                if registration_number and _scope_users_queryset(request).filter(registration_number=registration_number).exists():
                    skipped.append(original)
                else:
                    errors.append({'row': excel_row, 'error': str(error) or 'Could not import this row.'})
        cache.set(report_key, {'rows': skipped, 'count': len(skipped)}, 7200)
        _invalidate_api_cache(request, 'users', 'groups')
        return JsonResponse({
            'success': True,
            'summary': {'total_rows_processed': processed, 'successfully_imported': imported,
                        'duplicates_skipped': len(skipped), 'validation_errors': len(errors)},
            'errors': errors,
        })
    except (ValueError, OSError, KeyError, StopIteration) as error:
        return JsonResponse({'success': False, 'error': f'Could not read Excel file: {error}'}, status=400)
    except Exception:
        logger.exception('Excel user import failed')
        return JsonResponse({'success': False, 'error': 'Could not process this Excel file.'}, status=400)


def api_public_members(request, *args, **kwargs):
    """Return the tenant's active member directory for the public groups page."""
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    def build_payload():
        users = (
            _scope_users_queryset(request)
            .filter(is_active=True)
            .only(
                'id', 'full_name', 'registration_number', 'phone',
                'group_name', 'case_info', 'status', 'custom_fields',
            )
            .order_by('id')
        )
        data = []
        for user in users:
            custom_fields = _parse_json_field(getattr(user, 'custom_fields', {}), {})
            data.append({
                **custom_fields,
                'id': user.id,
                'full_name': user.full_name or '',
                'registration_number': user.registration_number or '',
                'phone': user.phone or '',
                'group_name': user.group_name or '',
                'case_info': user.case_info or '',
                'status': user.status or 'active',
            })
        return {'success': True, 'data': data}

    return _cached_json_response(request, 'users', build_payload)


def api_user_detail(request, user_id, *args, **kwargs):
    """GET / PUT / DELETE a single user (owner only)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied
    try:
        user = _scope_users_queryset(request).get(id=user_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'User not found'}, status=404)

    if request.method == 'GET':
        try:
            return JsonResponse({
                'success': True,
                'data': {
                    **_serialize_user(user),
                    'last_login': user.last_login.isoformat() if user.last_login else None,
                },
            })
        except (DatabaseError, OperationalError, ProgrammingError) as error:
            return _user_schema_error_response(error)

    if request.method == 'PUT':
        try:
            try:
                body = json.loads(request.body)
            except json.JSONDecodeError:
                return JsonResponse({'success': False, 'error': 'Invalid JSON in request body'}, status=400)

            if 'full_name' in body:
                full_name = body['full_name'].strip()
                if not full_name:
                    return JsonResponse({'success': False, 'error': 'full_name cannot be empty'}, status=400)
                user.full_name = full_name

            if 'registration_number' in body:
                registration_number = body['registration_number'].strip()
                if not registration_number:
                    return JsonResponse({'success': False, 'error': 'registration_number cannot be empty'}, status=400)
                if _scope_users_queryset(request).filter(registration_number=registration_number).exclude(id=user_id).exists():
                    return JsonResponse({'success': False, 'error': 'A user with this registration number already exists'}, status=400)
                user.registration_number = registration_number

            if 'email' in body:
                email = body['email'].strip()
                if email and '@' not in email:
                    return JsonResponse({'success': False, 'error': 'Invalid email format'}, status=400)
                email = email or None
                if email and _scope_users_queryset(request).filter(email=email).exclude(id=user_id).exists():
                    return JsonResponse({'success': False, 'error': 'A user with this email already exists'}, status=400)
                user.email = email

            if 'phone' in body:
                user.phone = body['phone'].strip()
            if 'status' in body:
                user.status = body['status']
            if 'role' in body:
                user.role = body['role']
            requested_group_name = body.get('group_name') if 'group_name' in body else None
            if requested_group_name is not None:
                requested_group_name = str(requested_group_name).strip()
            target_group = None
            if requested_group_name:
                try:
                    target_group = _scope_groups_queryset(request).get(group_name=requested_group_name)
                except ObjectDoesNotExist:
                    return JsonResponse({'success': False, 'error': 'Group not found'}, status=400)
            if 'case_info' in body:
                setattr(user, 'case_info', body['case_info'])
            if 'is_verified' in body:
                user.is_verified = body['is_verified']

            custom_fields = _parse_json_field(getattr(user, 'custom_fields', {}), {})
            custom_fields.update(_extract_user_custom_fields(body))
            user.custom_fields = custom_fields
            user.save()

            if target_group:
                _assign_user_to_group(request, user, target_group)
            elif requested_group_name == '':
                _remove_user_from_groups(request, user)

            _invalidate_api_cache(request, 'users', 'groups')
            return JsonResponse({
                'success': True,
                'message': 'User updated successfully',
                'data': _serialize_user(user),
            })
        except (DatabaseError, OperationalError, ProgrammingError) as error:
            return _user_schema_error_response(error)
        except Exception as e:
            logger.exception("api_user_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        with transaction.atomic():
            _remove_user_from_groups(request, user)
            user.delete()
        _invalidate_api_cache(request, 'users', 'groups')
        return JsonResponse({'success': True, 'message': 'User deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Groups
# ---------------------------------------------------------------------------

def api_groups(request, *args, **kwargs):
    """GET: list active groups.  POST: create group (owner only)."""
    if request.method == 'GET':
        def build_payload():
            groups = (
                _scope_groups_queryset(request)
                .filter(is_active=True)
                .only(
                    'id',
                    'group_name',
                    'group_code',
                    'description',
                    'max_members',
                    'assignment_mode',
                    'current_members',
                    'is_flagged',
                    'leader_id',
                    'created_at',
                )
            )
            page, meta = _paginate_queryset(request, groups)
            page_groups = list(page)
            include_members = request.GET.get('include_members') in {'1', 'true', 'yes'}

            members_by_group = {}
            if include_members and page_groups:
                group_ids = [group.id for group in page_groups]
                active_memberships = (
                    _scope_group_members_queryset(request)
                    .filter(group_id__in=group_ids, status='active')
                    .order_by('group_id', 'joined_at')
                )
                for member in active_memberships:
                    members_by_group.setdefault(member.group_id, []).append({
                        'id': member.id,
                        'user_id': member.user_id,
                        'is_leader': member.is_leader,
                        'joined_at': member.joined_at.isoformat() if member.joined_at else None,
                    })

                groups_without_memberships = [
                    group for group in page_groups if not members_by_group.get(group.id)
                ]
                if groups_without_memberships:
                    names_to_ids = {group.group_name: group.id for group in groups_without_memberships}
                    groups_by_id = {group.id: group for group in groups_without_memberships}
                    legacy_users = (
                        _scope_users_queryset(request)
                        .filter(group_name__in=list(names_to_ids.keys()), is_active=True)
                        .only(
                            'id', 'full_name', 'registration_number', 'phone',
                            'group_name', 'case_info', 'status',
                        )
                        .order_by('group_name', 'id')
                    )
                    for user in legacy_users:
                        group_id = names_to_ids.get(user.group_name)
                        if group_id is None:
                            continue
                        group = groups_by_id.get(group_id)
                        members_by_group.setdefault(group_id, []).append({
                            'id': None,
                            'user_id': user.id,
                            'is_leader': bool(group and group.leader_id == user.id),
                            'joined_at': None,
                        })

                # The groups page is a public, tenant-scoped directory of
                # members assigned to a group. Keep unassigned users private,
                # but include the public contact/details needed by fellow
                # members. One bulk lookup prevents an N+1 query per member.
                member_ids = {
                    entry['user_id']
                    for entries in members_by_group.values()
                    for entry in entries
                }
                display_names = {
                    user.id: user
                    for user in _scope_users_queryset(request)
                    .filter(id__in=member_ids, is_active=True)
                    .only(
                        'id', 'full_name', 'registration_number', 'phone',
                        'group_name', 'case_info', 'status',
                    )
                }
                for entries in members_by_group.values():
                    for entry in entries:
                        user = display_names.get(entry['user_id'])
                        entry['display_name'] = getattr(user, 'full_name', None) or 'Member'
                        entry['full_name'] = entry['display_name']
                        entry['registration_number'] = getattr(user, 'registration_number', '') or ''
                        entry['phone'] = getattr(user, 'phone', '') or ''
                        entry['group_name'] = getattr(user, 'group_name', '') or ''
                        entry['case_info'] = getattr(user, 'case_info', '') or ''
                        entry['status'] = getattr(user, 'status', 'active') or 'active'

            data = [
                _serialize_group(
                    group,
                    members_by_group.get(group.id, []) if include_members else None,
                )
                for group in page_groups
            ]
            return {'success': True, 'data': data, 'meta': meta}

        return _cached_json_response(request, 'groups', build_payload)

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            group = UserGroup.objects.create(
                group_name=body.get('group_name', ''),
                group_code=body.get('group_code') or None,
                description=body.get('description', ''),
                max_members=body.get('max_members', 50),
                assignment_mode=body.get('assignment_mode') if body.get('assignment_mode') in {'normal', 'restrict'} else 'normal',
                created_by=_get_product_owner_id(request),
            )
            _invalidate_api_cache(request, 'groups')
            return JsonResponse({
                'success': True,
                'message': 'Group created successfully',
                'data': {'id': group.id, 'group_name': group.group_name},
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_groups POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_group_detail(request, group_id, *args, **kwargs):
    """GET / PUT / DELETE a single group."""
    try:
        group = _scope_groups_queryset(request).get(id=group_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Group not found'}, status=404)

    if request.method == 'GET':
        members_qs = _scope_group_members_queryset(request).filter(group_id=group_id, status='active')
        member_list = [{
            'id': m.id,
            'user_id': m.user_id,
            'is_leader': m.is_leader,
            'joined_at': m.joined_at.isoformat() if m.joined_at else None,
        } for m in members_qs]

        if not member_list:
            user_members = _scope_users_queryset(request).filter(group_name=group.group_name, is_active=True)
            member_list = [{
                'id': None,
                'user_id': u.id,
                'is_leader': (group.leader_id == u.id),
                'joined_at': None,
            } for u in user_members]

        return JsonResponse({
            'success': True,
            'data': _serialize_group(group, member_list),
        })

    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    if request.method == 'PUT':
        try:
            body = json.loads(request.body)
            old_group_name = group.group_name
            new_group_name = body.get('group_name', group.group_name)
            group.group_name = new_group_name
            group.description = body.get('description', group.description)
            if 'max_members' in body:
                group.max_members = body['max_members']
            if 'current_members' in body:
                group.current_members = body['current_members']
            if 'is_flagged' in body:
                group.is_flagged = bool(body['is_flagged'])
            if 'status' in body:
                group.is_active = body['status'] == 'active'
            if 'leader_id' in body:
                group.leader_id = body['leader_id']
            group.save()

            if old_group_name != new_group_name:
                _scope_users_queryset(request).filter(group_name=old_group_name, is_active=True).update(group_name=new_group_name)

            _invalidate_api_cache(request, 'groups', 'users')
            return JsonResponse({
                'success': True,
                'message': 'Group updated successfully',
                'data': {'id': group.id, 'group_name': group.group_name},
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_group_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        _scope_users_queryset(request).filter(group_name=group.group_name).update(group_name='')
        _scope_group_members_queryset(request).filter(group_id=group_id).delete()
        group.delete()
        _invalidate_api_cache(request, 'groups', 'users')
        return JsonResponse({'success': True, 'message': 'Group deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def _refresh_group_member_count(request, group_id):
    group = _scope_groups_queryset(request).get(id=group_id)
    group.current_members = _scope_group_members_queryset(request).filter(group_id=group_id, status='active').count()
    group.save(update_fields=['current_members', 'updated_at'])
    return group


def _assign_user_to_group(request, user, target_group):
    """Make membership rows and User.group_name describe one current group."""
    memberships = _scope_group_members_queryset(request).filter(user_id=user.id)
    old_group_ids = list(memberships.filter(status='active').values_list('group_id', flat=True))

    _scope_groups_queryset(request).filter(leader_id=user.id).exclude(id=target_group.id).update(leader_id=None)
    memberships.exclude(group_id=target_group.id).delete()

    member, _created = UserGroupMember.objects.get_or_create(
        user_id=user.id,
        group_id=target_group.id,
        defaults={'is_leader': False, 'status': 'active'},
    )
    if member.status != 'active' or member.is_leader:
        member.status = 'active'
        member.is_leader = False
        member.save(update_fields=['status', 'is_leader'])

    if user.group_name != target_group.group_name:
        user.group_name = target_group.group_name
        user.save(update_fields=['group_name', 'updated_at'])

    for group_id in set(old_group_ids + [target_group.id]):
        if _scope_groups_queryset(request).filter(id=group_id).exists():
            _refresh_group_member_count(request, group_id)
    return member


def _add_user_to_group(request, user, target_group):
    """Add a membership without changing any of the user's other groups."""
    member = _scope_group_members_queryset(request).filter(
        user_id=user.id, group_id=target_group.id
    ).first()
    if member:
        if member.status != 'active':
            member.status = 'active'
            member.save(update_fields=['status'])
    else:
        member = UserGroupMember.objects.create(
            user_id=user.id, group_id=target_group.id, is_leader=False, status='active'
        )
    if not user.group_name:
        user.group_name = target_group.group_name
        user.save(update_fields=['group_name', 'updated_at'])
    _refresh_group_member_count(request, target_group.id)
    return member


def _remove_user_from_groups(request, user):
    """Remove all group links for a user and keep denormalized state in sync."""
    memberships = _scope_group_members_queryset(request).filter(user_id=user.id)
    group_ids = list(memberships.filter(status='active').values_list('group_id', flat=True))
    memberships.delete()
    _scope_groups_queryset(request).filter(leader_id=user.id).update(leader_id=None)
    if user.group_name:
        user.group_name = ''
        user.save(update_fields=['group_name', 'updated_at'])
    for group_id in set(group_ids):
        if _scope_groups_queryset(request).filter(id=group_id).exists():
            _refresh_group_member_count(request, group_id)


def api_group_move_member(request, *args, **kwargs):
    """Move one member to another group in a single owner-only transaction."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    user_id = body.get('user_id')
    target_group_id = body.get('target_group_id') or body.get('group_id')

    if not user_id or not target_group_id:
        return JsonResponse({'success': False, 'error': 'user_id and target_group_id are required'}, status=400)

    try:
        user_id = int(user_id)
        target_group_id = int(target_group_id)
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid user_id or target_group_id'}, status=400)

    try:
        with transaction.atomic():
            user = _scope_users_queryset(request).select_for_update().get(id=user_id)
            target_group = _scope_groups_queryset(request).select_for_update().get(id=target_group_id)

            target_members = _scope_group_members_queryset(request).filter(group_id=target_group_id, status='active')
            already_in_target = target_members.filter(user_id=user_id).exists()
            if (not already_in_target and target_group.assignment_mode == 'restrict'
                    and target_group.max_members and target_members.count() >= target_group.max_members):
                return JsonResponse({'success': False, 'error': 'Target group is full'}, status=400)

            _assign_user_to_group(request, user, target_group)

        _invalidate_api_cache(request, 'groups', 'users')
        return JsonResponse({
            'success': True,
            'message': 'Member moved successfully',
            'data': {
                'user': _serialize_user(user),
                'group': _serialize_group(_scope_groups_queryset(request).get(id=target_group_id)),
            },
        })
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'User or target group not found'}, status=404)
    except Exception as e:
        logger.exception("api_group_move_member error")
        return _unexpected_api_error()


def api_groups_reformat(request, *args, **kwargs):
    """Rebuild this owner's groups from a requested size and fill members into them."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    try:
        group_size = int(body.get('group_size') or body.get('size') or 0)
    except (TypeError, ValueError):
        group_size = 0

    if group_size < 1 or group_size > 500:
        return JsonResponse({'success': False, 'error': 'Group size must be between 1 and 500'}, status=400)

    order_type = body.get('order_type') if body.get('order_type') in {'alphabetical', 'numerical', 'mixed'} else 'alphabetical'
    assignment_mode = body.get('assign_mode') if body.get('assign_mode') in {'normal', 'restrict'} else 'normal'

    def group_name_for(index):
        if order_type == 'numerical':
            return f'Group {index + 1}'
        if order_type == 'mixed':
            letters = ''
            number = (index // 100) + 1
            while number:
                number, remainder = divmod(number - 1, 26)
                letters = chr(65 + remainder) + letters
            return f'{letters}{(index % 100) + 1}'
        name = ''
        n = index + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            name = chr(65 + rem) + name
        return name

    try:
        with transaction.atomic():
            users = list(_scope_users_queryset(request).filter(is_active=True).order_by('created_at', 'id'))
            _scope_group_members_queryset(request).delete()
            _scope_groups_queryset(request).delete()
            _scope_users_queryset(request).filter(is_active=True).update(group_name='')

            owner_id = _get_product_owner_id(request)
            group_count = (len(users) + group_size - 1) // group_size if users else 0
            created_groups = []
            for index in range(group_count):
                created_groups.append(UserGroup.objects.create(
                    group_name=group_name_for(index),
                    max_members=group_size,
                    assignment_mode=assignment_mode,
                    current_members=0,
                    created_by=owner_id,
                ))

            for index, user in enumerate(users):
                group = created_groups[index // group_size]
                UserGroupMember.objects.create(
                    user_id=user.id,
                    group_id=group.id,
                    is_leader=False,
                    status='active',
                )
                user.group_name = group.group_name
                user.save(update_fields=['group_name', 'updated_at'])

            for group in created_groups:
                group.current_members = _scope_group_members_queryset(request).filter(group_id=group.id, status='active').count()
                group.save(update_fields=['current_members', 'updated_at'])

        _invalidate_api_cache(request, 'groups', 'users')
        return JsonResponse({
            'success': True,
            'message': 'Groups reformatted successfully',
            'data': {
                'group_size': group_size,
                'group_count': group_count,
                'member_count': len(users),
            },
        })
    except Exception as e:
        logger.exception("api_groups_reformat error")
        return _unexpected_api_error()


def api_group_members(request, *args, **kwargs):
    """GET: list members.  POST: add member (owner only)."""
    if request.method == 'GET':
        members = _scope_group_members_queryset(request)

        group_id = request.GET.get('group_id')
        user_id = request.GET.get('user_id')
        status = request.GET.get('status')

        if group_id is not None:
            try:
                members = members.filter(group_id=int(group_id))
            except ValueError:
                return JsonResponse({'success': False, 'error': 'Invalid group_id'}, status=400)

        if user_id is not None:
            try:
                members = members.filter(user_id=int(user_id))
            except ValueError:
                return JsonResponse({'success': False, 'error': 'Invalid user_id'}, status=400)

        members = members.filter(status=status) if status is not None else members.filter(status='active')

        page, meta = _paginate_queryset(request, members)
        data = [{
            'id': m.id,
            'user_id': m.user_id,
            'group_id': m.group_id,
            'is_leader': m.is_leader,
            'status': m.status,
            'joined_at': m.joined_at.isoformat() if m.joined_at else None,
        } for m in page]
        return JsonResponse({'success': True, 'data': data, 'meta': meta})

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            user_id = body.get('user_id')
            group_id = body.get('group_id')
            is_leader = body.get('is_leader', False)
            status = body.get('status', 'active')

            if not user_id or not group_id:
                return JsonResponse({'success': False, 'error': 'user_id and group_id are required'}, status=400)

            try:
                user = _scope_users_queryset(request).get(id=user_id)
            except ObjectDoesNotExist:
                return JsonResponse({'success': False, 'error': 'User not found'}, status=404)

            try:
                group = _scope_groups_queryset(request).get(id=group_id)
            except ObjectDoesNotExist:
                return JsonResponse({'success': False, 'error': 'Group not found'}, status=404)

            if status != 'active':
                return JsonResponse({'success': False, 'error': 'New memberships must be active'}, status=400)

            with transaction.atomic():
                group = _scope_groups_queryset(request).select_for_update().get(id=group_id)
                if _scope_group_members_queryset(request).filter(user_id=user_id, group_id=group_id, status='active').exists():
                    return JsonResponse({'success': False, 'error': 'User is already a member of this group'}, status=400)
                if group.assignment_mode == 'restrict':
                    current_count = _scope_group_members_queryset(request).filter(group_id=group_id, status='active').count()
                    if current_count >= group.max_members:
                        return JsonResponse({'success': False, 'error': 'Target group is full'}, status=400)
                member = _add_user_to_group(request, user, group)
                if is_leader:
                    _scope_groups_queryset(request).filter(id=group_id).update(leader_id=user_id)
                    member.is_leader = True
                    member.save(update_fields=['is_leader'])
            _invalidate_api_cache(request, 'groups', 'users')

            return JsonResponse({
                'success': True,
                'message': 'Member added to group successfully',
                'data': {
                    'id': member.id,
                    'user_id': member.user_id,
                    'group_id': member.group_id,
                    'is_leader': member.is_leader,
                    'status': member.status,
                },
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_group_members POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_group_member_detail(request, member_id, *args, **kwargs):
    """GET / PUT / DELETE a single group member (owner only)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied
    try:
        member = _scope_group_members_queryset(request).get(id=member_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Member not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'data': {
                'id': member.id,
                'user_id': member.user_id,
                'group_id': member.group_id,
                'is_leader': member.is_leader,
                'status': member.status,
                'joined_at': member.joined_at.isoformat() if member.joined_at else None,
            },
        })

    if request.method == 'PUT':
        try:
            body = json.loads(request.body)
            if 'is_leader' in body:
                member.is_leader = body['is_leader']
            if 'status' in body:
                member.status = body['status']
            member.save()

            group = _scope_groups_queryset(request).get(id=member.group_id)
            group.current_members = _scope_group_members_queryset(request).filter(group_id=member.group_id, status='active').count()
            group.save()
            if member.status != 'active':
                user = _scope_users_queryset(request).filter(id=member.user_id).first()
                if user and user.group_name == group.group_name:
                    _remove_user_from_groups(request, user)
            _invalidate_api_cache(request, 'groups', 'users')

            return JsonResponse({
                'success': True,
                'message': 'Member updated successfully',
                'data': {
                    'id': member.id,
                    'user_id': member.user_id,
                    'group_id': member.group_id,
                    'is_leader': member.is_leader,
                    'status': member.status,
                },
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_group_member_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        try:
            group_id = member.group_id
            user_id = member.user_id
            member.delete()
            group = _scope_groups_queryset(request).get(id=group_id)
            group.current_members = _scope_group_members_queryset(request).filter(group_id=group_id, status='active').count()
            group.save()
            user = _scope_users_queryset(request).filter(id=user_id).first()
            if user and user.group_name == group.group_name:
                _remove_user_from_groups(request, user)
            _invalidate_api_cache(request, 'groups', 'users')
            return JsonResponse({'success': True, 'message': 'Member removed from group successfully'})
        except Exception as e:
            logger.exception("api_group_member_detail DELETE error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — System Settings: signup control
# ---------------------------------------------------------------------------

def api_signup_setting(request, *args, **kwargs):
    """GET / PUT the signup_allowed system setting."""
    SIGNUP_SETTING_KEY = 'signup_allowed'

    if request.method == 'GET':
        try:
            def build_payload():
                setting = _scope_system_settings_queryset(request).filter(
                    setting_key=SIGNUP_SETTING_KEY,
                ).order_by('-updated_at', '-pk').first()
                if setting is None:
                    setting = SystemSetting.objects.create(
                        setting_key=SIGNUP_SETTING_KEY,
                        setting_value='true',
                        setting_type='boolean',
                        description='Controls whether new members can sign up',
                        created_by=_get_product_owner_id(request),
                    )
                signup_allowed = setting.setting_value == 'true'
                return {
                    'success': True,
                    'data': {'signup_allowed': signup_allowed, 'setting_key': SIGNUP_SETTING_KEY},
                }

            return _cached_json_response(request, 'signup_setting', build_payload)
        except Exception as e:
            logger.exception("api_signup_setting GET error")
            return _unexpected_api_error()

    if request.method == 'PUT':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            signup_allowed = body.get('signup_allowed', True)
            setting = _scope_system_settings_queryset(request).filter(
                setting_key=SIGNUP_SETTING_KEY,
            ).order_by('-updated_at', '-pk').first()
            setting_value = 'true' if signup_allowed else 'false'
            if setting is None:
                setting = SystemSetting.objects.create(
                    setting_key=SIGNUP_SETTING_KEY,
                    created_by=_get_product_owner_id(request),
                    setting_value=setting_value,
                    setting_type='boolean',
                    description='Controls whether new members can sign up',
                )
            else:
                setting.setting_value = setting_value
                setting.save()
            _invalidate_api_cache(request, 'signup_setting', 'system_settings')
            _publish_tenant_resource(request, 'signup-setting')
            return JsonResponse({
                'success': True,
                'message': 'Signup setting updated successfully',
                'data': {'signup_allowed': signup_allowed, 'setting_key': SIGNUP_SETTING_KEY},
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_signup_setting PUT error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# Landing floating cart button (public config + founder control)
# ---------------------------------------------------------------------------

LANDING_CART_BUTTON_SETTING_KEY = 'landing_floating_cart_button'
LANDING_CART_BUTTON_DEFAULT = {
    'enabled': False,
    'destination_url': '',
    'effects_enabled': True,
    'effects': {
        'floating_movement': True,
        'auto_colour': True,
        'luminous_ring': True,
        'hover_effects': True,
        'idle_animation': True,
    },
}
LANDING_CART_BUTTON_EFFECT_KEYS = (
    'floating_movement',
    'auto_colour',
    'luminous_ring',
    'hover_effects',
    'idle_animation',
)


def _default_landing_cart_button_config():
    return {
        'enabled': LANDING_CART_BUTTON_DEFAULT['enabled'],
        'destination_url': LANDING_CART_BUTTON_DEFAULT['destination_url'],
        'effects_enabled': LANDING_CART_BUTTON_DEFAULT['effects_enabled'],
        'effects': dict(LANDING_CART_BUTTON_DEFAULT['effects']),
    }


def _normalize_landing_cart_destination_url(raw_value):
    value = str(raw_value or '').strip()
    if not value:
        return '', None
    if any(ch.isspace() for ch in value) or any(ord(ch) < 32 for ch in value):
        return '', 'Destination URL must be a valid HTTPS URL.'
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(value)
    except ValueError:
        return '', 'Destination URL must be a valid HTTPS URL.'
    scheme = (parts.scheme or '').lower()
    if scheme != 'https':
        return '', 'Destination URL must start with https://.'
    if not parts.netloc or parts.username or parts.password:
        return '', 'Destination URL must be a valid HTTPS URL.'
    # Reject obviously unsafe/invalid host forms.
    try:
        hostname = (parts.hostname or '').strip().lower()
        parts.port  # Accessing port validates that any explicit port is numeric and in range.
    except ValueError:
        return '', 'Destination URL must be a valid HTTPS URL.'
    if not hostname or '..' in hostname:
        return '', 'Destination URL must be a valid HTTPS URL.'
    return value, None


def _coerce_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {'true', '1', 'yes', 'on'}:
            return True
        if lowered in {'false', '0', 'no', 'off', ''}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _normalize_landing_cart_button_config(raw_value):
    config = _default_landing_cart_button_config()
    if not isinstance(raw_value, dict):
        return config
    config['enabled'] = _coerce_bool(raw_value.get('enabled'), config['enabled'])
    destination_url, _error = _normalize_landing_cart_destination_url(raw_value.get('destination_url', ''))
    # Public/read normalization is forgiving: invalid stored URL is treated as empty.
    config['destination_url'] = destination_url
    config['effects_enabled'] = _coerce_bool(raw_value.get('effects_enabled'), config['effects_enabled'])
    raw_effects = raw_value.get('effects')
    if isinstance(raw_effects, dict):
        for key in LANDING_CART_BUTTON_EFFECT_KEYS:
            config['effects'][key] = _coerce_bool(raw_effects.get(key), config['effects'][key])
    # A button without a valid destination must never be exposed as enabled.
    if not config['destination_url']:
        config['enabled'] = False
    return config


def _load_landing_cart_button_config():
    try:
        with schema_context('public'):
            setting = SystemSetting.objects.filter(
                setting_key=LANDING_CART_BUTTON_SETTING_KEY,
                created_by__isnull=True,
            ).order_by('-updated_at', '-pk').first()
            if not setting or not setting.setting_value:
                return _default_landing_cart_button_config()
            try:
                raw = json.loads(setting.setting_value)
            except (TypeError, ValueError):
                return _default_landing_cart_button_config()
            return _normalize_landing_cart_button_config(raw)
    except Exception:
        logger.exception('Could not load landing cart button config.')
        return _default_landing_cart_button_config()


def _save_landing_cart_button_config(config, *, updated_by=None):
    payload = json.dumps(config, separators=(',', ':'), sort_keys=True)
    with schema_context('public'):
        setting = SystemSetting.objects.filter(
            setting_key=LANDING_CART_BUTTON_SETTING_KEY,
            created_by__isnull=True,
        ).order_by('-updated_at', '-pk').first()
        if setting is None:
            setting = SystemSetting.objects.create(
                setting_key=LANDING_CART_BUTTON_SETTING_KEY,
                setting_value=payload,
                setting_type='json',
                description='Landing page floating cart button configuration',
                created_by=None,
                updated_by=updated_by,
            )
        else:
            setting.setting_value = payload
            setting.setting_type = 'json'
            if not setting.description:
                setting.description = 'Landing page floating cart button configuration'
            setting.updated_by = updated_by
            setting.save(update_fields=['setting_value', 'setting_type', 'description', 'updated_by', 'updated_at'])
    return config


def _validate_landing_cart_button_payload(body):
    if not isinstance(body, dict):
        return None, 'Invalid JSON payload.'
    config = _default_landing_cart_button_config()
    config['enabled'] = _coerce_bool(body.get('enabled'), config['enabled'])
    destination_url, error = _normalize_landing_cart_destination_url(body.get('destination_url', ''))
    if error:
        return None, error
    config['destination_url'] = destination_url
    if config['enabled'] and not config['destination_url']:
        return None, 'A valid HTTPS destination URL is required when the button is enabled.'
    config['effects_enabled'] = _coerce_bool(body.get('effects_enabled'), config['effects_enabled'])
    raw_effects = body.get('effects')
    if raw_effects is None:
        raw_effects = {}
    if not isinstance(raw_effects, dict):
        return None, 'Effects settings must be an object.'
    for key in LANDING_CART_BUTTON_EFFECT_KEYS:
        config['effects'][key] = _coerce_bool(raw_effects.get(key), config['effects'][key])
    return config, None


@require_http_methods(['GET'])
def api_public_landing_cart_button(request, *args, **kwargs):
    """Public read-only landing cart button config. No secrets, no auth."""
    try:
        config = _load_landing_cart_button_config()
        canonical = json.dumps(config, separators=(',', ':'), sort_keys=True).encode('utf-8')
        etag = '"cart-' + sha256(canonical).hexdigest() + '"'
        if request.headers.get('If-None-Match') == etag:
            response = HttpResponseNotModified()
        else:
            response = JsonResponse({'success': True, 'data': config})
        response['ETag'] = etag
        response['Cache-Control'] = 'no-cache'
        return response
    except Exception:
        logger.exception('api_public_landing_cart_button error')
        return JsonResponse({'success': True, 'data': _default_landing_cart_button_config()})


@require_http_methods(['GET', 'PUT'])
def api_founder_landing_cart_button(request, *args, **kwargs):
    """Founder-only read/write for the landing cart button config."""
    if not is_public_founder_staff_request(request):
        return JsonResponse({'success': False, 'error': 'Founder access required'}, status=403)
    if request.method == 'GET':
        return JsonResponse({'success': True, 'data': _load_landing_cart_button_config()})

    try:
        body = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON payload'}, status=400)
    config, error = _validate_landing_cart_button_payload(body)
    if error:
        return JsonResponse({'success': False, 'error': error}, status=400)
    try:
        saved = _save_landing_cart_button_config(config, updated_by=getattr(request.user, 'id', None))
    except Exception:
        logger.exception('api_founder_landing_cart_button save error')
        return _unexpected_api_error()
    return JsonResponse({'success': True, 'data': saved, 'message': 'Landing cart button settings saved.'})


# ---------------------------------------------------------------------------
# API — System Settings: storage links
# ---------------------------------------------------------------------------

def api_system_settings(request, *args, **kwargs):
    """GET / PUT storage links and registration-mode settings."""
    STORAGE_NOTES_KEY = 'storage_notes_link'
    STORAGE_CALENDAR_KEY = 'storage_calendar_link'
    STORAGE_SUMMARY_KEY = 'storage_summary_link'
    REGISTRATION_MODE_KEY = 'registration_mode'
    REGISTRATION_LINK_KEY = 'registration_link'
    REGISTRATION_LINK_BEHAVIOR_KEY = 'registration_link_behavior'
    EXTERNAL_TABLE_MODE_KEY = 'external_table_mode'
    EXTERNAL_TABLE_NAME_KEY = 'external_table_name'
    EXTERNAL_TABLE_ID_KEY = 'external_table_id'
    EXTERNAL_SIGNUP_TARGET_ID_KEY = 'external_signup_target_id'
    EXTERNAL_SIGNUP_TARGET_NAME_KEY = 'external_signup_target_name'
    SLIDER_BACKGROUND_COLOR_KEY = 'slider_background_color'
    SLIDER_AUTO_ADVANCE_KEY = 'slider_auto_advance'
    allowed_keys = [
        STORAGE_NOTES_KEY, STORAGE_CALENDAR_KEY, STORAGE_SUMMARY_KEY,
        REGISTRATION_MODE_KEY, REGISTRATION_LINK_KEY, REGISTRATION_LINK_BEHAVIOR_KEY,
        EXTERNAL_TABLE_MODE_KEY, EXTERNAL_TABLE_NAME_KEY, EXTERNAL_TABLE_ID_KEY,
        EXTERNAL_SIGNUP_TARGET_ID_KEY, EXTERNAL_SIGNUP_TARGET_NAME_KEY,
        SLIDER_BACKGROUND_COLOR_KEY, SLIDER_AUTO_ADVANCE_KEY,
    ]

    def build_settings_payload():
        settings_map = {
            STORAGE_NOTES_KEY: '',
            STORAGE_CALENDAR_KEY: '',
            STORAGE_SUMMARY_KEY: '',
            REGISTRATION_MODE_KEY: 'default',
            REGISTRATION_LINK_KEY: _tenant_base_path(request) + '/groups/' if _tenant_base_path(request) else '/groups/',
            REGISTRATION_LINK_BEHAVIOR_KEY: 'redirect',
            EXTERNAL_TABLE_MODE_KEY: 'false',
            EXTERNAL_TABLE_NAME_KEY: '',
            EXTERNAL_TABLE_ID_KEY: '',
            EXTERNAL_SIGNUP_TARGET_ID_KEY: '',
            EXTERNAL_SIGNUP_TARGET_NAME_KEY: '',
            SLIDER_BACKGROUND_COLOR_KEY: '#0f1220',
            SLIDER_AUTO_ADVANCE_KEY: '6000',
        }
        for setting in _scope_system_settings_queryset(request).filter(setting_key__in=allowed_keys):
            settings_map[setting.setting_key] = setting.setting_value or ''
        return settings_map

    if request.method == 'GET':
        try:
            return _cached_json_response(
                request,
                'system_settings',
                lambda: {'success': True, 'data': build_settings_payload()},
            )
        except Exception as e:
            logger.exception("api_system_settings GET error")
            return _unexpected_api_error()

    if request.method == 'PUT':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON payload'}, status=400)

        owner_id = _get_product_owner_id(request)
        descriptions = {
            STORAGE_NOTES_KEY: 'External storage link for notes/past-files',
            STORAGE_CALENDAR_KEY: 'External storage link for calendar',
            STORAGE_SUMMARY_KEY: 'External storage link for UNI-COT.stf',
            REGISTRATION_MODE_KEY: 'Controls tenant registration mode (default, link, external_table)',
            REGISTRATION_LINK_KEY: 'External registration link for tenant sign-up',
            REGISTRATION_LINK_BEHAVIOR_KEY: 'Controls registration link behavior',
            EXTERNAL_TABLE_MODE_KEY: 'Controls whether external table signup mode is enabled',
            EXTERNAL_TABLE_NAME_KEY: 'Connected external signup table name',
            EXTERNAL_TABLE_ID_KEY: 'Connected external signup table id',
            EXTERNAL_SIGNUP_TARGET_ID_KEY: 'Preferred external signup target id',
            EXTERNAL_SIGNUP_TARGET_NAME_KEY: 'Preferred external signup target name',
            SLIDER_BACKGROUND_COLOR_KEY: 'Image slider background color',
            SLIDER_AUTO_ADVANCE_KEY: 'Image slider auto-advance interval in milliseconds',
        }

        for key in allowed_keys:
            if key not in body:
                continue
            value = str(body.get(key) or '').strip()
            setting, created = SystemSetting.objects.get_or_create(
                setting_key=key,
                created_by=owner_id,
                defaults={
                    'setting_value': value,
                    'setting_type': 'string',
                    'description': descriptions.get(key, ''),
                    'updated_by': owner_id,
                },
            )
            if not created:
                setting.setting_value = value
                setting.setting_type = 'string'
                setting.description = descriptions.get(key, setting.description)
                setting.updated_by = owner_id
                setting.save()

        _invalidate_api_cache(request, 'system_settings')
        return JsonResponse({
            'success': True,
            'message': 'Storage links updated successfully',
            'data': build_settings_payload(),
        })

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Registration Form Fields
# ---------------------------------------------------------------------------

def api_registration_fields(request, *args, **kwargs):
    """GET: list active fields.  POST: create field (owner only)."""
    if request.method == 'GET':
        def build_payload():
            owner_id = _get_product_owner_id(request)
            fields = RegistrationFormField.objects.filter(is_active=True)
            if owner_id is not None:
                fields = fields.filter(created_by=owner_id)
            fields = fields.order_by('display_order', 'id')
            data = [{
                'id': field.id,
                'name': field.field_name,
                'key': field.field_key or field.field_name,
                'type': field.field_type,
                'label': field.field_label,
                'placeholder': field.placeholder or '',
                'options': field.options or '',
                'required': 'yes' if field.is_required else 'no',
                'order': field.display_order,
            } for field in fields]
            return {'success': True, 'data': data}

        return _cached_json_response(request, 'registration_fields', build_payload)

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            field = RegistrationFormField.objects.create(
                field_name=body.get('name', ''),
                field_key=body.get('key', body.get('name', '').lower().replace(' ', '_')),
                field_type=body.get('type', 'text'),
                field_label=body.get('label', body.get('name', '')),
                placeholder=body.get('placeholder', ''),
                options=body.get('options', ''),
                is_required=body.get('required', 'no') == 'yes',
                display_order=body.get('order', 0),
                created_by=_get_product_owner_id(request),
            )
            _invalidate_api_cache(request, 'registration_fields')
            return JsonResponse({
                'success': True,
                'message': 'Field created successfully',
                'data': {
                    'id': field.id,
                    'name': field.field_name,
                    'key': field.field_key,
                    'type': field.field_type,
                    'label': field.field_label,
                    'required': 'yes' if field.is_required else 'no',
                },
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_registration_fields POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_registration_field_detail(request, field_id, *args, **kwargs):
    """GET / PUT / DELETE a single registration field (owner only)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied
    try:
        owner_id = _get_product_owner_id(request)
        field_qs = RegistrationFormField.objects.all()
        if owner_id is not None:
            field_qs = field_qs.filter(created_by=owner_id)
        field = field_qs.get(id=field_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Field not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'data': {
                'id': field.id,
                'name': field.field_name,
                'key': field.field_key,
                'type': field.field_type,
                'label': field.field_label,
                'placeholder': field.placeholder or '',
                'options': field.options or '',
                'required': 'yes' if field.is_required else 'no',
                'order': field.display_order,
                'is_active': field.is_active,
            },
        })

    if request.method == 'PUT':
        try:
            body = json.loads(request.body)
            field.field_name = body.get('name', field.field_name)
            field.field_key = body.get('key', field.field_key)
            field.field_type = body.get('type', field.field_type)
            field.field_label = body.get('label', field.field_label)
            field.placeholder = body.get('placeholder', field.placeholder)
            field.options = body.get('options', field.options)
            field.is_required = body.get('required', 'no') == 'yes'
            field.display_order = body.get('order', field.display_order)
            field.save()
            _invalidate_api_cache(request, 'registration_fields')
            return JsonResponse({
                'success': True,
                'message': 'Field updated successfully',
                'data': {
                    'id': field.id,
                    'name': field.field_name,
                    'key': field.field_key,
                    'type': field.field_type,
                    'label': field.field_label,
                },
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_registration_field_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        field.delete()
        _invalidate_api_cache(request, 'registration_fields')
        return JsonResponse({'success': True, 'message': 'Field deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Bulk user clear
# ---------------------------------------------------------------------------

def api_users_clear_all(request, *args, **kwargs):
    """POST: delete all scoped users (owner only)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    if request.method == 'POST':
        try:
            try:
                body = json.loads(request.body or b'{}')
            except json.JSONDecodeError:
                return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

            users = _scope_users_queryset(request)
            groups = _scope_groups_queryset(request)
            members = _scope_group_members_queryset(request)
            users_count = users.count()
            groups_count = groups.count() if body.get('include_groups') is True else 0

            with transaction.atomic():
                if body.get('include_groups') is True:
                    # These models use integer IDs rather than foreign keys, so
                    # explicitly remove tenant-scoped assignment rows as well.
                    # Raw deletes avoid loading every row into Django's collector;
                    # these models have no FK cascades or delete signal handlers.
                    members._raw_delete(members.db)
                    groups._raw_delete(groups.db)
                users._raw_delete(users.db)

            _invalidate_api_cache(request, 'users', 'groups')
            return JsonResponse({
                'success': True,
                'message': f'{users_count} users deleted successfully',
                'users_deleted': users_count,
                'groups_deleted': groups_count,
            })
        except Exception as e:
            logger.exception("api_users_clear_all POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — External Tables
# ---------------------------------------------------------------------------

def api_external_tables(request, *args, **kwargs):
    """GET: list tables.  POST: create table (owner only)."""
    if request.method == 'GET':
        def build_payload():
            tables = _scope_external_tables_queryset(request)
            page, meta = _paginate_queryset(request, tables)
            page_tables = list(page)
            data = [_serialize_external_table(table) for table in page_tables]

            return {'success': True, 'data': data, 'meta': meta}

        return _cached_json_response(request, 'external_tables', build_payload)

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            table_name = body.get('table_name', '')
            fields = body.get('fields', [])
            hidden_columns = _parse_json_field(body.get('hidden_columns', []), [])

            if not re.match(r'^[a-zA-Z0-9_]+$', table_name):
                return JsonResponse({
                    'success': False,
                    'error': 'Invalid table name. Only letters, numbers, and underscores allowed.',
                }, status=400)

            table = ExternalTable.objects.create(
                table_name=table_name,
                fields_schema=fields if isinstance(fields, list) else [],
                hidden_columns=hidden_columns if isinstance(hidden_columns, list) else [],
                created_by=_get_product_owner_id(request),
            )
            _invalidate_api_cache(request, 'external_tables')
            return JsonResponse({
                'success': True,
                'message': 'External table created successfully',
                'data': _serialize_external_table(table),
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_external_tables POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_external_table_detail(request, table_id, *args, **kwargs):
    """GET / PUT / PATCH / DELETE a single external table."""
    try:
        table = _scope_external_tables_queryset(request).get(id=table_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Table not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({'success': True, 'data': _serialize_external_table(table)})

    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    if request.method in ('PUT', 'PATCH'):
        try:
            body = json.loads(request.body)

            if 'table_name' in body:
                new_name = str(body.get('table_name', '')).strip()
                if not new_name:
                    return JsonResponse({'success': False, 'error': 'Table name cannot be empty'}, status=400)
                if _scope_external_tables_queryset(request).exclude(id=table.id).filter(table_name__iexact=new_name).exists():
                    return JsonResponse({'success': False, 'error': 'Another table with this name already exists'}, status=400)
                table.table_name = new_name

            if 'fields_schema' in body:
                fields_schema = body.get('fields_schema', [])
                if isinstance(fields_schema, list):
                    table.fields_schema = fields_schema
                elif isinstance(fields_schema, str):
                    try:
                        table.fields_schema = json.loads(fields_schema)
                    except json.JSONDecodeError:
                        table.fields_schema = []
                else:
                    table.fields_schema = []

            if 'hidden_columns' in body:
                hidden_columns = _parse_json_field(body.get('hidden_columns', []), [])
                table.hidden_columns = hidden_columns if isinstance(hidden_columns, list) else []

            if 'is_visible' in body:
                table.is_visible = bool(body.get('is_visible'))
            if 'is_active' in body:
                table.is_active = bool(body.get('is_active'))

            table.save()
            _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table.id}')
            return JsonResponse({
                'success': True,
                'message': 'External table updated successfully',
                'data': _serialize_external_table(table),
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.exception("api_external_table_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        table_id_for_cache = table.id
        table.delete()
        _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table_id_for_cache}')
        return JsonResponse({'success': True, 'message': 'External table deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_external_table_records(request, table_id, *args, **kwargs):
    """GET: list records.  POST: add record."""
    try:
        table = _scope_external_tables_queryset(request).get(id=table_id)
    except ObjectDoesNotExist:
        logger.warning("api_external_table_records: table %s not found", table_id)
        return JsonResponse({'success': False, 'error': 'Table not found'}, status=404)

    if request.method == 'GET':
        def build_payload():
            records = ExternalTableRecord.objects.filter(table=table)
            schema = table.get_fields_list() if hasattr(table, 'get_fields_list') else []
            page, meta = _paginate_queryset(request, records)
            normalized_records = []
            for record in page:
                serialized = _serialize_external_record(record)
                serialized['data'] = normalize_record(schema, serialized.get('data', {}))
                normalized_records.append(serialized)
            return {'success': True, 'data': normalized_records, 'meta': meta}

        return _cached_json_response(request, f'external_table_records:{table.id}', build_payload)

    if request.method == 'POST':
        denied = _ensure_owner_system_access(request)
        if denied:
            return denied
        try:
            body = json.loads(request.body)
            record_data = body.get('data', {})
            if not isinstance(record_data, dict):
                record_data = {}

            with transaction.atomic():
                record = ExternalTableRecord.objects.create(table=table, data=record_data)
                _increment_external_table_record_count(table)
            _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table.id}')
            return JsonResponse({
                'success': True,
                'message': 'Record added successfully',
                'data': _serialize_external_record(record),
            }, status=201)
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except IntegrityError:
            return JsonResponse({'success': False, 'error': 'A record for this registration number already exists'}, status=400)
        except Exception as e:
            logger.exception("api_external_table_records POST error")
            return _unexpected_api_error()

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def api_external_table_record_detail(request, table_id, record_id, *args, **kwargs):
    """GET / PUT / PATCH / DELETE a single external table record (owner only)."""
    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    try:
        table = _scope_external_tables_queryset(request).get(id=table_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Table not found'}, status=404)

    try:
        record = ExternalTableRecord.objects.get(id=record_id, table=table)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Record not found'}, status=404)

    if request.method == 'GET':
        return JsonResponse({'success': True, 'data': _serialize_external_record(record)})

    if request.method in ('PUT', 'PATCH'):
        try:
            body = json.loads(request.body)
            current_data = _serialize_external_record(record)['record_data']
            incoming_data = body.get('data')
            if isinstance(incoming_data, dict):
                current_data.update(incoming_data)

            for key in ('status', 'is_approved', 'is_rejected', 'notes'):
                if key in body:
                    current_data[key] = body.get(key)

            # Assign the dict directly — JSONField handles serialisation.
            record.data = current_data
            record.save()
            _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table.id}')
            return JsonResponse({
                'success': True,
                'message': 'Record updated successfully',
                'data': _serialize_external_record(record),
            })
        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
        except IntegrityError:
            return JsonResponse({'success': False, 'error': 'A record for this registration number already exists'}, status=400)
        except Exception as e:
            logger.exception("api_external_table_record_detail PUT error")
            return _unexpected_api_error()

    if request.method == 'DELETE':
        with transaction.atomic():
            record.delete()
            _decrement_external_table_record_count(table)
        _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table.id}')
        return JsonResponse({'success': True, 'message': 'Record deleted successfully'})

    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# API — Registration validation & external-table signup
# ---------------------------------------------------------------------------

def api_validate_registration(request, *args, **kwargs):
    """POST: validate a registration number against the User table."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    if _rate_limit(request, 'validate_registration', limit=20, window_seconds=300):
        return _rate_limited_json_response(
            'Too many validation attempts. Please wait and try again.', 300
        )

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    registration_number = body.get('registration_number', '').strip()
    if not registration_number:
        return JsonResponse({'success': False, 'error': 'Registration number is required'}, status=400)

    try:
        user = _scope_users_queryset(request).get(registration_number=registration_number)
        return JsonResponse({
            'success': True,
            'valid': True,
            'user': {
                'id': user.id,
                'full_name': user.full_name,
                'email': user.email,
                'registration_number': user.registration_number,
            },
        })
    except ObjectDoesNotExist:
        return JsonResponse({'success': True, 'valid': False, 'error': 'Registration number not found'})
    except Exception as e:
        logger.exception("api_validate_registration error")
        return _unexpected_api_error()


def api_external_table_signup(request, *args, **kwargs):
    """POST: submit a member signup record for an external table."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    if _rate_limit(request, 'external_table_signup', limit=10, window_seconds=300):
        return _rate_limited_json_response(
            'Too many signup attempts. Please wait and try again.', 300
        )

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    table_id = body.get('table_id')
    registration_number = body.get('registration_number', '').strip()
    name = body.get('name', '').strip()
    email = body.get('email', '').strip()
    phone = body.get('phone', '').strip()
    notes = body.get('notes', '').strip()
    extra_fields = body.get('fields', {})
    if not isinstance(extra_fields, dict):
        extra_fields = {}

    if not all([table_id, registration_number, name, email]):
        return JsonResponse({'success': False, 'error': 'All required fields must be provided'}, status=400)

    try:
        table = _scope_external_tables_queryset(request).get(id=table_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Table not found'}, status=404)

    try:
        user = _scope_users_queryset(request).get(registration_number=registration_number)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Invalid registration number'}, status=400)

    # Use the proper JSONField lookup — avoids false matches from substring search.
    if ExternalTableRecord.objects.filter(table=table, data__registration_number=registration_number).exists():
        return JsonResponse({'success': False, 'error': 'You have already applied for this table'}, status=400)

    record_data = {
        'full_name': name,
        'registration_number': registration_number,
        'email': email,
        'phone': phone,
        'notes': notes,
        'user_id': user.id,
        'status': 'pending',
        'submitted_at': datetime.now().isoformat(),
    }
    # Keep the public signup endpoint limited to table-defined fields. Core
    # identity fields above remain authoritative and cannot be overwritten.
    protected_fields = set(record_data)
    for key, value in extra_fields.items():
        key = str(key).strip()
        if key and key not in protected_fields and len(key) <= 100:
            record_data[key] = str(value or '').strip()

    try:
        with transaction.atomic():
            record = ExternalTableRecord.objects.create(table=table, data=record_data)
            _increment_external_table_record_count(table)
        _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table.id}')
        _publish_tenant_resource(request, 'table-records')
        return JsonResponse({
            'success': True,
            'message': 'Application submitted successfully',
            'data': {'id': record.id, 'status': 'pending'},
        }, status=201)
    except IntegrityError:
        # The JSON lookup above is only a friendly early response. This is the
        # authoritative outcome for two signups that race after that lookup.
        return JsonResponse({'success': False, 'error': 'You have already applied for this table'}, status=400)
    except Exception as e:
        logger.exception("api_external_table_signup error")
        return _unexpected_api_error()


def api_external_table_toggle_visibility(request, table_id, *args, **kwargs):
    """POST: toggle is_visible on an external table (owner only)."""
    try:
        table = _scope_external_tables_queryset(request).get(id=table_id)
    except ObjectDoesNotExist:
        return JsonResponse({'success': False, 'error': 'Table not found'}, status=404)

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    denied = _ensure_owner_system_access(request)
    if denied:
        return denied

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    is_visible = body.get('is_visible')
    if is_visible is None:
        return JsonResponse({'success': False, 'error': 'is_visible field is required'}, status=400)

    if isinstance(is_visible, str):
        table.is_visible = is_visible.lower() in ('true', '1', 'yes', 'on')
    else:
        table.is_visible = bool(is_visible)
    table.save()
    _invalidate_api_cache(request, 'external_tables', f'external_table_records:{table.id}')

    return JsonResponse({
        'success': True,
        'message': f'Table visibility {"enabled" if table.is_visible else "disabled"}',
        'data': {'id': table.id, 'is_visible': table.is_visible},
    })
