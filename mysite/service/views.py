"""
Service views updated for multi-tenant SaaS platform.
Includes tenant-aware views and API endpoints.
"""

import os
import json
import logging
import uuid
from functools import wraps
from time import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Avg, Count
from django.db import DatabaseError, OperationalError, ProgrammingError, transaction
from django.http import JsonResponse
from django.core.cache import cache
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django_tenants.utils import schema_context
from mysite.mysite.rate_limit import is_rate_limited
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from .models import OwnerUser, Member, Comment
from core.models import FounderTimetableSource, SystemSetting, TenantTimetableState, User as CoreUser, UserGroup, UserGroupMember
from core.permissions import is_public_founder_staff_request
from customers.models import CRTenant, TenantSubscription, create_owner_tenant, get_base_domain


logger = logging.getLogger(__name__)
WELCOME_PAGE_COMMENT_LIMIT = 5
OWNER_VAULT_NOTE_KEY = 'owner_file_manager_vault_note'


def _json_error(message, status=400, retry_after=None):
    response = JsonResponse({'error': message}, status=status)
    if retry_after is not None:
        response['Retry-After'] = str(retry_after)
    return response


def _owner_vault_payload(setting=None):
    return {
        'has_saved_note': bool(setting and (setting.setting_value or '').strip()),
        'updated_at': setting.updated_at.isoformat() if setting and setting.updated_at else None,
    }


def _build_access_domain(domain):
    if not domain:
        return None
    if settings.DEBUG and domain.endswith('.localhost') and ':' not in domain:
        return f'{domain}:8000'
    return domain


def _tenant_route_kwargs(request=None, tenant=None):
    tenant = tenant or getattr(request, 'tenant', None)

    if not tenant and request is not None:
        session_tenant_id = request.session.get('tenant_id')
        if session_tenant_id:
            tenant = getattr(request, 'tenant', None)

    if tenant and getattr(tenant, 'id', None) and getattr(tenant, 'subdomain', None) and getattr(tenant, 'tenant_key', None):
        return {
            'tenant_slug': tenant.subdomain,
            'tenant_id': tenant.id,
            'tenant_key': tenant.tenant_key,
        }
    return {}


def _tenant_url(view_name, request=None, tenant=None, **kwargs):
    route_kwargs = _tenant_route_kwargs(request=request, tenant=tenant)
    route_kwargs.update(kwargs)
    if route_kwargs:
        tenant_view_name = view_name.replace('service:', 'tenant_service:')
        return reverse(tenant_view_name, kwargs=route_kwargs)
    return reverse(view_name)


def _tenant_redirect(request, view_name, tenant=None, **kwargs):
    return redirect(_tenant_url(view_name, request=request, tenant=tenant, **kwargs))


def _tenant_base_path(request=None, tenant=None):
    route_kwargs = _tenant_route_kwargs(request=request, tenant=tenant)
    tenant = tenant or getattr(request, 'tenant', None)
    if tenant and getattr(tenant, 'schema_name', None) == 'public':
        return "/service"
    if route_kwargs:
        return f"/t/{route_kwargs['tenant_slug']}/{route_kwargs['tenant_id']}/{route_kwargs['tenant_key']}"
    return "/service"


def _get_owner_core_user(owner, reg_number):
    if not owner or not reg_number:
        return None
    return CoreUser.objects.filter(
        created_by=owner.id,
        registration_number=reg_number,
        is_active=True,
    ).first()


def _ensure_owner_core_user(owner, reg_number, full_name=None, email=None):
    reg_number = (reg_number or '').strip()
    if not owner or not reg_number:
        return None

    defaults = {
        'full_name': (full_name or reg_number).strip(),
        'created_by': owner.id,
        'is_active': True,
        'is_verified': True,
        'role': 'member',
    }
    if email:
        defaults['email'] = email.strip()

    core_user, created = CoreUser.objects.get_or_create(
        created_by=owner.id,
        registration_number=reg_number,
        defaults=defaults,
    )

    changed_fields = []
    if not core_user.is_active:
        core_user.is_active = True
        changed_fields.append('is_active')
    if not core_user.is_verified:
        core_user.is_verified = True
        changed_fields.append('is_verified')
    if core_user.role != 'member':
        core_user.role = 'member'
        changed_fields.append('role')
    if changed_fields and not created:
        core_user.save(update_fields=changed_fields)

    return core_user


def _ensure_tenant_owner_row(public_owner):
    """
    Tenant-local service tables have foreign keys to tenant-local owner_users.
    Keep the tenant row id aligned with the public owner id so existing session
    payloads and public tenant ownership checks keep working.
    """
    if not public_owner:
        return None

    local_owner = OwnerUser.objects.filter(id=public_owner.id).first()
    if local_owner:
        changed_fields = []
        for field in ('email', 'program_name', 'password', 'is_owner', 'is_active', 'phone_number'):
            public_value = getattr(public_owner, field)
            if getattr(local_owner, field) != public_value:
                setattr(local_owner, field, public_value)
                changed_fields.append(field)
        if changed_fields:
            changed_fields.append('updated_at')
            local_owner.save(update_fields=changed_fields)
        return local_owner

    return OwnerUser.objects.create(
        id=public_owner.id,
        email=public_owner.email,
        program_name=public_owner.program_name,
        phone_number=public_owner.phone_number,
        password=public_owner.password,
        is_owner=public_owner.is_owner,
        is_active=public_owner.is_active,
    )


def _parse_json_body(request):
    try:
        return json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return None


def _rate_limit(request, key, limit=5, window_seconds=60, account=""):
    return is_rate_limited(
        request, key, limit=limit, window_seconds=window_seconds, account=account
    )


def _build_owner_admin_session_payload(owner, tenant):
    return {
        'authenticated': True,
        'owner': {
            'id': owner.id,
            'email': owner.email,
            'program_name': owner.program_name,
        },
        'tenant': {
            'id': tenant.id,
            'name': tenant.name,
            'subdomain': tenant.subdomain,
            'tenant_key': tenant.tenant_key,
            'path_base': _tenant_base_path(tenant=tenant),
        }
    }


def _build_review_summary(comment_queryset):
    total_reviews = comment_queryset.count()
    average_rating = comment_queryset.aggregate(avg=Avg('rating'))['avg'] or 0
    rating_counts = {rating: 0 for rating in range(1, 6)}

    for item in comment_queryset.values('rating').annotate(total=Count('id')):
        rating_counts[item['rating']] = item['total']

    rating_bars = []
    for rating in range(5, 0, -1):
        total_for_rating = rating_counts[rating]
        percentage = round((total_for_rating / total_reviews) * 100, 1) if total_reviews else 0
        rating_bars.append({
            'rating': rating,
            'count': total_for_rating,
            'percentage': percentage,
        })

    star_states = []
    for index in range(5):
        remaining = average_rating - index
        if remaining >= 1:
            star_states.append('full')
        elif remaining >= 0.5:
            star_states.append('half')
        else:
            star_states.append('empty')

    return {
        'total_reviews': total_reviews,
        'average_rating': round(average_rating, 1),
        'average_rating_display': f"{average_rating:.1f}",
        'rating_bars': rating_bars,
        'star_states': star_states,
    }


def _cache_key_for_welcome(tenant, user):
    tenant_key = tenant.id if tenant else 'public'
    user_key = user.get('owner_id') if user and user.get('user_type') == 'owner' else 'guest'
    return f"welcome_page:{tenant_key}:{user_key}"


def _clear_welcome_cache(tenant, owner=None):
    if not tenant and not owner:
        return

    if not owner and tenant:
        owner = _get_tenant_owner(tenant)

    # Owner-specific cache entry for the tenant welcome page
    if owner:
        cache.delete(_cache_key_for_welcome(tenant, {'user_type': 'owner', 'owner_id': owner.id}))

    # Guest/anonymous welcome page cache key may also be stale
    cache.delete(_cache_key_for_welcome(tenant, {}))


def _cache_key_for_owner_dashboard(owner):
    return f"owner_dashboard:{owner.id}" if owner else 'owner_dashboard:public'


def _clear_owner_dashboard_cache(owner):
    if owner:
        cache.delete(_cache_key_for_owner_dashboard(owner))


def _cache_key_for_member_dashboard(member):
    return f"member_dashboard:{member.id}" if member else 'member_dashboard:public'


def _clear_member_dashboard_cache(member):
    if member:
        cache.delete(_cache_key_for_member_dashboard(member))


