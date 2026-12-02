"""
Django settings for mysite project.

Multi-Tenant SaaS Configuration using django-tenants
"""

import os
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv
import dj_database_url

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load the default root .env, or an explicitly selected environment file.
# Do not auto-load arbitrary root env files in production.
configured_env_file = os.getenv("DJANGO_ENV_FILE")
env_path = Path(configured_env_file) if configured_env_file else BASE_DIR / ".env"
if not env_path.is_absolute():
    env_path = BASE_DIR / env_path
if configured_env_file and not env_path.is_file():
    raise ImproperlyConfigured(f"DJANGO_ENV_FILE does not exist: {env_path}")
if env_path.is_file():
    load_dotenv(dotenv_path=env_path)

# Temporary guard: ensure this module is loaded as the inner settings module
# and not through an unexpected package path.
if __name__ != 'mysite.mysite.settings' or __package__ != 'mysite.mysite':
    raise ImproperlyConfigured(
        "Inner settings module loaded incorrectly: "
        f"__name__={__name__!r}, __package__={__package__!r}. "
        "Expected import from mysite/settings.py using "
        "'from mysite.mysite.settings import *'."
    )


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=""):
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = env_bool('DJANGO_DEBUG', default=False)

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY')
if not SECRET_KEY:
    raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set.")

ALLOWED_HOSTS = env_list(
    'DJANGO_ALLOWED_HOSTS',
    'localhost,.localhost,127.0.0.1,testserver' if DEBUG else '',
)

CSRF_TRUSTED_ORIGINS = env_list(
    'DJANGO_CSRF_TRUSTED_ORIGINS',
    'http://localhost:8000,http://*.localhost:8000' if DEBUG else '',
)

DATABASE_URL = os.getenv('DATABASE_URL')

POSTGRES_SETTINGS = {
    'NAME': os.getenv('POSTGRES_DB'),
    'USER': os.getenv('POSTGRES_USER'),
    'PASSWORD': os.getenv('POSTGRES_PASSWORD'),
    'HOST': os.getenv('POSTGRES_HOST'),
    'PORT': os.getenv('POSTGRES_PORT', '5432'),
}
POSTGRES_CONFIGURED = all(POSTGRES_SETTINGS.values())
USE_TENANT_INFRA = True

if DATABASE_URL:
    parsed_db_config = dj_database_url.parse(
        DATABASE_URL,
        conn_max_age=int(os.getenv('DB_CONN_MAX_AGE', '600')),
        engine='django_tenants.postgresql_backend',
        ssl_require=True,
    )
    parsed_db_config.setdefault('OPTIONS', {})
    parsed_db_config['OPTIONS'].setdefault('options', '-c client_encoding=UTF8')
    parsed_db_config['OPTIONS'].setdefault('sslmode', os.getenv('POSTGRES_SSLMODE', 'require'))
    DATABASES = {'default': parsed_db_config}
elif POSTGRES_CONFIGURED:
    DATABASES = {
        'default': {
            'ENGINE': 'django_tenants.postgresql_backend',
            **POSTGRES_SETTINGS,
            'OPTIONS': {
                'options': '-c client_encoding=UTF8',
                'sslmode': os.getenv('POSTGRES_SSLMODE', 'require'),
            },
        }
    }
else:
    raise ImproperlyConfigured(
        "PostgreSQL tenant settings are required. "
        "Set POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_HOST, and POSTGRES_PORT, "
        "or set DATABASE_URL."
    )


# ============================================================
# DJANGO-TENANTS CONFIGURATION
# ============================================================

COMMON_APPS = [
    'channels',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.postgres',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'cloudinary_storage',
    'cloudinary',
]

LOCAL_APPS = [
    'service',
    'customers',
    'core',
    *COMMON_APPS,
]

