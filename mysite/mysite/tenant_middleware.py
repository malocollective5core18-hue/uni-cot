"""
Tenant Middleware for RING-0 Multi-Tenant SaaS Platform

This middleware extracts subdomain from request and sets up tenant context.
"""

import logging
import re
import uuid
from types import SimpleNamespace

from django.http import HttpResponse, HttpResponseNotFound, JsonResponse
from django.urls import reverse
from django.shortcuts import redirect
from django.contrib import messages
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

logger = logging.getLogger(__name__)


class TenantMiddleware:
    """
    Middleware to detect tenant from subdomain and set schema.
    """
    
    # Public hosts that don't require tenant
    PUBLIC_HOSTS = {'localhost', '127.0.0.1', '0.0.0.0'}
    TENANT_PATH_RE = re.compile(r'^/t/(?P<tenant_slug>[^/]+)/(?P<tenant_id>\d+)/(?P<tenant_key>[A-Za-z0-9]{20})(?:/|$)')
    LEGACY_TENANT_PATH_RE = re.compile(r'^/t/(?P<tenant_slug>[^/]+)/(?P<tenant_id>\d+)(?P<suffix>/.*|/?)$')
    
    def __init__(self, get_response):
        self.get_response = get_response

    def _routing_cache_key(self, tenant_id, subdomain, tenant_key):
        version_key = f"tenant-routing:version:{tenant_id}"
        version = cache.get(version_key)
        if version is None:
            cache.add(version_key, 1, timeout=None)
            version = cache.get(version_key, 1)
        return f"tenant-routing:path:{tenant_id}:{subdomain}:{tenant_key}:v{version}"

    def _resolve_path_tenant(self, path_tenant, client_request_id=''):
        """Resolve an exact path tuple; cache failures fall back to the database."""
        from customers.models import CRTenant

        cache_key = None
        try:
            cache_key = self._routing_cache_key(
                path_tenant['tenant_id'],
                path_tenant['tenant_slug'],
                path_tenant['tenant_key'],
            )
            tenant = cache.get(cache_key)
            if tenant is not None:
                return tenant
        except Exception as error:
            self._log_routing_cache_fallback(path_tenant, 'cache_read', error, client_request_id)
            cache_key = None

        tenant = CRTenant.objects.filter(
            id=path_tenant['tenant_id'],
            subdomain=path_tenant['tenant_slug'],
            tenant_key=path_tenant['tenant_key'],
            is_active=True,
        ).first()
        if tenant is not None and cache_key:
            try:
                cache.set(cache_key, tenant, timeout=60)
            except Exception as error:
                self._log_routing_cache_fallback(path_tenant, 'cache_write', error, client_request_id)
        return tenant

    def _log_routing_cache_fallback(self, path_tenant, operation, exception, client_request_id):
        created = timezone.now()
        logger.warning(
            'Tenant routing cache fallback: %s', {
                'error_id': f"UNI-TT-{created:%Y%m%d}-{uuid.uuid4().hex.upper()}",
                'client_request_id': client_request_id[:80],
                'operation': operation,
                'tenant_id': path_tenant.get('tenant_id'),
                'tenant_slug': path_tenant.get('tenant_slug'),
                'timestamp': created.isoformat(),
                'exception_type': type(exception).__name__,
            },
            exc_info=(type(exception), exception, exception.__traceback__),
        )

    def _get_public_tenant_context(self, request):
        public_tenant = getattr(request, 'tenant', None)
        if public_tenant is not None:
            return public_tenant

        return SimpleNamespace(
            schema_name='public',
            name='Public',
            subdomain='public',
            tenant_key='',
            id=None,
            is_active=True,
            is_subscription_active=True,
            days_remaining=0,
            primary_domain_url=None,
        )

    def _activate_public_schema(self):
        set_schema_to_public = getattr(connection, 'set_schema_to_public', None)
        if callable(set_schema_to_public):
            set_schema_to_public()
            return

        set_schema = getattr(connection, 'set_schema', None)
        if callable(set_schema):
            set_schema('public', include_public=True)

    def _activate_tenant_schema(self, tenant):
        if not tenant:
            self._activate_public_schema()
            return

        set_tenant = getattr(connection, 'set_tenant', None)
        if callable(set_tenant):
            set_tenant(tenant)
            return

        set_schema = getattr(connection, 'set_schema', None)
        if callable(set_schema):
            set_schema(getattr(tenant, 'schema_name', 'public'), include_public=True)

    def _run_with_schema(self, request, tenant):
        self._activate_tenant_schema(tenant)
        try:
            return self.get_response(request)
        finally:
            self._activate_public_schema()

    def _request_excluded_from_provisioning(self, request):
        path = request.path or "/"
        if path.startswith(("/healthz/", "/readyz/", "/static/", "/admin/", "/internal/")) or "/static/" in path or "/admin/" in path:
            return True
        return bool(getattr(getattr(request, "user", None), "is_superuser", False))

    def _provisioning_response(self, request, tenant):
        """Keep unfinished workspaces on public schema and nudge due work forward."""
        from customers.models import TenantProvisioningJob

        try:
            job = TenantProvisioningJob.objects.get(tenant_id=tenant.id)
        except TenantProvisioningJob.DoesNotExist:
            job = None

        failed = tenant.provisioning_state == tenant.PROVISIONING_FAILED or (
            job and job.status == TenantProvisioningJob.STATUS_FAILED
        )
        if failed:
            error = job.last_error if job else tenant.provisioning_error
            logger.error(
                "Tenant provisioning is terminal tenant_id=%s schema=%s last_error=%s",
                tenant.id, tenant.schema_name, error or "(no error recorded)",
            )
            return HttpResponse(
                "<h1>Workspace setup needs support</h1>"
                "<p>Workspace setup could not be completed. Please contact support.</p>",
                status=503,
            )

        excluded = self._request_excluded_from_provisioning(request)
        if not excluded:
            try:
                from customers.provisioning import ensure_tenant_job_and_schedule

                ensure_tenant_job_and_schedule(tenant.id)
            except Exception:
                logger.exception(
                    "Could not schedule pending tenant provisioning tenant_id=%s schema=%s",
                    tenant.id, tenant.schema_name,
                )

        body = "<h1>Workspace is being set up</h1><p>Please try again in a moment.</p>"
        response = HttpResponse(body, status=202)
        if not excluded:
            response["Retry-After"] = "5"
            response.content = (
                b'<!doctype html><html><head><meta http-equiv="refresh" content="5"></head>'
                b'<body>' + response.content + b'</body></html>'
            )
        return response
        
    def __call__(self, request):
        # Get the host from request
        host = request.get_host()
        hostname = host.split(':', 1)[0].lower()
        public_tenant = self._get_public_tenant_context(request)

        diagnostic = getattr(request, '_catalogue_diagnostic_context', None)
        if diagnostic is not None:
            diagnostic['stage'] = 'tenant_resolution'
        path_tenant = self._extract_path_tenant(request.path)
        if path_tenant:
            client_request_id = str(request.headers.get('X-Client-Request-ID', '') or '').strip()
            client_request_id = (
                client_request_id if re.fullmatch(r'[A-Za-z0-9._:-]{8,80}', client_request_id) else ''
            )
            tenant = self._resolve_path_tenant(path_tenant, client_request_id)
            if not tenant:
                return HttpResponseNotFound('Tenant not found')

            if diagnostic is not None:
                diagnostic['stage'] = 'tenant_resolved'
                diagnostic['tenant_id'] = tenant.id
                diagnostic['tenant_schema'] = tenant.schema_name

            if tenant.provisioning_state != tenant.PROVISIONING_READY:
                return self._provisioning_response(request, tenant)

            request.tenant = tenant

            if tenant and not tenant.is_subscription_active:
                if not request.path.startswith('/renew/') and not request.path.startswith('/admin/'):
                    messages.warning(request, 'Your subscription has expired. Please renew to continue.')
                    return redirect(
                        'service:subscription_expired',
                        tenant_slug=tenant.subdomain,
                        tenant_id=tenant.id,
                        tenant_key=tenant.tenant_key,
                    )

            if diagnostic is not None:
                diagnostic['stage'] = 'tenant_schema_activation'
            return self._run_with_schema(request, tenant)

        legacy_tenant = self._extract_legacy_path_tenant(request.path)
        if legacy_tenant:
            from customers.models import CRTenant

            tenant = CRTenant.objects.filter(
                id=legacy_tenant['tenant_id'],
                is_active=True,
                provisioning_state=CRTenant.PROVISIONING_READY,
            ).first()
            if tenant:
                suffix = legacy_tenant['suffix'] or '/'
                if not suffix.startswith('/'):
                    suffix = f'/{suffix}'
                return redirect(f"/t/{tenant.subdomain}/{tenant.id}/{tenant.tenant_key}{suffix}", permanent=False)
            return HttpResponseNotFound('Tenant not found')
        
        # Skip tenant detection for public hosts
        if hostname in self.PUBLIC_HOSTS:
            request.tenant = public_tenant
            return self._run_with_schema(request, None)
        
        # Extract subdomain
        subdomain = self._extract_subdomain(hostname)
        
        if subdomain:
            # Try to find tenant by subdomain
            from customers.models import CRTenant, Domain
            
            tenant = None
            
            # First try direct subdomain match
            try:
                tenant = CRTenant.objects.get(
                    subdomain=subdomain,
                    is_active=True,
                    provisioning_state=CRTenant.PROVISIONING_READY,
                )
            except CRTenant.DoesNotExist:
                # Try domain match
                try:
                    domain = Domain.objects.get(
                        domain=hostname,
                        tenant__is_active=True,
                        tenant__provisioning_state=CRTenant.PROVISIONING_READY,
                    )
                    tenant = domain.tenant
                except Domain.DoesNotExist:
                    pass
            
            if tenant:
                # Set tenant on request for views to use
                request.tenant = tenant

                # Always route tenant root to system home
                if request.path == '/' and getattr(tenant, 'schema_name', None) != 'public':
                    return redirect('/system/')
                
                # Check subscription status
                if not tenant.is_subscription_active:
                    # Subscription expired - redirect to renewal
                    if not request.path.startswith('/renew/') and not request.path.startswith('/admin/'):
                        messages.warning(request, 'Your subscription has expired. Please renew to continue.')
                        return redirect('service:subscription_expired')
            else:
                # Tenant not found
                request.tenant = public_tenant
        else:
            request.tenant = public_tenant
        
        active_tenant = request.tenant if getattr(request.tenant, 'schema_name', 'public') != 'public' else None
        return self._run_with_schema(request, active_tenant)
    
    def _extract_subdomain(self, host):
        """Extract subdomain from host."""
        hostname = host.split(':', 1)[0].lower()
        parts = hostname.split('.')
        
        # Handle local development: bict.localhost:8000
        if hostname.endswith('.localhost'):
            if len(parts) >= 2 and parts[0] != 'www':
                return parts[0]

        if hostname.endswith('.127.0.0.1'):
            if len(parts) >= 4 and parts[0] != 'www':
                return parts[0]
        
        # Handle production: bict.ring0.com
        if hostname.endswith('.onrender.com'):
            return None

        if len(parts) >= 3:
            # Assume first part is subdomain (unless www)
            if parts[0] != 'www':
                return parts[0]
        
        return None

    def _extract_path_tenant(self, path):
        match = self.TENANT_PATH_RE.match(path or '')
        if not match:
            return None
        return {
            'tenant_slug': match.group('tenant_slug'),
            'tenant_id': int(match.group('tenant_id')),
            'tenant_key': match.group('tenant_key'),
        }

    def _extract_legacy_path_tenant(self, path):
        if self.TENANT_PATH_RE.match(path or ''):
            return None
        match = self.LEGACY_TENANT_PATH_RE.match(path or '')
        if not match:
            return None
        suffix = match.group('suffix') or '/'
        if re.match(r'^/[A-Za-z0-9]{20}(?:/|$)', suffix):
            return None
        return {
            'tenant_slug': match.group('tenant_slug'),
            'tenant_id': int(match.group('tenant_id')),
            'suffix': suffix,
        }


