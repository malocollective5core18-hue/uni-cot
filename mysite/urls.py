"""
URL configuration wrapper for mysite project.
Imports from inner URLs module and applies path corrections.
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from service.views import system_demo
from mysite.health import healthz, readyz
from customers.provisioning import provision_tick, run_provisioning_endpoint

urlpatterns = [
    path('healthz/', healthz, name='healthz'),
    path('readyz/', readyz, name='readyz'),
    path('internal/provision-tick/', provision_tick, name='provision_tick'),
    path('internal/run-provisioning/', run_provisioning_endpoint, name='run_provisioning'),
    path('admin/', admin.site.urls),
    path('t/<slug:tenant_slug>/<int:tenant_id>/<str:tenant_key>/', include(('service.urls', 'service'), namespace='tenant_service')),
    path('t/<slug:tenant_slug>/<int:tenant_id>/<str:tenant_key>/', include('core.urls')),
    path('', include('core.urls')),
    path('system/', system_demo, name='system_demo'),
    path('service/', include(('service.urls', 'service'), namespace='service')),
    path('service/', include('core.urls')),
]

# Keep catalogue failures machine-readable even when an exception occurs before
# the view can build its own JSON response (for example, tenant middleware).
handler500 = 'core.views.timetable_catalogue_server_error'

# Serve static files during development
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.BASE_DIR / 'static')