# SHARED APPS - These live in the public schema
SHARED_APPS = [
    'django_tenants',
    'service',
    'customers',
    # The public service routes use Core models (for example system settings
    # and countdown cards), so their tables must exist in the public schema.
    'core',
    # Founder examination sources are public-only; tenants must not get this table.
    'exams',
    *COMMON_APPS,
]

# TENANT APPS - These live inside each tenant schema.
# `customers` must stay shared because it defines the tenant/domain registry.
# `service` is needed in public because `customers.CRTenant.owner` points to
# `service.OwnerUser`, and it is also needed in tenant schemas for tenant data.
TENANT_APPS = [
    'service',
    'core',
]


def build_installed_apps(*app_groups):
    installed_apps = []
    seen_apps = set()
    for app_group in app_groups:
        for app in app_group:
            if app not in seen_apps:
                installed_apps.append(app)
                seen_apps.add(app)
    return installed_apps


def validate_tenant_app_layout():
    if not USE_TENANT_INFRA:
        return

    required_shared_apps = {
        'django_tenants',
        'customers',
        'service',
    }
    missing_shared_apps = sorted(required_shared_apps - set(SHARED_APPS))
    if missing_shared_apps:
        raise ImproperlyConfigured(
            "SHARED_APPS is missing required apps for tenant bootstrapping: "
            f"{', '.join(missing_shared_apps)}. "
            "customers.CRTenant depends on service.OwnerUser, so both apps must "
            "exist in the public schema before customers migrations run."
        )

    if 'core' not in TENANT_APPS:
        raise ImproperlyConfigured(
            "TENANT_APPS must include 'core' so tenant-specific data is migrated "
            "into each tenant schema."
        )

    if 'service' not in TENANT_APPS:
        raise ImproperlyConfigured(
            "TENANT_APPS must include 'service' so service tables stay available "
            "inside tenant schemas as well as the public schema."
        )


validate_tenant_app_layout()

if USE_TENANT_INFRA:
    INSTALLED_APPS = build_installed_apps(SHARED_APPS, TENANT_APPS)
else:
    INSTALLED_APPS = build_installed_apps(LOCAL_APPS)


# ============================================================
# CLOUDINARY CONFIGURATION (For Static Images)
# ============================================================

import cloudinary
import cloudinary.uploader
import cloudinary.api

# The cloud name is a public account identifier already used by site templates.
# Keep static image URLs working in local environments that omit this optional
# environment variable; an explicitly configured deployment value still wins.
CLOUDINARY_CLOUD_NAME = os.getenv('CLOUDINARY_CLOUD_NAME') or 'dcpqnmdas'

cloudinary.config(
    cloud_name=CLOUDINARY_CLOUD_NAME,
    api_key=os.getenv('CLOUDINARY_API_KEY'),
    api_secret=os.getenv('CLOUDINARY_API_SECRET'),
)

# Cloudinary storage settings for static files
CLOUDINARY_STORAGE = {
    "CLOUDINARY_CLOUD_NAME": CLOUDINARY_CLOUD_NAME,
    "CLOUDINARY_API_KEY": os.getenv('CLOUDINARY_API_KEY'),
    "CLOUDINARY_API_SECRET": os.getenv('CLOUDINARY_API_SECRET'),
    "STATIC_TAG": "ring0",
}


# ============================================================
# MIDDLEWARE - django-tenants middleware is REQUIRED
# ============================================================