class PublicSchemaMiddleware:
    """
    Ensure public schema (shared) models are accessible.
    """
    
    def __init__(self, get_response):
        self.get_response = get_response
        
    def __call__(self, request):
        # Tenant-specific code goes here
        # For public URLs, we might want to skip tenant-specific handling
        
        return self.get_response(request)


class TenantContextProcessor:
    """
    Add tenant context to all templates.
    """
    
    def __init__(self, get_response):
        self.get_response = get_response
        
    def __call__(self, request):
        response = self.get_response(request)
        return response
    
    def process_template_context(self, context):
        """Add tenant info to template context"""
        tenant = getattr(request, 'tenant', None)
        
        if tenant:
            context.update({
                'tenant': tenant,
                'tenant_name': tenant.name,
                'tenant_subdomain': tenant.subdomain,
                'tenant_domain': tenant.primary_domain_url,
                'tenant_is_active': tenant.is_subscription_active,
                'tenant_days_remaining': tenant.days_remaining,
            })
        
        return context


def get_current_tenant(request):
    """Utility function to get current tenant from request"""
    return getattr(request, 'tenant', None)


def require_tenant(view_func):
    """Decorator to require valid tenant"""
    def wrapper(request, *args, **kwargs):
        tenant = getattr(request, 'tenant', None)
        
        if not tenant:
            return JsonResponse({'error': 'Tenant not found'}, status=404)
        
        if not tenant.is_active:
            return JsonResponse({'error': 'Tenant is not active'}, status=403)
        
        if not tenant.is_subscription_active:
            return JsonResponse({'error': 'Subscription expired'}, status=403)
        
        return view_func(request, *args, **kwargs)
    
    return wrapper
