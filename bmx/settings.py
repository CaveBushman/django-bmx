from pathlib import Path
import os
import sys
import logging
from django.utils.translation import gettext_lazy as _
from bmx.logging_config import build_logging_config
from bmx.observability import initialize_sentry

try:
    from django.utils.csp import CSP
except ImportError:
    class CSP:
        SELF = "'self'"
        NONE = "'none'"
        REPORT_SAMPLE = "'report-sample'"
        UNSAFE_INLINE = "'unsafe-inline'"

try:
    from decouple import config
except ImportError:
    def config(name, default="", cast=str):
        value = os.environ.get(name, default)
        if cast is bool:
            return str(value).lower() in {"1", "true", "yes", "on"}
        return cast(value) if cast and value != "" else value


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
LOG_DIR = BASE_DIR / "logs"
os.makedirs(LOG_DIR, exist_ok=True)
HOMEPAGE_DATA_CACHE_SECONDS = 300
SITEMAP_CACHE_SECONDS = 900
AVATAR_REQUEST_EXPIRATION_DAYS = 30
AVATAR_FINAL_IMAGE_SIZE = 512
AVATAR_FINAL_IMAGE_QUALITY = 86

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/3.1/howto/deploymentpyt/checklist/


def config_bool(name, default=False):
    raw_value = config(name, default=default)
    if isinstance(raw_value, bool):
        return raw_value

    normalized = str(raw_value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "debug", "development", "dev"}:
        return True
    if normalized in {"0", "false", "no", "off", "release", "prod", "production"}:
        return False
    return bool(raw_value)


def config_list(name, default=""):
    raw_value = config(name, default=default)
    if isinstance(raw_value, (list, tuple)):
        return [str(item).strip() for item in raw_value if str(item).strip()]
    return [item.strip() for item in str(raw_value).split(",") if item.strip()]


def config_float(name, default=0.0):
    return config(name, default=default, cast=float)


def config_first(names, default=""):
    for name in names:
        value = config(name, default="")
        if value not in ("", None):
            return value
    return default


# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config_bool("DEBUG", default=False)
MANAGEMENT_COMMAND = sys.argv[1] if len(sys.argv) > 1 else ""
SUPPRESS_LOCMEM_CACHE_WARNING_COMMANDS = {
    "check",
    "collectstatic",
    "makemigrations",
    "migrate",
    "shell",
    "test",
}
RUNNING_TESTS = MANAGEMENT_COMMAND == "test" or any(arg.endswith("pytest") for arg in sys.argv)
SUPPRESS_LOCMEM_CACHE_WARNING = MANAGEMENT_COMMAND in SUPPRESS_LOCMEM_CACHE_WARNING_COMMANDS

DEFAULT_ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "[::1]",
    "testserver",
    "czechbmx.cz",
    "www.czechbmx.cz",
]
ALLOWED_HOSTS = config_list("ALLOWED_HOSTS", default=",".join(DEFAULT_ALLOWED_HOSTS))

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config("SECRET_KEY")
OPENAI_API_KEY = config("OPENAI_API_KEY")

STRIPE_LIVE_MODE = config_bool("STRIPE_LIVE_MODE", default=not DEBUG)

# STRIPE KEYS
if STRIPE_LIVE_MODE:
    STRIPE_PUBLIC_KEY = config_first(["STRIPE_LIVE_PUBLIC_KEY", "STRIPE_PUBLIC_KEY"])
    STRIPE_SECRET_KEY = config_first(["STRIPE_LIVE_SECRET_KEY", "STRIPE_SECRET_KEY"])
    STRIPE_ENDPOINT_SECRET = config_first(
        ["STRIPE_LIVE_ENDPOINT_SECRET", "STRIPE_ENDPOINT_SECRET_LIVE", "STRIPE_ENDPOINT_SECRET"]
    )
    STRIPE_ENDPOINT_SECRETS = config_list(
        "STRIPE_LIVE_ENDPOINT_SECRETS",
        default=config(
            "STRIPE_ENDPOINT_SECRETS",
            default=STRIPE_ENDPOINT_SECRET,
        ),
    )
else:
    STRIPE_PUBLIC_KEY = config_first(["STRIPE_TEST_PUBLIC_KEY", "STRIPE_PUBLIC_KEY_TEST"])
    STRIPE_SECRET_KEY = config_first(["STRIPE_TEST_SECRET_KEY", "STRIPE_SECRET_KEY_TEST"])
    STRIPE_ENDPOINT_SECRET = config_first(
        ["STRIPE_TEST_ENDPOINT_SECRET", "STRIPE_ENDPOINT_SECRET_TEST", "STRIPE_ENDPOINT_SECRET"]
    )
    STRIPE_ENDPOINT_SECRETS = config_list(
        "STRIPE_TEST_ENDPOINT_SECRETS",
        default=config(
            "STRIPE_ENDPOINT_SECRETS",
            default=STRIPE_ENDPOINT_SECRET,
        ),
    )