def _cache_key_for_system_demo(tenant):
    return f"system_demo:{tenant.id}" if tenant else 'system_demo:public'


def _clear_system_demo_cache(tenant):
    if tenant:
        cache.delete(_cache_key_for_system_demo(tenant))


def _get_tenant_owner(tenant):
    if not tenant:
        return None

    owner_id = getattr(tenant, 'owner_id', None)
    if not owner_id:
        return None

    with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
        return OwnerUser.objects.filter(id=owner_id, is_active=True).first()


def _get_owner_by_id(owner_id, include_inactive=False):
    if not owner_id:
        return None

    with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
        queryset = OwnerUser.objects.select_related('tenant').filter(id=owner_id)
        if not include_inactive:
            queryset = queryset.filter(is_active=True)
        return queryset.first()


def _get_owner_by_email(email, include_inactive=False):
    if not email:
        return None

    with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
        queryset = OwnerUser.objects.filter(email__iexact=email)
        if not include_inactive:
            queryset = queryset.filter(is_active=True)
        return queryset.first()


def _get_member_by_id(member_id):
    if not member_id:
        return None
    return Member.objects.filter(id=member_id).first()


def _get_owner_session_context(request):
    user = request.session.get('service_user') or {}
    if user.get('user_type') != 'owner':
        return None, None

    owner = _get_owner_by_id(user.get('owner_id'), include_inactive=True)
    if not owner:
        return None, None

    return owner, _ensure_tenant_owner_row(owner)


def _find_member_login_record(login_identifier, password, tenant=None):
    login_identifier = (login_identifier or '').strip()
    if not login_identifier or not password:
        return None

    if not tenant or getattr(tenant, 'schema_name', None) in {None, '', 'public'}:
        return None

    schema_name = tenant.schema_name
    with schema_context(schema_name):
        reg_number = login_identifier
        if '@' in login_identifier:
            core_user = CoreUser.objects.filter(
                email__iexact=login_identifier,
                is_active=True,
                is_verified=True,
                role='member',
            ).first()
            if not core_user:
                return None
            reg_number = core_user.registration_number

        member = Member.objects.filter(reg_number=reg_number, is_active=True).first()
        if not member or not check_password(password, member.password):
            return None

        owner = _get_owner_by_id(member.owner_id, include_inactive=True)
        if not owner or not _get_owner_core_user(owner, reg_number):
            return None

        return {
            'member_id': member.id,
            'reg_number': member.reg_number,
            'program_name': member.program_name,
            'owner_id': owner.id,
            'tenant': tenant,
        }

    return None


def _find_active_owner_for_program(program_name):
    program_name = (program_name or '').strip()
    if not program_name:
        return None

    with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
        return (
            OwnerUser.objects
            .select_related('tenant')
            .filter(program_name__iexact=program_name, is_active=True)
            .first()
        )


def _has_owner_admin_access(request, tenant):
    if not tenant or getattr(tenant, 'schema_name', None) in {None, '', 'public'}:
        return False

    user = request.session.get('service_user') or {}
    if user.get('user_type') != 'owner' or not getattr(tenant, 'is_active', False):
        return False
    try:
        owner_id = int(user.get('owner_id'))
    except (TypeError, ValueError):
        return False
    if getattr(tenant, 'owner_id', None) != owner_id:
        return False
    owner = _get_owner_by_id(owner_id)
    return bool(owner and owner.is_owner and owner.id == getattr(tenant, 'owner_id', None))


def service_login_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.session.get('service_user'):
            messages.error(request, 'Please log in to continue.')
            return _tenant_redirect(request, 'service:welcome')
        return view_func(request, *args, **kwargs)
    return wrapper


def service_role_required(required_role):
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            user = request.session.get('service_user')
            if not user or user.get('user_type') != required_role:
                messages.error(request, 'Access denied.')
                return _tenant_redirect(request, 'service:welcome')
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator


def _clear_service_session(request):
    for key in (
        'service_user',
        'tenant_id',
        'program_name',
        'tenant_subdomain',
        'tenant_key',
    ):
        request.session.pop(key, None)
    request.session.modified = True


def _kick_pending_tenant_provisioning(tenant):
    """Best-effort request kick; provisioning failures must not break login."""
    try:
        from customers.provisioning import ensure_tenant_job_and_schedule

        ensure_tenant_job_and_schedule(tenant.id)
    except Exception:
        logger.exception(
            "Could not schedule tenant provisioning from owner request tenant_id=%s schema=%s",
            tenant.id, getattr(tenant, 'schema_name', '(unknown)'),
        )


def _get_tenant_from_request(request):
    """Get tenant from request or session."""
    # Keep a concrete path tenant authoritative. Public-schema pages can still
    # belong to a logged-in owner whose active tenant is stored in the session.
    tenant = getattr(request, 'tenant', None)
    if tenant and getattr(tenant, 'schema_name', None) not in {None, '', 'public'}:
        return tenant
    tenant = None

    if not tenant and request.session.get('tenant_id'):
        try:
            tenant_id = int(request.session.get('tenant_id'))
            from customers.models import CRTenant

            tenant = CRTenant.objects.filter(
                id=tenant_id,
                is_active=True,
                provisioning_state=CRTenant.PROVISIONING_READY,
            ).first()
            session_user = request.session.get('service_user') or {}
            if tenant and session_user.get('user_type') == 'owner':
                try:
                    session_owner_id = int(session_user.get('owner_id'))
                except (TypeError, ValueError):
                    session_owner_id = None
                if session_owner_id != tenant.owner_id:
                    tenant = None
        except (TypeError, ValueError):
            tenant = None

    if not tenant and request.session.get('service_user'):
        user = request.session.get('service_user')
        if user.get('user_type') == 'owner':
            owner = _get_owner_by_id(user.get('owner_id'), include_inactive=True)
            if owner:
                tenant = getattr(owner, 'tenant', None)
                if tenant and getattr(tenant, 'provisioning_state', None) != CRTenant.PROVISIONING_READY:
                    tenant = None
        elif user.get('user_type') == 'member':
            member = _get_member_by_id(user.get('member_id'))
            if member:
                owner = _get_owner_by_id(member.owner_id, include_inactive=True)
                if owner:
                    tenant = getattr(owner, 'tenant', None)
                    if tenant and getattr(tenant, 'provisioning_state', None) != CRTenant.PROVISIONING_READY:
                        tenant = None

    return tenant


@ensure_csrf_cookie
def welcome(request, *args, **kwargs):
    """Welcome page - dynamic based on user type and tenant"""
    user = request.session.get('service_user')
    tenant = _get_tenant_from_request(request)

    # Public demo host must stay isolated from owner/member data
    if not tenant:
        user = None
    
    # Get program name from tenant or session
    if tenant:
        program_name = tenant.name
    else:
        program_name = request.session.get('program_name', 'Service Portal')
    
    comments = []
    member_count = 0
    comment_count = 0
    pending_comments = 0
    review_summary = {
        'total_reviews': 0,
        'average_rating': 0,
        'average_rating_display': '0.0',
        'rating_bars': [{'rating': r, 'count': 0, 'percentage': 0} for r in range(5, 0, -1)],
        'star_states': ['empty'] * 5,
    }

    owner = None
    if user:
        user_type = user.get('user_type')
        owner_id = user.get('owner_id')

        if user_type == 'owner':
            owner = _get_owner_by_id(owner_id, include_inactive=True)
            if owner:
                if tenant:
                    program_name = tenant.name
                else:
                    program_name = owner.program_name
                    tenant = getattr(owner, 'tenant', None)

        elif user_type == 'member':
            member = _get_member_by_id(user.get('member_id'))
            if member:
                program_name = member.program_name
                owner = _get_owner_by_id(member.owner_id, include_inactive=True)
                tenant = getattr(owner, 'tenant', None) if owner else tenant

    if not owner and tenant:
        owner = _get_tenant_owner(tenant)

    if owner:
        cached = cache.get(_cache_key_for_welcome(tenant, {'user_type': 'owner', 'owner_id': owner.id}))
        if cached is None:
            approved_comments_qs = Comment.objects.filter(owner=owner, status='approved').prefetch_related('replies', 'member').order_by('-created_at')
            comments = list(approved_comments_qs[:WELCOME_PAGE_COMMENT_LIMIT])
            review_summary = _build_review_summary(approved_comments_qs)
            comment_count = Comment.objects.filter(owner=owner).count()
            pending_comments = Comment.objects.filter(owner=owner, status='pending').count()
            member_count = Member.objects.filter(owner=owner).count()
            cached = {
                'comments': comments,
                'review_summary': review_summary,
                'comment_count': comment_count,
                'pending_comments': pending_comments,
                'member_count': member_count,
            }
            cache.set(_cache_key_for_welcome(tenant, {'user_type': 'owner', 'owner_id': owner.id}), cached, int(os.getenv('DJANGO_CACHE_TIMEOUT', '300')))
        else:
            comments = cached['comments']
            review_summary = cached['review_summary']
            comment_count = cached['comment_count']
            pending_comments = cached['pending_comments']
            member_count = cached['member_count']

    return render(request, 'index.html', {
        'program_name': program_name,
        'user': user,
        'comments': comments,
        'member_count': member_count,
        'comment_count': comment_count,
        'pending_comments': pending_comments,
        'review_summary': review_summary,
        'tenant': tenant,
        'tenant_base_path': _tenant_base_path(request=request, tenant=tenant),
    })