MIDDLEWARE = [
    'mysite.catalogue_diagnostic_middleware.CatalogueDiagnosticMiddleware',
    'mysite.exam_pdf_middleware.ExamPDFDiagnosticMiddleware',
    'mysite.operational_middleware.OperationalEndpointMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'mysite.middleware.SafeSessionMiddleware',
    'mysite.tenant_middleware.TenantMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# Keep the examination PDF stage events and tracebacks searchable in platform logs.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'exam_pdf_console': {'class': 'logging.StreamHandler'},
    },
    'loggers': {
        'core.catalogue': {
            'handlers': ['exam_pdf_console'],
            'level': 'INFO',
            'propagate': False,
        },
        'mysite.exams.pdf': {
            'handlers': ['exam_pdf_console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

if USE_TENANT_INFRA:
    # Keep operational endpoints such as /healthz/ and /internal/ routes
    # ahead of tenant resolution so they do not trigger tenant schema queries.
    MIDDLEWARE.insert(2, 'django_tenants.middleware.main.TenantMainMiddleware')


# ============================================================
# DJANGO-TENANTS ROUTERS - REQUIRED!
# ============================================================

DATABASE_ROUTERS = (
    ('django_tenants.routers.TenantSyncRouter',) if USE_TENANT_INFRA else ()
)


# ============================================================
# TENANT CONFIGURATION
# ============================================================

TENANT_MODEL = 'customers.CRTenant'


# ============================================================
# PRODUCTION SECURITY SETTINGS
# ============================================================

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
TENANT_DOMAIN_MODEL = 'customers.Domain'

if USE_TENANT_INFRA:
    # Schema that holds shared data (public schema)
    PUBLIC_SCHEMA_NAME = 'public'
    PUBLIC_SCHEMA_URLCONF = 'mysite.urls'
    SHOW_PUBLIC_IF_NO_TENANT_FOUND = True

    # Default tenant domain protocol
    DEFAULT_DOMAIN_PROTOCOL = 'https'

    # Auto-create schema when tenant is created
    TENANT_AUTO_CREATE_SCHEMA = True
    TENANT_AUTO_DROP_SCHEMA = False  # NEVER auto-drop in production!


# ============================================================
# OTHER SETTINGS
# ============================================================

ROOT_URLCONF = 'mysite.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [
            BASE_DIR / 'templates',
            BASE_DIR / 'mysite' / 'templates',
        ],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'core.context_processors.cloudinary_urls',
            ],
        },
    },
]

WSGI_APPLICATION = 'mysite.wsgi.application'
ASGI_APPLICATION = 'mysite.asgi.application'


# Cache settings
# Redis is mandatory in production because cache-backed sessions and API cache
# invalidation must be shared by every Gunicorn worker and application instance.
REDIS_URL = os.getenv('REDIS_URL')

if not DEBUG and not REDIS_URL:
    raise ImproperlyConfigured("REDIS_URL must be set when DJANGO_DEBUG is false.")

if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': REDIS_URL,
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                'IGNORE_EXCEPTIONS': False,
            },
            'TIMEOUT': int(os.getenv('DJANGO_CACHE_TIMEOUT', '300')),
        }
    }
else:
    # LocMemCache is intentionally limited to development and tests.
    CACHES = {
        'default': {
            'BACKEND': os.getenv('DJANGO_CACHE_BACKEND', 'django.core.cache.backends.locmem.LocMemCache'),
            'LOCATION': os.getenv('DJANGO_CACHE_LOCATION', 'ring0-api-cache'),
            'TIMEOUT': int(os.getenv('DJANGO_CACHE_TIMEOUT', '300')),
        }
    }

RING0_API_CACHE_TTL = int(os.getenv('RING0_API_CACHE_TTL', '20'))

# Bound workbook parsing work without silently dropping rows. Workbooks beyond
# these limits return a validation error and can be processed after splitting
# or an explicit deployment configuration change.
EXAM_PDF_MAX_WORKSHEETS = int(os.getenv('EXAM_PDF_MAX_WORKSHEETS', '50'))
EXAM_PDF_MAX_WORKSHEET_ROWS = int(os.getenv('EXAM_PDF_MAX_WORKSHEET_ROWS', '50000'))
EXAM_PDF_MAX_WORKSHEET_COLUMNS = int(os.getenv('EXAM_PDF_MAX_WORKSHEET_COLUMNS', '512'))
EXAM_PDF_MAX_WORKSHEET_CELLS = int(os.getenv('EXAM_PDF_MAX_WORKSHEET_CELLS', '2000000'))