# Application definition

INSTALLED_APPS = [
    #'material',
    #'material.admin',
    "django_cleanup.apps.CleanupConfig",
    "jazzmin",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",

    # 3rd party
    "django_celery_results",
    "corsheaders",
    "rest_framework",
    "rest_framework.authtoken",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "django_filters",
    "drf_spectacular",
    "ckeditor",
    "django_ckeditor_5",
    "tailwind",
    "theme",
    "import_export",
    "django_crontab",

    # My app
    "rider",
    "event",
    "api",
    "club",
    "news",
    "ranking",
    "commissar",
    "accounts",
    "admin_stats",
    'finance',
    "todo",
    "eshop",
    "ai_agent",
]


MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Statické soubory se obslouží hned, bez session/CSRF/auth middlewaru.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "bmx.middleware.RequestIDMiddleware",
    "bmx.middleware.XRobotsTagMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "admin_stats.middleware.VisitMiddleware",
]

ROOT_URLCONF = "bmx.urls"
CSRF_FAILURE_VIEW = "bmx.views.csrf_failure_view"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": ["theme/templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "bmx.context_processors.navbar_context",
                "bmx.context_processors.seo_context",
            ],
        },
    },
]

# Tailwind settings
TAILWIND_APP_NAME = "theme"
TAILWIND_CSS_PATH = "css/dist/styles.css"
INTERNAL_IPS = [
    "127.0.0.1",
]

WSGI_APPLICATION = "bmx.wsgi.application"

# ---------------------------------------------------------------------------
# Cache
# Lokálně: LocMemCache (výchozí).
# Na serveru nastav REDIS_URL=redis://127.0.0.1:6379/1 v .env
# ---------------------------------------------------------------------------
# Testy Redis nepoužívají: paralelní workery by sdílely klíče cache (např. počítadla
# pokusů přihlášení) a zapisovaly by do cache vývojového serveru. Stejně jako v CI.
REDIS_URL = "" if RUNNING_TESTS else config("REDIS_URL", default="")

if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": REDIS_URL,
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                "SOCKET_CONNECT_TIMEOUT": 5,
                "SOCKET_TIMEOUT": 5,
                "IGNORE_EXCEPTIONS": True,
            },
            "TIMEOUT": 300,
            "KEY_PREFIX": "bmx",
        }
    }
    # Session se čte z Redisu, DB zůstává zálohou (stávající přihlášení platí dál).
    SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "TIMEOUT": 300,
            "KEY_PREFIX": "bmx",
        }
    }

CACHE_TTL_SHORT  = 60        # 1 min  – dynamická data (přihlášky, výsledky)
CACHE_TTL_MEDIUM = 5 * 60   # 5 min  – žebříček, výsledky
CACHE_TTL_LONG   = 30 * 60  # 30 min – seznam závodů, zprávy, klub