@ensure_csrf_cookie
def service_welcome(request, *args, **kwargs):
    """
    Dedicated service welcome page with full tenant integration.
    This is the SaaS entry point for the welcome01.html integration.
    """
    user = request.session.get('service_user')
    tenant = _get_tenant_from_request(request)

    # Public demo host must stay isolated from owner/member data
    if not tenant:
        user = None
    
    context = {
        'user': user,
        'tenant': tenant,
    }
    
    if user and user.get('user_type') == 'owner':
        owner = _get_owner_by_id(user['owner_id'], include_inactive=True)
        if owner:
            tenant = getattr(owner, 'tenant', None)
            
            context.update({
                'owner': owner,
                'tenant': tenant,
                'program_name': tenant.name if tenant else owner.program_name,
                'domain_url': tenant.primary_domain_url if tenant else None,
                'paid_until': tenant.paid_until if tenant else None,
                'days_remaining': tenant.days_remaining if tenant else 0,
                'is_subscription_active': tenant.is_subscription_active if tenant else False,
                'member_count': Member.objects.filter(owner=owner).count(),
                'comment_count': Comment.objects.filter(owner=owner).count(),
            })
    elif user and user.get('user_type') == 'member':
        member = _get_member_by_id(user['member_id'])
        if member:
            context.update({
                'member': member,
                'program_name': member.program_name,
            })
    
    # Get comments based on tenant
    owner = _get_tenant_owner(tenant)
    if tenant and owner:
        approved_comments = Comment.objects.filter(
            owner=owner,
            status='approved'
        ).prefetch_related('replies', 'member')
        comments = approved_comments[:WELCOME_PAGE_COMMENT_LIMIT]
    else:
        approved_comments = Comment.objects.none()
        comments = []
    
    context['comments'] = comments
    context['review_summary'] = _build_review_summary(approved_comments)
    context['tenant_base_path'] = _tenant_base_path(request=request, tenant=tenant)
    
    return render(request, 'service/welcome.html', context)


@ensure_csrf_cookie
def system_demo(request, *args, **kwargs):
    """Serve the actual product shell; data isolation is handled by tenant-scoped APIs."""
    tenant = _get_tenant_from_request(request)
    tenant_owner = _get_tenant_owner(tenant) if tenant and getattr(tenant, 'schema_name', None) != 'public' else None
    system_program_name = (
        tenant_owner.program_name
        if tenant_owner
        else (tenant.name if tenant and getattr(tenant, 'name', None) else 'UNI-COT')
    )
    tenant_requires_owner_admin_gate = bool(
        tenant and getattr(tenant, 'schema_name', None) not in {None, '', 'public'}
    )
    owner_admin_authenticated = _has_owner_admin_access(request, tenant) if tenant_requires_owner_admin_gate else False
    is_real_timetable_tenant = tenant_requires_owner_admin_gate
    demo_timetable = not is_real_timetable_tenant
    # The integrated timetable loads owner setup status from its existing state API
    # after the owner gate succeeds; avoid adding schema-switch queries to this shell view.
    owner_timetable_setup_mode = False
    analytics = {
        'plan': 'basic',
        'package_label': 'Basic',
        'days_remaining': 0,
        'subscription_active': False,
        'payment_status': 'Unavailable',
        'progress_percent': 0,
        'is_trial': False,
        'alert_message': '',
        'whatsapp_group_url': (os.getenv('OWNER_WHATSAPP_GROUP_URL') or '').strip(),
    }

    if tenant and getattr(tenant, 'schema_name', None) != 'public':
        latest_subscription = tenant.subscriptions.filter(is_active=True).order_by('-created_at').first()
        plan = latest_subscription.plan if latest_subscription else ('trial' if tenant.is_trial else 'basic')
        package_label = plan.replace('_', ' ').title()
        days_remaining = tenant.days_remaining
        subscription_active = tenant.is_subscription_active
        is_trial = bool(tenant.is_trial or plan == TenantSubscription.STATUS_TRIAL)
        payment_status = 'Trial Active' if is_trial and subscription_active else ('Active' if subscription_active else 'Expired')

        progress_percent = 0
        if tenant.subscription_start and tenant.paid_until:
            total_days = max((tenant.paid_until - tenant.subscription_start).days, 1)
            elapsed_days = max((timezone.now().date() - tenant.subscription_start).days, 0)
            progress_percent = max(0, min(100, round((elapsed_days / total_days) * 100)))
        elif subscription_active:
            progress_percent = 100

        alert_message = ''
        if not subscription_active:
            alert_message = 'Your access time is out. Join the WhatsApp group or contact founder support to renew your package.'
        elif days_remaining <= 3:
            alert_message = f'Your package expires soon. Only {days_remaining} day{"s" if days_remaining != 1 else ""} remaining.'

        analytics.update({
            'plan': plan,
            'package_label': package_label,
            'days_remaining': days_remaining,
            'subscription_active': subscription_active,
            'payment_status': payment_status,
            'progress_percent': progress_percent,
            'is_trial': is_trial,
            'alert_message': alert_message,
        })

    return render(request, 'system_index.html', {
        'tenant': tenant,
        'is_tenant_system': bool(tenant and getattr(tenant, 'schema_name', None) not in {None, '', 'public'}),
        'tenant_base_path': _tenant_base_path(request=request, tenant=tenant),
        'system_program_name': system_program_name,
        'owner_analytics': analytics,
        'tenant_requires_owner_admin_gate': tenant_requires_owner_admin_gate,
        'owner_admin_authenticated': owner_admin_authenticated,
        'is_real_timetable_tenant': is_real_timetable_tenant,
        'demo_timetable': demo_timetable,
        'can_manage_timetable': owner_admin_authenticated or (
            demo_timetable and is_public_founder_staff_request(request)
        ),
        'owner_timetable_setup_mode': owner_timetable_setup_mode,
        'integrated_timetable': True,
    })