# Realtime uses Redis in production and an isolated in-memory layer for local
# development. This is independent from the HTTP cache configuration above.
REALTIME_MAX_SOCKETS_PER_USER = int(os.getenv('REALTIME_MAX_SOCKETS_PER_USER', '5'))
REALTIME_MAX_SOCKETS_TOTAL = int(os.getenv('REALTIME_MAX_SOCKETS_TOTAL', '100'))
REALTIME_HEARTBEAT_SECONDS = int(os.getenv('REALTIME_HEARTBEAT_SECONDS', '25'))
REALTIME_IDLE_SECONDS = int(os.getenv('REALTIME_IDLE_SECONDS', '75'))
REALTIME_CONNECTION_WINDOW_SECONDS = int(os.getenv('REALTIME_CONNECTION_WINDOW_SECONDS', '60'))
REALTIME_CONNECTION_LIMIT = int(os.getenv('REALTIME_CONNECTION_LIMIT', '20'))
REALTIME_ACCESS_CACHE_SECONDS = int(os.getenv('REALTIME_ACCESS_CACHE_SECONDS', '60'))

if REDIS_URL:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {'hosts': [REDIS_URL]},
        }
    }
else:
    CHANNEL_LAYERS = {
        'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}
    }


# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True


# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

STATICFILES_DIRS = [
    BASE_DIR / 'static',
    # The browser-local timetable demo helper is maintained with the project
    # package rather than a Django app's static directory; register it so
    # collectstatic can build its manifest entry in production.
    BASE_DIR / 'mysite' / 'static',
]

STATICFILES_FINDERS = [
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'django.contrib.staticfiles.finders.AppDirectoriesFinder',
]

STORAGES = {
    'default': {
        'BACKEND': 'cloudinary_storage.storage.MediaCloudinaryStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}


# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'


# Login URLs
LOGIN_URL = 'service:login'
LOGIN_REDIRECT_URL = 'service:owner_dashboard'
LOGOUT_REDIRECT_URL = 'service:welcome'


# Session settings
SESSION_COOKIE_AGE = int(os.getenv('DJANGO_SESSION_COOKIE_AGE', str(60 * 60 * 24 * 7)))
SESSION_COOKIE_NAME = 'ring0_session'
# Refresh the session only when it changes. This prevents read-only requests
# (including API polling) from writing a session row on every response.
SESSION_SAVE_EVERY_REQUEST = False
# Production uses the shared cache configured above; tests may override this
# setting to retain database-backed test sessions where required.
SESSION_ENGINE = os.getenv('DJANGO_SESSION_ENGINE', 'django.contrib.sessions.backends.cache')
SESSION_CACHE_ALIAS = 'default'
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SAMESITE = 'Lax'


# CSRF settings
CSRF_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_HTTPONLY = False
CSRF_USE_SESSIONS = False
CSRF_COOKIE_SAMESITE = 'Lax'
CSRF_FAILURE_VIEW = 'mysite.mysite.csrf.csrf_failure'


# Security settings
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'
SECURE_SSL_REDIRECT = env_bool('DJANGO_SECURE_SSL_REDIRECT', default=not DEBUG)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
# Render proxies connect to the web process locally.  Only a request received
# from one of these configured peers may use X-Forwarded-For for rate limits.
# Deployments with another proxy must set this explicitly; direct clients can
# never select their own rate-limit bucket through that header.
TRUSTED_PROXY_IPS = tuple(env_list('DJANGO_TRUSTED_PROXY_IPS', '127.0.0.1,::1'))
SECURE_HSTS_SECONDS = int(os.getenv('DJANGO_SECURE_HSTS_SECONDS', '31536000' if not DEBUG else '0'))
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool('DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS', default=not DEBUG)
SECURE_HSTS_PRELOAD = env_bool('DJANGO_SECURE_HSTS_PRELOAD', default=not DEBUG)