# Celery
# Na serveru nastav REDIS_URL (sdílí se s cache) nebo CELERY_BROKER_URL zvlášť
# ---------------------------------------------------------------------------
CELERY_BROKER_URL         = config("CELERY_BROKER_URL", default=REDIS_URL or "redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND     = config("CELERY_RESULT_BACKEND", default=REDIS_URL or "redis://127.0.0.1:6379/0")
CELERY_TASK_SERIALIZER    = "json"
CELERY_RESULT_SERIALIZER  = "json"
CELERY_ACCEPT_CONTENT     = ["json"]
CELERY_TIMEZONE           = "Europe/Prague"
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_ACKS_LATE     = True
# Ve vývoji bez Redis brokeru spouštíme tasky synchronně (eager mode).
# V produkci nastav CELERY_TASK_ALWAYS_EAGER=False nebo jen nechej default.
CELERY_TASK_ALWAYS_EAGER  = config("CELERY_TASK_ALWAYS_EAGER", default=not bool(REDIS_URL), cast=bool)

# Periodické úlohy: buď systémový cron (django-crontab, výchozí), nebo Celery beat.
# Když je USE_CELERY_BEAT=True, vyprázdníme CRONJOBS (níže), aby úlohy neběžely
# dvakrát. Beat schedule je v CELERY_BEAT_SCHEDULE.
USE_CELERY_BEAT = config("USE_CELERY_BEAT", default=False, cast=bool)

from celery.schedules import crontab as _celery_crontab

CELERY_BEAT_SCHEDULE = {
    "valid-licence": {"task": "bmx.valid_licence", "schedule": _celery_crontab(minute=0, hour="*/6")},
    "renew-rider-stats": {"task": "bmx.renew_rider_stats_subscriptions", "schedule": _celery_crontab(minute=0, hour=2)},
    "renew-trainer-club": {"task": "bmx.renew_trainer_club_subscriptions", "schedule": _celery_crontab(minute=15, hour=2)},
    "renew-mobile-app": {"task": "bmx.renew_mobile_app_subscriptions", "schedule": _celery_crontab(minute=30, hour=2)},
    "run-ai-agent": {"task": "bmx.run_ai_agent", "schedule": _celery_crontab(minute=0, hour=3)},
    "backup-database": {"task": "bmx.backup_database", "schedule": _celery_crontab(minute=0, hour=4)},
    "check-sqlite-integrity": {"task": "bmx.check_sqlite_integrity", "schedule": _celery_crontab(minute=30, hour=4, day_of_week=0)},
    "prune-old-visits": {"task": "bmx.prune_old_visits", "schedule": _celery_crontab(minute=45, hour=3, day_of_month=1)},
    "optimize-sqlite": {"task": "bmx.optimize_sqlite", "schedule": _celery_crontab(minute=0, hour=5)},
    "check-entry-integrity": {"task": "bmx.check_entry_integrity", "schedule": _celery_crontab(minute=15, hour=5, day_of_week=0)},
    "sync-event-control": {"task": "bmx.sync_event_control", "schedule": _celery_crontab(minute=30, hour=1)},
    "resolve-eshop-payments": {"task": "bmx.resolve_eshop_payments", "schedule": _celery_crontab(minute="*/15")},
    "publish-due-news": {"task": "bmx.publish_due_news", "schedule": _celery_crontab(minute="*/5")},
    "clear-sessions": {"task": "bmx.clear_sessions", "schedule": _celery_crontab(minute=50, hour=3)},
}

# Přechod na BIKODY.COM (viz bmx/bikody_transition.py): od tohoto dne se na
# závody přihlašuje a prémiové statistiky předplácí na bikody.com.
WEB_REGISTRATION_END_DATE = config("WEB_REGISTRATION_END_DATE", default="2027-01-01")
BIKODY_URL = config("BIKODY_URL", default="https://bikody.com")
# Poslední den, kdy lze dobít kredit (kredity se ruší, zůstatky se vrací).
CREDIT_TOPUP_LAST_DATE = config("CREDIT_TOPUP_LAST_DATE", default="2026-10-30")

# DeepL překlad článků
# Nastav DEEPL_API_KEY v .env — bez klíče se použije Google Translate záloha
DEEPL_API_KEY = config("DEEPL_API_KEY", default="")

# ---------------------------------------------------------------------------
# BMX Event Control / Event Control Admin
# ---------------------------------------------------------------------------
# Příchozí směr: centrální Event Control Admin si přes API čte jezdce a kluby
# (master data webu). Bez nastavených údajů jsou tyto endpointy nedostupné.
EVENT_CONTROL_CENTRAL_USERNAME = config("EVENT_CONTROL_CENTRAL_USERNAME", default="")
EVENT_CONTROL_CENTRAL_PASSWORD = config("EVENT_CONTROL_CENTRAL_PASSWORD", default="")

# Odchozí směr: web si stahuje centrálně založené jezdce a kluby.
# Bez EVENT_CONTROL_ADMIN_URL je synchronizace vypnutá (cron úloha jen zaloguje).
EVENT_CONTROL_ADMIN_URL = config("EVENT_CONTROL_ADMIN_URL", default="")
EVENT_CONTROL_ADMIN_USERNAME = config("EVENT_CONTROL_ADMIN_USERNAME", default="")
EVENT_CONTROL_ADMIN_PASSWORD = config("EVENT_CONTROL_ADMIN_PASSWORD", default="")
EVENT_CONTROL_ADMIN_TIMEOUT = config("EVENT_CONTROL_ADMIN_TIMEOUT", default=30, cast=int)
EVENT_CONTROL_ADMIN_PAGE_SIZE = config("EVENT_CONTROL_ADMIN_PAGE_SIZE", default=500, cast=int)

AUTH_USER_MODEL = "accounts.Account"

# Database
# https://docs.djangoproject.com/en/3.1/ref/settings/#databases

# IMMEDIATE: transakce si zamkne zápis hned při BEGIN. Na SQLite je
# select_for_update() no-op, takže bez toho by dvě souběžné finanční operace
# (platba z kreditu, storno) mohly číst stejný zůstatek a obě zapsat.
SQLITE_OPTIONS = {"timeout": 20, "transaction_mode": "IMMEDIATE"}
if not RUNNING_TESTS:
    SQLITE_OPTIONS["init_command"] = (
        "PRAGMA journal_mode=WAL; "
        "PRAGMA synchronous=NORMAL; "
        "PRAGMA cache_size=-64000; "
        "PRAGMA temp_store=MEMORY; "
        "PRAGMA mmap_size=268435456;"
    )

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # V Dockeru míří SQLITE_PATH do sdíleného volume (viz docker-compose.yml).
        "NAME": config("SQLITE_PATH", default=str(BASE_DIR / "db.sqlite3")),
        "CONN_MAX_AGE": 0,  # SQLite: musí být 0 (nepodporuje sdílené persistent connections). Při migraci na Postgres nastavit 300.
        "OPTIONS": SQLITE_OPTIONS,
    }
}