def login_view(request, *args, **kwargs):
    """Login view - handles both owner and member login"""
    if request.method == 'POST':
        login_identifier = request.POST.get('login_identifier', '').strip()
        password = request.POST.get('password', '')
        if _rate_limit(request, 'login', limit=5, window_seconds=60, account=login_identifier):
            messages.error(request, 'Too many login attempts. Please wait a minute and try again.')
            return _tenant_redirect(request, 'service:welcome')
        
        if '@' in login_identifier:
            # Owner login - allow from any domain/device
            owner = _get_owner_by_email(login_identifier)
            if owner and check_password(password, owner.password):
                # Clear session and start fresh
                request.session.flush()
                request.session.cycle_key()
                
                # Set owner session data
                request.session['service_user'] = {
                    'user_type': 'owner',
                    'owner_id': owner.id,
                    'email': owner.email,
                    'program_name': owner.program_name,
                }
                request.session['program_name'] = owner.program_name
                
                # Link owner's tenant to session (if they have one)
                owner_tenant = getattr(owner, 'tenant', None)
                if owner_tenant and getattr(owner_tenant, 'provisioning_state', None) != CRTenant.PROVISIONING_READY:
                    _kick_pending_tenant_provisioning(owner_tenant)
                    _clear_service_session(request)
                    messages.error(request, 'Your tenant workspace is still being set up. Please try again in a moment.')
                    return _tenant_redirect(request, 'service:welcome')
                if owner_tenant:
                    request.session['tenant_id'] = owner_tenant.id
                    request.session['tenant_subdomain'] = owner_tenant.subdomain
                    request.session['tenant_key'] = owner_tenant.tenant_key

                # Mark session as successfully authenticated
                request.session.modified = True
                request.session.set_expiry(60 * 60 * 24 * 7)  # 1 week

                messages.success(request, f'Welcome back, {owner.email}!')
                return _tenant_redirect(request, 'service:owner_dashboard', tenant=owner_tenant)

            member_record = _find_member_login_record(login_identifier, password, tenant=_get_tenant_from_request(request))
            if member_record:
                member_tenant = member_record['tenant']
                request.session.flush()
                request.session.cycle_key()
                request.session['service_user'] = {
                    'user_type': 'member',
                    'member_id': member_record['member_id'],
                    'reg_number': member_record['reg_number'],
                    'program_name': member_record['program_name'],
                    'owner_id': member_record['owner_id'],
                }
                request.session['program_name'] = member_record['program_name']
                if member_tenant:
                    request.session['tenant_id'] = member_tenant.id
                    request.session['tenant_subdomain'] = member_tenant.subdomain
                    request.session['tenant_key'] = member_tenant.tenant_key
                request.session.modified = True
                request.session.set_expiry(60 * 60 * 24 * 7)
                messages.success(request, f'Welcome back, {member_record["reg_number"]}!')
                return _tenant_redirect(request, 'service:member_dashboard', tenant=member_tenant)
            
            # Founder login - allow Django admin/staff users into the founder dashboard
            founder = get_user_model().objects.filter(email__iexact=login_identifier, is_active=True).first()
            if founder and founder.is_staff and founder.check_password(password):
                request.session.flush()
                auth_login(request, founder)
                messages.success(request, 'Founder access granted.')
                return redirect('founder_saas_system_control')

            messages.error(request, 'Invalid email or password.')
        else:
            # Member authentication is tenant-scoped. Public requests must first
            # use the tenant workspace URL; never scan tenant schemas here.
            tenant = _get_tenant_from_request(request)
            reg_number = login_identifier
            member_record = _find_member_login_record(reg_number, password, tenant=tenant)

            if member_record:
                member_tenant = member_record['tenant']

                # Clear session and start fresh
                request.session.flush()
                request.session.cycle_key()

                # Set member session data
                request.session['service_user'] = {
                    'user_type': 'member',
                    'member_id': member_record['member_id'],
                    'reg_number': member_record['reg_number'],
                    'program_name': member_record['program_name'],
                    'owner_id': member_record['owner_id'],
                }
                request.session['program_name'] = member_record['program_name']

                # Attach member's tenant to session if available so dashboard
                # routing works regardless of the device used to sign up.
                if member_tenant:
                    request.session['tenant_id'] = member_tenant.id
                    request.session['tenant_subdomain'] = member_tenant.subdomain
                    request.session['tenant_key'] = member_tenant.tenant_key

                # Mark session as successfully authenticated
                request.session.modified = True
                request.session.set_expiry(60 * 60 * 24 * 7)  # 1 week

                messages.success(request, f'Welcome back, {member_record["reg_number"]}!')
                return _tenant_redirect(request, 'service:member_dashboard', tenant=member_tenant)
            else:
                if not tenant or getattr(tenant, 'schema_name', None) in {None, '', 'public'}:
                    messages.error(request, 'Please log in from your owner domain.')
                else:
                    messages.error(request, 'Invalid registration number or password.')
    
    return _tenant_redirect(request, 'service:welcome')


