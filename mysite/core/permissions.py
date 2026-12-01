"""Small permission predicates shared by founder and platform-admin APIs."""


def is_platform_admin_request(request):
    """Require the established Django-authenticated active staff account."""
    user = getattr(request, 'user', None)
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and getattr(user, 'is_staff', False)
    )


def is_public_founder_staff_request(request):
    """Only active staff authenticated in the public schema are founders."""
    tenant = getattr(request, 'tenant', None)
    return bool(
        getattr(tenant, 'schema_name', None) == 'public'
        and is_platform_admin_request(request)
    )