# Password validation
# https://docs.djangoproject.com/en/3.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",},
]

# Internationalization
# https://docs.djangoproject.com/en/3.1/topics/i18n/

LANGUAGES = [
    ("cs", _("Czech")),
    ("en", _("English")),
    ("de", _("German")),
    ("sk", _("Slovak")),
    ("es", _("Spanish")),
    ("it", _("Italian")),
    ("fr", _("French")),
    ("pl", _("Polish")),
    ("hu", _("Hungarian")),
]

LANGUAGE_CODE = "cs"  # Nastav na češtinu

TIME_ZONE = "Europe/Prague"

USE_I18N = True

LOCALE_PATHS = [
    BASE_DIR / "locale",
]

USE_TZ = True

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/3.1/howto/static-files/

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

STATIC_URL = "static/"
STATICFILES_DIRS = [os.path.join(BASE_DIR, "static")]
STATIC_ROOT = os.path.join(BASE_DIR, "staticfiles")
# Autorefresh skenuje soubory při každém požadavku — jen pro vývoj.
WHITENOISE_AUTOREFRESH = DEBUG

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "bmx.storage.RobustManifestStorage",
    },
}

# V testech používej ne-manifest storage, aby {% static %} vracel nehashované
# názvy deterministicky (nezávisle na tom, zda lokálně existuje staticfiles.json).
# Bez toho šablonové testy (assertContains "js/base.js") selžou po collectstatic.
if RUNNING_TESTS:
    STORAGES["staticfiles"]["BACKEND"] = "django.contrib.staticfiles.storage.StaticFilesStorage"

MEDIA_URL = "/media/"
MEDIA_ROOT = os.path.join(BASE_DIR, "media")

GEOIP_PATH = BASE_DIR / "geoip"

REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.DjangoModelPermissionsOrAnonReadOnly"
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "30/minute",
        "user": "300/minute",
        "login": "5/minute",
        # BMX Event Control se během závodu dotazuje na startovní listinu opakovaně.
        "event_control": "120/minute",
        # Ověření licence vrací osobní údaje z ČSC — brání hromadnému stahování.
        "licence_lookup": "20/hour",
        # MCP server (api/mcp_server.py) — veřejná data pro AI asistenty.
        "mcp": config("MCP_RATE", default="120/minute"),
    },

    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Jednotný tvar chyb: ke každé chybové odpovědi přidá klíč "error" (string).
    "EXCEPTION_HANDLER": "api.exceptions.api_exception_handler",
}

from datetime import timedelta



SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Czech BMX API",
    "DESCRIPTION": "API pro mobilní aplikaci Czech BMX",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
}

DEFAULT_CORS_ALLOWED_ORIGINS = ["http://localhost:3000", "http://localhost:8081"]
CORS_ALLOWED_ORIGINS = config_list(
    "CORS_ALLOWED_ORIGINS",
    default=",".join(DEFAULT_CORS_ALLOWED_ORIGINS),
)
CORS_ALLOW_CREDENTIALS = True

BASE_CSP_POLICY = {
    "default-src": [CSP.SELF],
    "base-uri": [CSP.SELF],
    "object-src": [CSP.NONE],
    "frame-ancestors": [CSP.SELF],
    "form-action": [CSP.SELF],
    "script-src": [
        CSP.SELF,
        CSP.REPORT_SAMPLE,
        "https://js.stripe.com",
        "https://code.jquery.com",
        "https://unpkg.com",
        "https://cdn.jsdelivr.net",
        "https://cdnjs.cloudflare.com",
        "https://www.googletagmanager.com",
        "https://www.google-analytics.com",
    ],
    "style-src": [
        CSP.SELF,
        CSP.UNSAFE_INLINE,
        "https://unpkg.com",
        "https://cdn.jsdelivr.net",
        "https://cdnjs.cloudflare.com",
        "https://netdna.bootstrapcdn.com",
    ],
    "img-src": [
        CSP.SELF,
        "data:",
        "blob:",
        "https:",
    ],
    "font-src": [
        CSP.SELF,
        "data:",
        "https://cdnjs.cloudflare.com",
        "https://cdn.jsdelivr.net",
        "https://netdna.bootstrapcdn.com",
    ],
    "connect-src": [
        CSP.SELF,
        "https://www.google-analytics.com",
        "https://analytics.google.com",
        "https://api.stripe.com",
        "https://js.stripe.com",
    ],
    "frame-src": [
        CSP.SELF,
        "https://js.stripe.com",
        "https://hooks.stripe.com",
        "https://www.google.com",
    ],
    "media-src": [
        CSP.SELF,
        "blob:",
    ],
    "worker-src": [
        CSP.SELF,
        "blob:",
    ],
    "report-uri": ["/csp-report/"],
}