def register_view(request, *args, **kwargs):
    """Registration entry point.

    Public host: member signup by program name and email.
    Tenant host: member signup by registration number only.
    """
    if request.method == 'POST':
        if _rate_limit(request, 'register', limit=5, window_seconds=300):
            messages.error(request, 'Too many registration attempts. Please wait a few minutes and try again.')
            return _tenant_redirect(request, 'service:welcome')

        tenant = _get_tenant_from_request(request)
        if tenant and getattr(tenant, 'schema_name', None) != 'public':
            owner = _get_tenant_owner(tenant)
            if not owner:
                messages.error(request, 'This tenant is missing an owner account. Please contact support.')
                return _tenant_redirect(request, 'service:welcome', tenant=tenant)
            tenant_owner = _ensure_tenant_owner_row(owner)

            reg_number = request.POST.get('reg_number', '').strip()
            password = request.POST.get('password', '')
            confirm_password = request.POST.get('confirm_password', '')

            if not reg_number or not password:
                messages.error(request, 'Registration number and password are required.')
                return _tenant_redirect(request, 'service:welcome', tenant=tenant)

            if password != confirm_password:
                messages.error(request, 'Passwords do not match.')
                return _tenant_redirect(request, 'service:welcome', tenant=tenant)

            core_user = _get_owner_core_user(tenant_owner, reg_number)
            if not core_user:
                messages.error(
                    request,
                    'This registration number is not registered in this tenant. Please contact your admin first.',
                )
                return _tenant_redirect(request, 'service:welcome', tenant=tenant)

            existing_member = Member.objects.filter(reg_number=reg_number).first()
            if existing_member:
                existing_owner = _get_owner_by_id(existing_member.owner_id, include_inactive=True)
                existing_member_tenant = getattr(existing_owner, 'tenant', None) if existing_owner else None
                if existing_member_tenant and existing_member_tenant.id == tenant.id:
                    messages.error(request, 'This registration number already has a member account. Please log in.')
                else:
                    messages.error(request, 'This registration number already belongs to another tenant member account.')
                return _tenant_redirect(request, 'service:welcome', tenant=tenant)

            member = Member.objects.create(
                owner=tenant_owner,
                reg_number=reg_number,
                program_name=tenant.name or owner.program_name,
                password=make_password(password),
                is_active=True,
            )

            request.session.flush()
            request.session.cycle_key()
            request.session['service_user'] = {
                'user_type': 'member',
                'member_id': member.id,
                'reg_number': member.reg_number,
                'program_name': member.program_name,
                'owner_id': tenant_owner.id,
            }
            request.session['program_name'] = member.program_name
            request.session['tenant_id'] = tenant.id
            request.session['tenant_subdomain'] = tenant.subdomain
            request.session['tenant_key'] = tenant.tenant_key
            request.session.modified = True
            request.session.set_expiry(60 * 60 * 24 * 7)

            messages.success(request, f'Sign up successful. Welcome, {member.reg_number}!')
            return _tenant_redirect(request, 'service:member_dashboard', tenant=tenant)

        program_name = request.POST.get('program_name', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not program_name or not email or not password:
            messages.error(request, 'All fields are required.')
            return _tenant_redirect(request, 'service:welcome')

        if password != confirm_password:
            messages.error(request, 'Passwords do not match.')
            return _tenant_redirect(request, 'service:welcome')

        if OwnerUser.objects.filter(email__iexact=email).exists():
            messages.error(request, 'This email belongs to an owner account. Please use owner login.')
            return _tenant_redirect(request, 'service:welcome')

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
        except Exception:
            logger.exception('service.register_view: owner signup failed for %s', email)
            messages.error(request, 'Registration could not be completed right now. Please try again in a moment.')
            return _tenant_redirect(request, 'service:welcome')

        request.session.flush()
        request.session.cycle_key()
        request.session['service_user'] = {
            'user_type': 'owner',
            'owner_id': owner.id,
            'email': owner.email,
            'program_name': owner.program_name,
        }
        request.session['program_name'] = owner.program_name
        request.session['tenant_id'] = tenant.id
        request.session['tenant_subdomain'] = tenant.subdomain
        request.session['tenant_key'] = tenant.tenant_key

        messages.success(request, f'Welcome, {owner.email}! Your tenant workspace is ready.')
        return _tenant_redirect(request, 'service:owner_dashboard', tenant=tenant)
    
    return _tenant_redirect(request, 'service:welcome')


def logout_view(request, *args, **kwargs):
    """Logout view"""
    request.session.flush()
    messages.success(request, 'You have been logged out.')
    return redirect(reverse('service:welcome'))


@service_login_required
@service_role_required('owner')
def owner_dashboard(request, *args, **kwargs):
    """Owner dashboard - full access, stats, moderation with tenant info"""
    user = request.session.get('service_user')
    
    owner = _get_owner_by_id(user.get('owner_id'), include_inactive=True)
    if not owner:
        _clear_service_session(request)
        messages.error(request, 'Your owner account could not be found. Please sign in again.')
        return _tenant_redirect(request, 'service:welcome')

    if not owner.is_active:
        _clear_service_session(request)
        messages.error(request, 'Your owner account is inactive. Please contact founder support.')
        return _tenant_redirect(request, 'service:welcome')

    tenant = getattr(owner, 'tenant', None)
    if tenant:
        if getattr(tenant, 'provisioning_state', None) != CRTenant.PROVISIONING_READY:
            _kick_pending_tenant_provisioning(tenant)
            _clear_service_session(request)
            messages.error(request, 'Your tenant workspace is still being set up. Please try again in a moment.')
            return _tenant_redirect(request, 'service:welcome')

        if not tenant.is_active:
            _clear_service_session(request)
            messages.error(request, 'Your tenant workspace is disabled. Please contact founder support.')
            return _tenant_redirect(request, 'service:welcome')

        if not tenant.is_subscription_active:
            messages.warning(request, 'Your tenant subscription is inactive or expired. Please renew to continue.')
            return _tenant_redirect(request, 'service:subscription_expired', tenant=tenant)

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'save_contact_number':
            phone_number = request.POST.get('phone_number', '').strip()
            if not phone_number:
                messages.error(request, 'Contact number is required so founder can assign your custom domain.')
            else:
                with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
                    OwnerUser.objects.filter(id=owner.id).update(
                        phone_number=phone_number,
                        updated_at=timezone.now(),
                    )
                owner.phone_number = phone_number
                messages.success(request, 'Contact number saved. Founder can now complete your custom domain setup.')
            return _tenant_redirect(request, 'service:owner_dashboard', tenant=tenant)
    
    cache_key = _cache_key_for_owner_dashboard(owner)
    dashboard_cache = cache.get(cache_key)

    members = Member.objects.filter(owner=owner)
    comments = Comment.objects.filter(owner=owner).select_related('member').order_by('-created_at')
    pending_comments = comments.filter(status='pending')
    approved_comments = comments.filter(status='approved')
    rejected_comments = comments.filter(status='rejected')

    if dashboard_cache is None:
        dashboard_cache = {
            'member_count': members.count(),
            'comment_count': comments.count(),
            'pending_count': pending_comments.count(),
            'approved_count': approved_comments.count(),
            'rejected_count': rejected_comments.count(),
        }
        cache.set(cache_key, dashboard_cache, int(os.getenv('DJANGO_CACHE_TIMEOUT', '300')))
    
    # Subscription info
    days_remaining = 0
    subscription_active = False
    domain_url = None
    system_url = None
    
    if tenant:
        days_remaining = tenant.days_remaining
        subscription_active = tenant.is_subscription_active
        domain_url = _build_access_domain(tenant.primary_domain_url)
        system_url = request.build_absolute_uri(
            _tenant_url('service:system_demo', request=request, tenant=tenant)
        )

    owner_phone_number = (getattr(owner, 'phone_number', '') or '').strip()
    founder_timetable_version = None
    tenant_timetable_state = None
    timetable_status_checked = True
    if tenant and getattr(tenant, 'schema_name', None) not in {None, '', 'public'}:
        try:
            with schema_context(getattr(settings, 'PUBLIC_SCHEMA_NAME', 'public')):
                founder_source = FounderTimetableSource.objects.filter(pk=1).values_list('version', 'file').first()
                if founder_source and founder_source[1]:
                    founder_timetable_version = founder_source[0]
            with schema_context(tenant.schema_name):
                tenant_timetable_state = TenantTimetableState.objects.filter(pk=1).values_list('state', 'source_version').first()
        except (DatabaseError, OperationalError, ProgrammingError):
            timetable_status_checked = False
            logger.exception('Could not load the owner dashboard timetable status')
    owner_timetable_data = tenant_timetable_state[0] if tenant_timetable_state and isinstance(tenant_timetable_state[0], dict) else {}
    owner_timetable_cohort = str(owner_timetable_data.get('cohort') or '').strip()
    owner_timetable_cohort_selected = bool(owner_timetable_cohort)
    owner_timetable_schedules = owner_timetable_data.get('schedules')
    owner_timetable_has_entries = bool(
        isinstance(owner_timetable_schedules, list)
        and any(
            isinstance(schedule, dict)
            and schedule.get('cohort') == owner_timetable_cohort
            for schedule in owner_timetable_schedules
        )
    )
    timetable_published = bool(
        founder_timetable_version
        and tenant_timetable_state
        and tenant_timetable_state[1] == founder_timetable_version
        and owner_timetable_data.get('published', True)
        and owner_timetable_cohort_selected
        and owner_timetable_has_entries
    )
    timetable_management_url = (
        f"{_tenant_base_path(request=request, tenant=tenant)}/timetable/"
        if tenant else ''
    )
    timetable_api_base = f"{_tenant_base_path(request=request, tenant=tenant)}/api/timetable/" if tenant else ''
    
    return render(request, 'owner_dashboard.html', {
        'owner': owner,
        'members': members,
        'comments': comments,
        'pending_comments': pending_comments,
        'approved_comments': approved_comments,
        'rejected_comments': rejected_comments,
        'member_count': dashboard_cache['member_count'],
        'tenant': tenant,
        'domain_url': domain_url,
        'system_url': system_url,
        'tenant_base_path': _tenant_base_path(request=request, tenant=tenant),
        'days_remaining': days_remaining,
        'subscription_active': subscription_active,
        'needs_contact_number': not bool(owner_phone_number),
        'founder_timetable_available': bool(founder_timetable_version),
        'timetable_status_checked': timetable_status_checked,
        'owner_timetable_published': timetable_published,
        'owner_timetable_cohort_selected': owner_timetable_cohort_selected,
        'owner_timetable_has_entries': owner_timetable_has_entries,
        'timetable_management_url': timetable_management_url,
        'owner_timetable_catalogue_url': f'{timetable_api_base}catalogue/',
        'owner_timetable_configuration_url': f'{timetable_api_base}configuration/',
    })


@service_login_required
@service_role_required('member')
def member_dashboard(request, *args, **kwargs):
    """Member dashboard - view content, post comments"""
    user = request.session.get('service_user')
    
    try:
        member = _get_member_by_id(user.get('member_id'))
    except Exception:
        member = None
    if not member:
        _clear_service_session(request)
        messages.error(request, 'Your member account could not be found. Please sign in again.')
        return _tenant_redirect(request, 'service:welcome')

    if not member.is_active:
        _clear_service_session(request)
        messages.error(request, 'Your member account is inactive. Please contact your owner administrator.')
        return _tenant_redirect(request, 'service:welcome')

    owner = _get_owner_by_id(member.owner_id, include_inactive=True)
    if not owner:
        _clear_service_session(request)
        messages.error(request, 'Your owner account could not be found. Please sign in again.')
        return _tenant_redirect(request, 'service:welcome')

    if not owner.is_active:
        _clear_service_session(request)
        messages.error(request, 'Your owner account is inactive, so member access is currently unavailable.')
        return _tenant_redirect(request, 'service:welcome')

    tenant = getattr(owner, 'tenant', None)
    if not tenant:
        messages.error(request, 'Your member account is not linked to an active tenant workspace yet. Please contact your owner administrator.')
        return _tenant_redirect(request, 'service:welcome')

    if not tenant.is_active:
        _clear_service_session(request)
        messages.error(request, 'Your tenant workspace is disabled. Please contact your owner administrator.')
        return _tenant_redirect(request, 'service:welcome')

    if not tenant.is_subscription_active:
        messages.warning(request, 'Your tenant subscription is inactive or expired. Please contact your owner administrator.')
        return _tenant_redirect(request, 'service:subscription_expired', tenant=tenant)
    
    comments = Comment.objects.filter(owner=owner, status='approved').select_related('member').order_by('-created_at')
    
    return render(request, 'member_dashboard.html', {
        'member': member,
        'comments': comments,
        'member_program_owner_label': tenant.name or owner.program_name or member.program_name,
        'tenant_base_path': _tenant_base_path(request=request, tenant=tenant),
    })


@require_http_methods(["POST"])
def add_comment(request, *args, **kwargs):
    """Add comment - only for members"""
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'member':
        messages.error(request, 'Only members can post comments.')
        return _tenant_redirect(request, 'service:welcome')
    
    content = request.POST.get('content', '').strip()
    rating = request.POST.get('rating', 5)
    
    if not content:
        messages.error(request, 'Comment cannot be empty.')
        return _tenant_redirect(request, 'service:welcome')
    
    try:
        member = _get_member_by_id(user.get('member_id'))
        rating_value = min(max(int(rating), 1), 5)
    except (TypeError, ValueError):
        member = None
    if not member:
        messages.error(request, 'Invalid comment submission.')
        return _tenant_redirect(request, 'service:welcome')
    
    Comment.objects.create(
        member=member,
        owner_id=member.owner_id,
        content=content,
        rating=rating_value,
        status='pending',
    )

    _clear_welcome_cache(_get_tenant_from_request(request), owner=member.owner)
    _clear_owner_dashboard_cache(member.owner)
    _clear_system_demo_cache(_get_tenant_from_request(request))
    messages.success(request, 'Comment submitted for moderation.')
    return _tenant_redirect(request, 'service:welcome')


def _get_scoped_comment(request, comment_id):
    tenant = _get_tenant_from_request(request)
    comment = Comment.objects.select_related('owner', 'member').prefetch_related('replies__member').filter(
        id=comment_id,
        status='approved',
    ).first()
    if not comment:
        return None
    if tenant and getattr(tenant, 'owner_id', None) and tenant.owner_id != comment.owner_id:
        return None
    return comment


@require_http_methods(["POST"])
def react_comment(request, comment_id, reaction, *args, **kwargs):
    """Persist likes/dislikes so counts stay consistent across devices."""
    user = request.session.get('service_user')
    if not user:
        return _json_error('Please log in to react to reviews.', status=401)

    if reaction not in {'like', 'dislike'}:
        return _json_error('Invalid reaction.')

    comment = _get_scoped_comment(request, comment_id)
    if not comment:
        return _json_error('Review not found.', status=404)

    reaction_state = request.session.get('comment_reactions', {})
    comment_key = str(comment.id)
    previous_reaction = reaction_state.get(comment_key)

    if previous_reaction == reaction:
        return JsonResponse({
            'success': True,
            'likes': comment.likes,
            'dislikes': comment.dislikes,
            'reaction': previous_reaction,
        })

    if previous_reaction == 'like' and comment.likes > 0:
        comment.likes -= 1
    elif previous_reaction == 'dislike' and comment.dislikes > 0:
        comment.dislikes -= 1

    if reaction == 'like':
        comment.likes += 1
    else:
        comment.dislikes += 1

    comment.save(update_fields=['likes', 'dislikes', 'updated_at'])
    _clear_welcome_cache(_get_tenant_from_request(request), owner=comment.owner)
    _clear_owner_dashboard_cache(comment.owner)
    _clear_system_demo_cache(_get_tenant_from_request(request))
    reaction_state[comment_key] = reaction
    request.session['comment_reactions'] = reaction_state

    return JsonResponse({
        'success': True,
        'likes': comment.likes,
        'dislikes': comment.dislikes,
        'reaction': reaction,
    })


@require_http_methods(["POST"])
def reply_comment(request, comment_id, *args, **kwargs):
    """Persist member replies so they are visible to everyone on the tenant."""
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'member':
        return _json_error('Only logged-in members can reply.', status=401)

    member = Member.objects.filter(id=user.get('member_id'), is_active=True).first()
    if not member:
        return _json_error('Member account not found.', status=404)

    comment = _get_scoped_comment(request, comment_id)
    if not comment:
        return _json_error('Review not found.', status=404)

    if comment.owner_id != member.owner_id:
        return _json_error('This review belongs to a different tenant.', status=403)

    content = request.POST.get('content', '').strip()
    if not content:
        return _json_error('Reply content is required.')

    reply = comment.replies.create(member=member, content=content)
    _clear_welcome_cache(_get_tenant_from_request(request), owner=comment.owner)
    _clear_owner_dashboard_cache(comment.owner)
    _clear_system_demo_cache(_get_tenant_from_request(request))
    return JsonResponse({
        'success': True,
        'reply': {
            'id': reply.id,
            'member_name': member.reg_number,
            'content': reply.content,
            'created_at': reply.created_at.strftime('%b %d, %Y'),
        }
    })


@require_http_methods(["POST"])
def register_member(request, *args, **kwargs):
    """Register a new member - only owners can do this"""
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'owner':
        messages.error(request, 'Only owners can register members.')
        return _tenant_redirect(request, 'service:welcome')
    
    owner = _get_owner_by_id(user.get('owner_id'), include_inactive=True)
    if not owner:
        return _tenant_redirect(request, 'service:welcome')
    tenant_owner = _ensure_tenant_owner_row(owner)
    
    reg_number = request.POST.get('reg_number', '').strip()
    program_name = request.POST.get('program_name', '').strip()
    password = request.POST.get('password', '')
    confirm_password = request.POST.get('confirm_password', '')
    
    if not reg_number or not program_name or not password:
        messages.error(request, 'All fields are required.')
        return _tenant_redirect(request, 'service:owner_dashboard')
    
    if password != confirm_password:
        messages.error(request, 'Passwords do not match.')
        return _tenant_redirect(request, 'service:owner_dashboard')
    
    if Member.objects.filter(reg_number=reg_number).exists():
        messages.error(request, 'Registration number already exists.')
        return _tenant_redirect(request, 'service:owner_dashboard')

    with transaction.atomic():
        _ensure_owner_core_user(tenant_owner, reg_number)

        Member.objects.create(
            owner=tenant_owner,
            reg_number=reg_number,
            program_name=program_name,
            password=make_password(password),
            is_active=True,
        )
    
    messages.success(request, f'Member {reg_number} registered successfully.')
    return _tenant_redirect(request, 'service:owner_dashboard')


@require_http_methods(["POST"])
def update_member(request, member_id, *args, **kwargs):
    """Update member identity/status and optionally reset password."""
    owner, tenant_owner = _get_owner_session_context(request)
    if not owner or not tenant_owner:
        messages.error(request, 'Only owners can update members.')
        return _tenant_redirect(request, 'service:welcome')

    member = Member.objects.filter(id=member_id, owner=tenant_owner).first()
    if not member:
        messages.error(request, 'Member not found.')
        return _tenant_redirect(request, 'service:owner_dashboard')

    old_reg_number = member.reg_number
    reg_number = request.POST.get('reg_number', '').strip()
    program_name = request.POST.get('program_name', '').strip()
    status = request.POST.get('status', 'active').strip()
    password = request.POST.get('password', '')
    confirm_password = request.POST.get('confirm_password', '')

    if not reg_number or not program_name:
        messages.error(request, 'Registration number and program are required.')
        return _tenant_redirect(request, 'service:owner_dashboard')

    if Member.objects.filter(reg_number=reg_number).exclude(id=member.id).exists():
        messages.error(request, 'Registration number already exists.')
        return _tenant_redirect(request, 'service:owner_dashboard')

    if CoreUser.objects.filter(
        created_by=tenant_owner.id,
        registration_number=reg_number,
    ).exclude(registration_number=old_reg_number).exists():
        messages.error(request, 'Registration number already exists in your main system records.')
        return _tenant_redirect(request, 'service:owner_dashboard')

    if password or confirm_password:
        if password != confirm_password:
            messages.error(request, 'Passwords do not match.')
            return _tenant_redirect(request, 'service:owner_dashboard')
        if len(password) < 4:
            messages.error(request, 'Password must be at least 4 characters.')
            return _tenant_redirect(request, 'service:owner_dashboard')

    is_active = status == 'active'

    with transaction.atomic():
        member.reg_number = reg_number
        member.program_name = program_name
        member.is_active = is_active
        update_fields = ['reg_number', 'program_name', 'is_active', 'updated_at']
        if password:
            member.password = make_password(password)
            update_fields.append('password')
        member.save(update_fields=update_fields)

        core_user = CoreUser.objects.filter(
            created_by=tenant_owner.id,
            registration_number=old_reg_number,
        ).first()
        if core_user:
            core_user.registration_number = reg_number
            core_user.is_active = is_active
            core_user.is_verified = True
            core_user.role = 'member'
            core_user.save(update_fields=['registration_number', 'is_active', 'is_verified', 'role', 'updated_at'])
        else:
            _ensure_owner_core_user(tenant_owner, reg_number)

    messages.success(request, f'Member {reg_number} updated successfully.')
    return _tenant_redirect(request, 'service:owner_dashboard')


@require_http_methods(["POST"])
def delete_member(request, member_id, *args, **kwargs):
    """Delete a member account owned by the current owner."""
    owner, tenant_owner = _get_owner_session_context(request)
    if not owner or not tenant_owner:
        messages.error(request, 'Only owners can delete members.')
        return _tenant_redirect(request, 'service:welcome')

    member = Member.objects.filter(id=member_id, owner=tenant_owner).first()
    if not member:
        messages.error(request, 'Member not found.')
        return _tenant_redirect(request, 'service:owner_dashboard')

    reg_number = member.reg_number
    with transaction.atomic():
        core_user_ids = list(
            CoreUser.objects.filter(
                created_by=tenant_owner.id,
                registration_number=reg_number,
            ).values_list('id', flat=True)
        )
        if core_user_ids:
            group_ids = list(
                UserGroupMember.objects
                .filter(user_id__in=core_user_ids)
                .values_list('group_id', flat=True)
                .distinct()
            )
            UserGroupMember.objects.filter(user_id__in=core_user_ids).delete()
            for group_id in group_ids:
                UserGroup.objects.filter(id=group_id).update(
                    current_members=UserGroupMember.objects.filter(group_id=group_id, status='active').count()
                )
            CoreUser.objects.filter(id__in=core_user_ids).delete()
        member.delete()

    messages.success(request, f'Member {reg_number} deleted successfully.')
    return _tenant_redirect(request, 'service:owner_dashboard')


@require_http_methods(["POST"])
def moderate_comment(request, comment_id, action, *args, **kwargs):
    """Moderate comment - approve/reject (owner only)"""
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'owner':
        messages.error(request, 'Access denied.')
        return _tenant_redirect(request, 'service:welcome')
    
    comment = Comment.objects.filter(id=comment_id).first()
    if not comment:
        messages.error(request, 'Comment not found.')
        return _tenant_redirect(request, 'service:owner_dashboard')
    
    # Verify comment belongs to owner's tenant
    owner = _get_owner_by_id(user.get('owner_id'), include_inactive=True)
    if not owner:
        messages.error(request, 'Your owner account could not be found. Please sign in again.')
        return _tenant_redirect(request, 'service:welcome')
    if comment.owner != owner:
        messages.error(request, 'Access denied.')
        return _tenant_redirect(request, 'service:owner_dashboard')
    
    if action == 'approve':
        comment.status = 'approved'
        comment.save()
        _clear_welcome_cache(_get_tenant_from_request(request), owner=comment.owner)
        _clear_owner_dashboard_cache(comment.owner)
        _clear_system_demo_cache(_get_tenant_from_request(request))
        messages.success(request, 'Comment approved.')
    elif action == 'reject':
        comment.status = 'rejected'
        comment.save()
        _clear_welcome_cache(_get_tenant_from_request(request), owner=comment.owner)
        _clear_owner_dashboard_cache(comment.owner)
        _clear_system_demo_cache(_get_tenant_from_request(request))
        messages.success(request, 'Comment rejected.')
    elif action == 'delete':
        owner = comment.owner
        comment.delete()
        _clear_welcome_cache(_get_tenant_from_request(request), owner=owner)
        _clear_owner_dashboard_cache(owner)
        _clear_system_demo_cache(_get_tenant_from_request(request))
        messages.success(request, 'Comment deleted.')
    
    return _tenant_redirect(request, 'service:owner_dashboard')


# API Endpoints for multi-tenancy

@require_http_methods(["POST"])
def api_create_tenant(request, *args, **kwargs):
    """
    API endpoint to create a new tenant (Owner signup via API)
    """
    if _rate_limit(request, 'api_create_tenant', limit=5, window_seconds=300):
        return _json_error(
            'Too many tenant registration attempts. Please wait and try again.',
            status=429,
            retry_after=300,
        )

    data = _parse_json_body(request)
    if data is None:
        return _json_error('Invalid JSON')
    
    program_name = data.get('program_name', '').strip()
    email = data.get('email', '').strip()
    password = data.get('password', '')
    
    if not all([program_name, email, password]):
        return _json_error('All fields required')
    
    if OwnerUser.objects.filter(email=email).exists():
        return _json_error('Email already exists')

    try:
        with transaction.atomic():
            owner = OwnerUser.objects.create(
                email=email,
                program_name=program_name,
                password=make_password(password),
                is_owner=True,
                is_active=True,
            )

            start = time()
            tenant = create_owner_tenant(owner)
            logger.info("api_create_tenant: created tenant id=%s for owner=%s in %.2fs", getattr(tenant, 'id', None), owner.email, time() - start)
    except Exception:
        error_ref = uuid.uuid4().hex[:8]
        logger.exception(
            "API tenant creation failed [ref=%s email=%s program_name=%s]",
            error_ref,
            email,
            program_name,
        )
        return _json_error('Tenant registration failed. Please try again later.', status=500)
    
    return JsonResponse({
        'success': True,
        'tenant': {
            'id': tenant.id,
            'name': tenant.name,
            'subdomain': tenant.subdomain,
            'domain': tenant.primary_domain_url,
            'path_url': _tenant_url('service:welcome', tenant=tenant),
            'system_url': _tenant_url('service:system_demo', tenant=tenant),
            'paid_until': str(tenant.paid_until),
            'is_trial': tenant.is_trial,
        },
        'owner': {
            'id': owner.id,
            'email': owner.email,
        }
    })


@require_http_methods(["POST"])
def api_owner_admin_login(request, *args, **kwargs):
    """Verify owner credentials for tenant-scoped admin access.
    Only allows login using the credentials of the tenant owner for that specific tenant.
    """
    if _rate_limit(request, 'owner_admin_login', limit=8, window_seconds=60):
        return _json_error(
            'Too many attempts. Please wait a minute and try again.',
            status=429,
            retry_after=60,
        )
    data = _parse_json_body(request)
    if data is None:
        return _json_error('Invalid JSON')

    email = data.get('email', '').strip()
    password = data.get('password', '')
    tenant_slug = (data.get('tenant_slug', '') or '').strip()
    tenant_id = data.get('tenant_id')

    if not email or not password:
        return _json_error('Email and password are required')

    # Step 1: Verify owner exists in database
    owner = _get_owner_by_email(email)
    if not owner:
        return _json_error('Invalid email or password. Please try again.', status=401)

    # Step 2: Verify password
    if not check_password(password, owner.password):
        return _json_error('Invalid email or password. Please try again.', status=401)

    from customers.models import CRTenant
    request_tenant = _get_tenant_from_request(request)
    if request_tenant:
        tenant_owner_id = getattr(request_tenant, 'owner_id', None)
        if tenant_owner_id is None and getattr(request_tenant, 'owner', None) is not None:
            tenant_owner_id = getattr(request_tenant.owner, 'id', None)
        if tenant_owner_id != owner.id:
            return _json_error(
                'This is not your tenant. Please log in to your own tenant.', status=403,
            )
        tenant = request_tenant
    else:
        # Tenant identity comes from the authenticated owner relationship.
        # A submitted slug/ID is only validated below; it never chooses a tenant.
        tenant = CRTenant.objects.filter(owner_id=owner.id, is_active=True).first()

    if not tenant:
        return _json_error('No active tenant is linked to this owner account.', status=400)

    if tenant_id not in (None, '') and str(tenant_id) != str(tenant.id):
        return _json_error(
            'This is not your tenant. Please log in to your own tenant.', status=403,
        )
    if tenant_slug and tenant_slug.casefold() != str(tenant.subdomain or '').casefold():
        return _json_error(
            'This is not your tenant. Please log in to your own tenant.', status=403,
        )

    # Step 4: Verify owner owns this specific tenant
    tenant_owner_id = getattr(tenant, 'owner_id', None)
    if tenant_owner_id is None and getattr(tenant, 'owner', None) is not None:
        tenant_owner_id = getattr(tenant.owner, 'id', None)
    if tenant_owner_id != owner.id:
        return _json_error('This is not your tenant. Please log in to your own tenant.', status=403)

    # Step 5: Success - owner owns this tenant
    request.session.cycle_key()
    request.session['service_user'] = {
        'user_type': 'owner',
        'owner_id': owner.id,
        'email': owner.email,
        'program_name': owner.program_name,
    }
    request.session['tenant_id'] = getattr(tenant, 'id', None)
    request.session['program_name'] = getattr(tenant, 'name', owner.program_name)
    request.session['tenant_subdomain'] = getattr(tenant, 'subdomain', '')
    request.session['tenant_key'] = getattr(tenant, 'tenant_key', '')
    request.session.set_expiry(60 * 60 * 24 * 7)
    request.session.modified = True

    return JsonResponse({
        'success': True,
        'owner': {
            'id': owner.id,
            'email': owner.email,
            'program_name': owner.program_name,
        },
        'session': _build_owner_admin_session_payload(owner, tenant),
    })


@require_http_methods(["GET"])
def api_owner_admin_session(request, *args, **kwargs):
    response = None
    user = request.session.get('service_user') or {}
    if user.get('user_type') != 'owner':
        response = JsonResponse({'success': True, 'authenticated': False})
        response['Cache-Control'] = 'private, no-store'
        return response

    owner_id = user.get('owner_id')
    tenant = _get_tenant_from_request(request)
    if not owner_id or not tenant:
        response = JsonResponse({'success': True, 'authenticated': False})
        response['Cache-Control'] = 'private, no-store'
        return response

    owner = _get_owner_by_id(owner_id)
    if not owner:
        response = JsonResponse({'success': True, 'authenticated': False})
        response['Cache-Control'] = 'private, no-store'
        return response

    if getattr(tenant, 'owner_id', None) != owner.id or not getattr(tenant, 'is_active', False):
        response = JsonResponse({'success': True, 'authenticated': False})
        response['Cache-Control'] = 'private, no-store'
        return response

    response = JsonResponse({
        'success': True,
        'authenticated': True,
        'session': _build_owner_admin_session_payload(owner, tenant),
    })
    response['Cache-Control'] = 'private, no-store'
    return response


@require_http_methods(["POST"])
def api_owner_admin_logout(request, *args, **kwargs):
    _clear_service_session(request)
    return JsonResponse({'success': True, 'authenticated': False})


@require_http_methods(["GET", "PUT"])
def api_owner_vault(request, *args, **kwargs):
    user = request.session.get('service_user') or {}
    if user.get('user_type') != 'owner':
        return _json_error('Owner authentication required', status=401)

    owner_id = user.get('owner_id')
    if not owner_id:
        return _json_error('Owner authentication required', status=401)

    owner = _get_owner_by_id(owner_id)
    if not owner:
        _clear_service_session(request)
        return _json_error('Owner account not found', status=404)

    setting = SystemSetting.objects.filter(
        setting_key=OWNER_VAULT_NOTE_KEY,
        created_by=owner.id,
    ).first()

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'data': _owner_vault_payload(setting),
        })

    try:
        body = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return _json_error('Invalid JSON payload')

    vault_note = str(body.get('vault_note') or '').strip()
    if not vault_note:
        return _json_error('Please paste the account information you want to store')

    if setting is None:
        setting = SystemSetting.objects.create(
            setting_key=OWNER_VAULT_NOTE_KEY,
            setting_value=vault_note,
            setting_type='string',
            description='Stored owner file manager access note',
            created_by=owner.id,
            updated_by=owner.id,
        )
    else:
        setting.setting_value = vault_note
        setting.setting_type = 'string'
        setting.updated_by = owner.id
        setting.save(update_fields=['setting_value', 'setting_type', 'updated_by', 'updated_at'])

    return JsonResponse({
        'success': True,
        'message': 'Your external file manager note was stored successfully.',
        'data': _owner_vault_payload(setting),
    })


@require_http_methods(["POST"])
def api_owner_vault_reveal(request, *args, **kwargs):
    user = request.session.get('service_user') or {}
    if user.get('user_type') != 'owner':
        return _json_error('Owner authentication required', status=401)

    owner_id = user.get('owner_id')
    if not owner_id:
        return _json_error('Owner authentication required', status=401)

    owner = _get_owner_by_id(owner_id)
    if not owner:
        _clear_service_session(request)
        return _json_error('Owner account not found', status=404)

    try:
        body = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return _json_error('Invalid JSON payload')

    password = body.get('password', '')
    if not password:
        return _json_error('Please enter your current owner password')

    if not check_password(password, owner.password):
        return _json_error('Your system login credential is incorrect', status=403)

    setting = SystemSetting.objects.filter(
        setting_key=OWNER_VAULT_NOTE_KEY,
        created_by=owner.id,
    ).first()

    if not setting or not (setting.setting_value or '').strip():
        return _json_error('No stored file manager note was found for this owner', status=404)

    return JsonResponse({
        'success': True,
        'data': {
            'vault_note': setting.setting_value,
            'updated_at': setting.updated_at.isoformat() if setting.updated_at else None,
        }
    })


@require_http_methods(["POST"])
def api_create_member(request, *args, **kwargs):
    """API endpoint to create a member"""
    data = _parse_json_body(request)
    if data is None:
        return _json_error('Invalid JSON')
    
    # Check authentication
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'owner':
        return _json_error('Authentication required', status=401)
    
    reg_number = data.get('reg_number', '').strip()
    program_name = data.get('program_name', '').strip()
    password = data.get('password', '')
    
    if not all([reg_number, program_name, password]):
        return _json_error('All fields required')
    
    owner = _get_owner_by_id(user['owner_id'], include_inactive=True)
    if not owner:
        _clear_service_session(request)
        return _json_error('Owner account not found', status=404)
    tenant_owner = _ensure_tenant_owner_row(owner)

    if Member.objects.filter(reg_number=reg_number).exists():
        return _json_error('Registration number exists')

    with transaction.atomic():
        _ensure_owner_core_user(tenant_owner, reg_number)

        member = Member.objects.create(
            owner=tenant_owner,
            reg_number=reg_number,
            program_name=program_name,
            password=make_password(password),
            is_active=True,
        )
    
    return JsonResponse({
        'success': True,
        'member': {
            'id': member.id,
            'reg_number': member.reg_number,
            'program_name': member.program_name,
        }
    })