CSP_ENFORCE = config_bool("CSP_ENFORCE", default=False)
if CSP_ENFORCE:
    SECURE_CSP = BASE_CSP_POLICY
else:
    SECURE_CSP_REPORT_ONLY = BASE_CSP_POLICY

DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

LOGIN_REDIRECT_URL = "accounts:login"
LOGOUT_REDIRECT_URL = "accounts:logout"

if DEBUG:
    # V lokálním vývoji vždy generuj HTTP URL, i když v env zůstalo produkční nastavení.
    YOUR_DOMAIN = config("YOUR_DOMAIN", default="http://localhost:8000")
else:
    YOUR_DOMAIN = config(
        "YOUR_DOMAIN",
        default="https://czechbmx.cz" if STRIPE_LIVE_MODE else "http://localhost:8000",
    )

# MCP server: kromě vlastní domény povolené hodnoty hlavičky Origin (prohlížečové
# klienty). Klienti mimo prohlížeč Origin neposílají a projdou vždy.
MCP_ALLOWED_ORIGINS = config("MCP_ALLOWED_ORIGINS", default="", cast=lambda v: [o.strip() for o in v.split(",") if o.strip()])
DEFAULT_CSRF_TRUSTED_ORIGINS = [YOUR_DOMAIN] if YOUR_DOMAIN.startswith(("http://", "https://")) else []
CSRF_TRUSTED_ORIGINS = config_list(
    "CSRF_TRUSTED_ORIGINS",
    default=",".join(DEFAULT_CSRF_TRUSTED_ORIGINS),
)

# V testech vypnuto — testovací klient běží přes HTTP, jinak by SECURE_SSL_REDIRECT
# vracel 301 u všech requestů (a secure cookies by nešly přenést).
ENABLE_HTTPS_SECURITY = config_bool("ENABLE_HTTPS_SECURITY", default=not DEBUG) and not RUNNING_TESTS

if ENABLE_HTTPS_SECURITY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    CSRF_COOKIE_SECURE = True
    CSRF_COOKIE_HTTPONLY = True
    SECURE_SSL_REDIRECT = config_bool("SECURE_SSL_REDIRECT", default=not DEBUG)
    if config_bool("SECURE_HSTS_ENABLE", default=not DEBUG):
        SECURE_HSTS_SECONDS = config("SECURE_HSTS_SECONDS", default=31536000, cast=int)
        SECURE_HSTS_INCLUDE_SUBDOMAINS = config_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", default=True)
        SECURE_HSTS_PRELOAD = config_bool("SECURE_HSTS_PRELOAD", default=True)

# email setting
EMAIL_HOST = config("EMAIL_HOST", default="smtp.seznam.cz")
EMAIL_PORT = config("EMAIL_PORT", default=465, cast=int)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=False, cast=bool)
EMAIL_USE_SSL = config("EMAIL_USE_SSL", default=True, cast=bool)
DEFAULT_FROM_EMAIL = config("DEFAULT_FROM_EMAIL", default="noreply@czechbmx.cz")
ACCOUNT_PENDING_ACTIVATION_MAX_AGE_DAYS = config("ACCOUNT_PENDING_ACTIVATION_MAX_AGE_DAYS", default=7, cast=int)

APP_LOG_LEVEL = str(config("APP_LOG_LEVEL", default="INFO")).upper()
AUDIT_LOG_LEVEL = str(config("AUDIT_LOG_LEVEL", default="INFO")).upper()
ROOT_LOG_LEVEL = str(config("ROOT_LOG_LEVEL", default="ERROR")).upper()
LOG_AS_JSON = config_bool("LOG_AS_JSON", default=not DEBUG)

SENTRY_DSN = config("SENTRY_DSN", default="")
SENTRY_ENABLED = config_bool("SENTRY_ENABLED", default=not DEBUG)
SENTRY_ENVIRONMENT = config(
    "SENTRY_ENVIRONMENT",
    default="development" if DEBUG else "production",
)
SENTRY_RELEASE = config(
    "SENTRY_RELEASE",
    default=config_first(
        [
            "RENDER_GIT_COMMIT",
            "RAILWAY_GIT_COMMIT_SHA",
            "GITHUB_SHA",
            "SOURCE_VERSION",
            "COMMIT_SHA",
            "GIT_COMMIT",
        ]
    ),
)
SENTRY_TRACES_SAMPLE_RATE = config_float("SENTRY_TRACES_SAMPLE_RATE", default=0.15)
SENTRY_PROFILES_SAMPLE_RATE = config_float("SENTRY_PROFILES_SAMPLE_RATE", default=0.0)
SENTRY_SEND_DEFAULT_PII = config_bool("SENTRY_SEND_DEFAULT_PII", default=False)
SENTRY_MAX_BREADCRUMBS = config("SENTRY_MAX_BREADCRUMBS", default=50, cast=int)
SENTRY_LOG_LEVEL = str(config("SENTRY_LOG_LEVEL", default="INFO")).upper()
SENTRY_EVENT_LEVEL = str(config("SENTRY_EVENT_LEVEL", default="ERROR")).upper()
SENTRY_HEALTHCHECK_PATHS = set(
    config_list("SENTRY_HEALTHCHECK_PATHS", default="/healthz,/readyz,/csp-report")
)