@require_http_methods(["POST"])
def api_post_comment(request, *args, **kwargs):
    """API endpoint to post a comment"""
    data = _parse_json_body(request)
    if data is None:
        return _json_error('Invalid JSON')
    
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'member':
        return _json_error('Authentication required', status=401)
    
    content = data.get('content', '').strip()
    rating = data.get('rating', 5)
    
    if not content:
        return _json_error('Content required')
    
    try:
        member = _get_member_by_id(user['member_id'])
        rating_value = min(max(int(rating), 1), 5)
    except (TypeError, ValueError):
        member = None
    if not member:
        return _json_error('Invalid comment submission')
    
    comment = Comment.objects.create(
        member=member,
        owner_id=member.owner_id,
        content=content,
        rating=rating_value,
        status='pending',
    )
    _clear_welcome_cache(_get_tenant_from_request(request), owner=member.owner)
    return JsonResponse({
        'success': True,
        'comment': {
            'id': comment.id,
            'status': comment.status,
            'message': 'Comment submitted for moderation'
        }
    })


@require_http_methods(["POST"])
def api_moderate_comment(request, *args, **kwargs):
    """API endpoint to moderate a comment"""
    data = _parse_json_body(request)
    if data is None:
        return _json_error('Invalid JSON')
    
    user = request.session.get('service_user')
    if not user or user.get('user_type') != 'owner':
        return _json_error('Authentication required', status=401)
    
    comment_id = data.get('comment_id')
    action = data.get('action')  # 'approve', 'reject', 'delete'
    
    if not comment_id or action not in ['approve', 'reject', 'delete']:
        return _json_error('Invalid parameters')
    
    owner = _get_owner_by_id(user['owner_id'], include_inactive=True)
    if not owner:
        _clear_service_session(request)
        return _json_error('Owner account not found', status=404)
    
    try:
        comment = Comment.objects.get(id=comment_id, owner=owner)
    except Comment.DoesNotExist:
        return _json_error('Comment not found', status=404)
    
    if action == 'approve':
        comment.status = 'approved'
        comment.save()
        _clear_welcome_cache(_get_tenant_from_request(request), owner=comment.owner)
    elif action == 'reject':
        comment.status = 'rejected'
        comment.save()
        _clear_welcome_cache(_get_tenant_from_request(request), owner=comment.owner)
    elif action == 'delete':
        owner = comment.owner
        comment.delete()
        _clear_welcome_cache(_get_tenant_from_request(request), owner=owner)
    
    return JsonResponse({
        'success': True,
        'message': f'Comment {action}d successfully'
    })


def subscription_expired(request, *args, **kwargs):
    """Show subscription expired page"""
    user = request.session.get('service_user')
    tenant = _get_tenant_from_request(request)
    
    return render(request, 'service/subscription_expired.html', {
        'tenant': tenant,
        'user': user,
    })