initialize_sentry(
    dsn=SENTRY_DSN,
    enabled=SENTRY_ENABLED,
    environment=SENTRY_ENVIRONMENT,
    release=SENTRY_RELEASE,
    traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
    profiles_sample_rate=SENTRY_PROFILES_SAMPLE_RATE,
    send_default_pii=SENTRY_SEND_DEFAULT_PII,
    max_breadcrumbs=SENTRY_MAX_BREADCRUMBS,
    log_level=getattr(logging, SENTRY_LOG_LEVEL, logging.INFO),
    event_level=getattr(logging, SENTRY_EVENT_LEVEL, logging.ERROR),
    healthcheck_paths=SENTRY_HEALTHCHECK_PATHS,
    debug=DEBUG,
    stripe_live_mode=STRIPE_LIVE_MODE,
)

FORM_PROTECTION = {
    "signup": {
        "min_fill_seconds": config("SIGNUP_MIN_FILL_SECONDS", default=3, cast=int),
        "rate_limit_window_seconds": config("SIGNUP_RATE_LIMIT_WINDOW_SECONDS", default=900, cast=int),
        "rate_limit_max_attempts": config("SIGNUP_RATE_LIMIT_MAX_ATTEMPTS", default=5, cast=int),
        "captcha_after_attempts": config("SIGNUP_CAPTCHA_AFTER_ATTEMPTS", default=2, cast=int),
    },
    "signin": {
        "min_fill_seconds": config("SIGNIN_MIN_FILL_SECONDS", default=1, cast=int),
        "rate_limit_window_seconds": config("SIGNIN_RATE_LIMIT_WINDOW_SECONDS", default=900, cast=int),
        "rate_limit_max_attempts": config("SIGNIN_RATE_LIMIT_MAX_ATTEMPTS", default=10, cast=int),
        "captcha_after_attempts": config("SIGNIN_CAPTCHA_AFTER_ATTEMPTS", default=3, cast=int),
    },
    "password_reset": {
        "min_fill_seconds": config("PASSWORD_RESET_MIN_FILL_SECONDS", default=1, cast=int),
        "rate_limit_window_seconds": config("PASSWORD_RESET_RATE_LIMIT_WINDOW_SECONDS", default=900, cast=int),
        "rate_limit_max_attempts": config("PASSWORD_RESET_RATE_LIMIT_MAX_ATTEMPTS", default=5, cast=int),
        "captcha_after_attempts": config("PASSWORD_RESET_CAPTCHA_AFTER_ATTEMPTS", default=2, cast=int),
    },
    "activation_resend": {
        "min_fill_seconds": config("ACTIVATION_RESEND_MIN_FILL_SECONDS", default=1, cast=int),
        "rate_limit_window_seconds": config("ACTIVATION_RESEND_RATE_LIMIT_WINDOW_SECONDS", default=900, cast=int),
        "rate_limit_max_attempts": config("ACTIVATION_RESEND_RATE_LIMIT_MAX_ATTEMPTS", default=5, cast=int),
        "captcha_after_attempts": config("ACTIVATION_RESEND_CAPTCHA_AFTER_ATTEMPTS", default=2, cast=int),
    },
    "rider_request": {
        "min_fill_seconds": config("RIDER_REQUEST_MIN_FILL_SECONDS", default=3, cast=int),
        "rate_limit_window_seconds": config("RIDER_REQUEST_RATE_LIMIT_WINDOW_SECONDS", default=900, cast=int),
        "rate_limit_max_attempts": config("RIDER_REQUEST_RATE_LIMIT_MAX_ATTEMPTS", default=5, cast=int),
        "captcha_after_attempts": config("RIDER_REQUEST_CAPTCHA_AFTER_ATTEMPTS", default=2, cast=int),
    },
}

CKEDITOR_CONFIGS = {
    "default": {
        "toolbar_Full": [
            [
                "Styles",
                "Format",
                "Bold",
                "Italic",
                "Underline",
                "Strike",
                "SpellChecker",
                "Undo",
                "Redo",
            ],
            ["Link", "Unlink", "Anchor"],
            ["Image", "Flash", "Table", "HorizontalRule"],
            ["TextColor", "BGColor"],
            ["Smiley", "SpecialChar"],
            ["Source"],
            ["JustifyLeft", "JustifyCenter", "JustifyRight", "JustifyBlock"],
            ["NumberedList", "BulletedList"],
            ["Indent", "Outdent"],
            ["Maximize"],
        ],
        "extraPlugins": "justify,liststyle,indent",
    },
}

CKEDITOR_5_CONFIGS = {
    "event_proposition": {
        "toolbar": {
            "items": [
                "heading",
                "|",
                "bold",
                "italic",
                "link",
                "imageUpload",
                "bulletedList",
                "numberedList",
                "blockQuote",
                "|",
                "undo",
                "redo",
            ],
            "shouldNotGroupWhenFull": True,
        },
        "heading": {
            "options": [
                {"model": "paragraph", "title": "Paragraph", "class": "ck-heading_paragraph"},
                {"model": "heading2", "view": "h2", "title": "Heading 2", "class": "ck-heading_heading2"},
                {"model": "heading3", "view": "h3", "title": "Heading 3", "class": "ck-heading_heading3"},
            ]
        },
        "image": {
            "toolbar": [
                "imageTextAlternative",
                "|",
                "imageStyle:alignLeft",
                "imageStyle:alignCenter",
                "imageStyle:alignRight",
            ],
        },
        "language": "cs",
    },
    "news_content": {
        "toolbar": {
            "items": [
                "heading",
                "|",
                "bold",
                "italic",
                "link",
                "imageUpload",
                "bulletedList",
                "numberedList",
                "blockQuote",
                "|",
                "undo",
                "redo",
            ],
            "shouldNotGroupWhenFull": True,
        },
        "heading": {
            "options": [
                {"model": "paragraph", "title": "Paragraph", "class": "ck-heading_paragraph"},
                {"model": "heading2", "view": "h2", "title": "Heading 2", "class": "ck-heading_heading2"},
                {"model": "heading3", "view": "h3", "title": "Heading 3", "class": "ck-heading_heading3"},
            ]
        },
        "image": {
            "toolbar": [
                "imageTextAlternative",
                "|",
                "imageStyle:alignLeft",
                "imageStyle:alignCenter",
                "imageStyle:alignRight",
            ],
        },
        "language": "cs",
    },
}
CK_EDITOR_5_UPLOAD_FILE_VIEW_NAME = "event:proposition-editor-upload"
CKEDITOR_5_UPLOAD_FILE_TYPES = ["jpg", "jpeg", "png", "gif", "webp"]
CKEDITOR_5_MAX_FILE_SIZE = 8

# ---------------------------------------------------------------------------
# Offsite záloha SQLite na Google Drive (přes rclone)
# ---------------------------------------------------------------------------
# Cíl ve formátu "remote:cesta", např. "gdrive:bmx-zalohy". Prázdné = upload
# se přeskočí (výchozí pro lokální vývoj a CI).
OFFSITE_BACKUP_RCLONE_REMOTE = config("OFFSITE_BACKUP_RCLONE_REMOTE", default="")
# Kolik dní zůstanou zálohy na Google Drive, než se smažou.
OFFSITE_BACKUP_RETENTION_DAYS = config("OFFSITE_BACKUP_RETENTION_DAYS", default=30, cast=int)

CRONJOBS = [
    ("0 */6 * * *", "bmx.cron.valid_licence_scheduled"),
    ("0 2 * * *", "bmx.cron.renew_rider_stats_subscriptions_scheduled"),
    ("15 2 * * *", "bmx.cron.renew_trainer_club_subscriptions_scheduled"),
    ("30 2 * * *", "bmx.cron.renew_mobile_app_subscriptions_scheduled"),
    # AI agent – zpracuje čekající úkoly každý den ve 3:00
    ("0 3 * * *", "django.core.management.call_command", ["run_ai_agent"]),
    # Záloha databáze každý den ve 4:00 (SQLite, nebo PostgreSQL po budoucí migraci)
    ("0 4 * * *", "bmx.cron.backup_database_scheduled"),
    # SQLite integrity check každou neděli ve 4:30
    ("30 4 * * 0", "bmx.cron.check_sqlite_integrity_scheduled"),
    # Smazání Visit záznamů starších než 1 rok — 1. každého měsíce ve 3:45
    ("45 3 1 * *", "bmx.cron.prune_old_visits_scheduled"),
    # SQLite PRAGMA optimize každý den ve 5:00
    ("0 5 * * *", "bmx.cron.optimize_sqlite_scheduled"),
    # Kontrola osiřelých referencí Entry.rider / Result.rider každou neděli v 5:15
    ("15 5 * * 0", "bmx.cron.check_entry_integrity_scheduled"),
    # Synchronizace jezdců a klubů s Event Control Admin každý den v 1:30
    ("30 1 * * *", "bmx.cron.sync_event_control_scheduled"),
    # E-shop: dořešení propadlých plateb kartou (pojistka za webhook) každých 15 minut
    ("*/15 * * * *", "bmx.cron.resolve_eshop_payments_scheduled"),
    # Naplánované články: push notifikace a cache homepage v čase zveřejnění, každých 5 minut
    ("*/5 * * * *", "bmx.cron.publish_due_news_scheduled"),
    # Smazání expirovaných session každý den ve 3:50
    ("50 3 * * *", "django.core.management.call_command", ["clearsessions"]),
]

# Když periodiku řídí Celery beat, vyprázdni CRONJOBS, ať úlohy neběží dvakrát.
if USE_CELERY_BEAT:
    CRONJOBS = []

# ---------------------------------------------------------------------------
# AI Agent – LLM integrace (Ollama / OpenAI-compatible API)
# ---------------------------------------------------------------------------
# Ollama lokálně: AI_AGENT_BASE_URL=http://localhost:11434/v1, API_KEY prázdný
# OpenAI cloud:   AI_AGENT_BASE_URL=https://api.openai.com/v1, API_KEY=sk-...
AI_AGENT_ENABLED = config_bool("AI_AGENT_ENABLED", default=False)
AI_AGENT_BASE_URL = config("AI_AGENT_BASE_URL", default="http://localhost:11434/v1")
AI_AGENT_MODEL = config("AI_AGENT_MODEL", default="llama3.2")
AI_AGENT_API_KEY = config("AI_AGENT_API_KEY", default="")
AI_AGENT_TIMEOUT = config("AI_AGENT_TIMEOUT", default=120, cast=int)
# E-mailová oznámení – čárkou oddělený seznam adres superuserů
AI_AGENT_NOTIFY_EMAILS = config_list("AI_AGENT_NOTIFY_EMAILS", default="")

# ---------------------------------------------------------------------------
# Firebase Cloud Messaging (push notifikace do mobilní aplikace)
# Jeden z těchto dvou parametrů musí být nastaven pro aktivaci push notifikací.
#   FIREBASE_CREDENTIALS_JSON — obsah serviceAccountKey.json (raw JSON nebo base64)
#   FIREBASE_CREDENTIALS_PATH — cesta k souboru serviceAccountKey.json na disku
# Service account klíč: Firebase Console → Project Settings → Service Accounts
# ---------------------------------------------------------------------------
FIREBASE_CREDENTIALS_JSON = config("FIREBASE_CREDENTIALS_JSON", default="")
FIREBASE_CREDENTIALS_PATH = config("FIREBASE_CREDENTIALS_PATH", default="")

LOGGING = build_logging_config(
    log_dir=LOG_DIR,
    app_log_level=APP_LOG_LEVEL,
    audit_log_level=AUDIT_LOG_LEVEL,
    root_log_level=ROOT_LOG_LEVEL,
    log_as_json=LOG_AS_JSON,
    release=SENTRY_RELEASE,
    environment=SENTRY_ENVIRONMENT,
)

JAZZMIN_SETTINGS = {
    "site_title": "Django Czech BMX Admin",
    "site_header": "Django Czech BMX Admin",
    "site_brand": "BMX",
    "welcome_sign": "Welcome to the Django Czech BMX Admin",
    "topmenu_links": [
        {"name": "Home", "url": "/", "new_window": False},
        {
            "name": "Logout",
            "url": "/bmx-admin/logout/",
            "new_window": False,
        },  # Opravený odkaz na logout
    ],
    "user_menu_links": [
        {"name": "My Profile", "url": "/bmx-admin/profile/", "new_window": False},
        {
            "name": "Change Password",
            "url": "/bmx-admin/password_change/",
            "new_window": False,
        },
    ],
}

INSTALLED_APPS += ["analytical"]
GOOGLE_ANALYTICS_GTAG_PROPERTY_ID = "G-6VFMEQ1EVX"  # GA4 measurement ID

# Varování: LocMemCache nesdílí rate limity mezi Gunicorn workery.
# V produkci nastav REDIS_URL=redis://127.0.0.1:6379/1 v .env
ALLOW_LOCMEM_CACHE_IN_PRODUCTION = config_bool("ALLOW_LOCMEM_CACHE_IN_PRODUCTION", default=False)
if not DEBUG and not REDIS_URL and not SUPPRESS_LOCMEM_CACHE_WARNING and not ALLOW_LOCMEM_CACHE_IN_PRODUCTION:
    import warnings
    warnings.warn(
        "BEZPEČNOSTNÍ VAROVÁNÍ: LocMemCache nezajišťuje sdílené rate limity mezi "
        "Gunicorn workery. Nastav REDIS_URL=redis://127.0.0.1:6379/1 v produkci.",
        RuntimeWarning,
        stacklevel=2,
    )
