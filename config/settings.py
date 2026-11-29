"""PulseRoom settings."""

import os
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} must be an integer, got {raw!r}.") from exc


def env_list(name, default=""):
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


# Default off so an unset env cannot accidentally ship a debug deployment.
# Local SQLite quickstart and the test suite set DEBUG=1 explicitly.
DEBUG = env_bool("DEBUG", False)
DEV_SECRET_KEY = "dev-only-pulseroom-secret-key"
SECRET_KEY = os.environ.get("SECRET_KEY") or DEV_SECRET_KEY

# A production deployment must never fall back to the checked-in development key.
if not DEBUG:
    if SECRET_KEY == DEV_SECRET_KEY:
        raise ImproperlyConfigured(
            "SECRET_KEY must be set to a unique, secret value when DEBUG is disabled."
        )
    if len(SECRET_KEY) < 50 or len(set(SECRET_KEY)) < 5:
        raise ImproperlyConfigured(
            "SECRET_KEY must be at least 50 characters with reasonable entropy. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(64))\""
        )

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
if not DEBUG and not ALLOWED_HOSTS:
    raise ImproperlyConfigured("ALLOWED_HOSTS must be set when DEBUG is disabled.")

CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")
if not DEBUG:
    if not CSRF_TRUSTED_ORIGINS:
        raise ImproperlyConfigured(
            "CSRF_TRUSTED_ORIGINS must be set when DEBUG is disabled "
            "(e.g. https://chat.example.com). Without it, browser POSTs fail CSRF checks."
        )
    for origin in CSRF_TRUSTED_ORIGINS:
        if not origin.startswith(("https://", "http://")):
            raise ImproperlyConfigured(
                f"CSRF_TRUSTED_ORIGINS entry {origin!r} must include a scheme "
                "(https://… or http://… for local-only stacks)."
            )

INSTALLED_APPS = [
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "channels",
    "workspaces",
    "rooms",
    "messages.apps.MessagesConfig",
    "realtime",
    "operations",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "operations.middleware.RequireMfaMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "operations.middleware.RequestIDMiddleware",
    "operations.middleware.ContentSecurityPolicyMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "config.context_processors.client_settings",
                "config.context_processors.navigation",
            ],
        },
    },
]

ASGI_APPLICATION = "config.asgi.application"
WSGI_APPLICATION = "config.wsgi.application"

DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=env_int("DB_CONN_MAX_AGE", 600),
            conn_health_checks=True,
        )
    }
elif DEBUG:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            "OPTIONS": {"timeout": 20},
        }
    }
else:
    raise ImproperlyConfigured(
        "DATABASE_URL must be set when DEBUG is disabled. "
        "SQLite is only permitted for local DEBUG development."
    )

REDIS_URL = os.environ.get("REDIS_URL")
if REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                "hosts": [REDIS_URL],
                "capacity": env_int("CHANNEL_CAPACITY", 100),
                "expiry": env_int("CHANNEL_EXPIRY_SECONDS", 60),
            },
        }
    }
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": "pulseroom",
        }
    }
else:
    # The in-memory channel layer is process-local: fan-out silently stops working
    # the moment a second worker is added, so it is only viable for development.
    if not DEBUG and not env_bool("ALLOW_INMEMORY_CHANNEL_LAYER"):
        raise ImproperlyConfigured(
            "REDIS_URL must be set when DEBUG is disabled; the in-memory channel "
            "layer cannot fan out across workers. Set ALLOW_INMEMORY_CHANNEL_LAYER=1 "
            "to override for a deliberate single-process deployment."
        )
    CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "pulseroom-locmem",
        }
    }

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
MEDIA_URL = "media/"
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", BASE_DIR / "media"))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "whitenoise.storage.CompressedManifestStaticFilesStorage"
            if not DEBUG
            else "whitenoise.storage.CompressedStaticFilesStorage"
        ),
    },
}

# Shared object storage for multi-worker / multi-host deploys. When the bucket
# is set, default FileField storage moves off the local disk; downloads still
# go through the authorization-checked view (never a public MEDIA_URL).
AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME", "").strip()
AWS_S3_REGION_NAME = os.environ.get("AWS_S3_REGION_NAME", "").strip() or None
AWS_S3_ENDPOINT_URL = os.environ.get("AWS_S3_ENDPOINT_URL", "").strip() or None
AWS_S3_CUSTOM_DOMAIN = os.environ.get("AWS_S3_CUSTOM_DOMAIN", "").strip() or None
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "").strip() or None
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip() or None
AWS_STORAGE_LOCATION = (
    os.environ.get("AWS_STORAGE_LOCATION", "pulseroom").strip() or "pulseroom"
)
AWS_DEFAULT_ACL = None
AWS_QUERYSTRING_AUTH = True
AWS_S3_FILE_OVERWRITE = False
if AWS_STORAGE_BUCKET_NAME:
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
        "OPTIONS": {
            "bucket_name": AWS_STORAGE_BUCKET_NAME,
            "default_acl": None,
            "querystring_auth": True,
            "file_overwrite": False,
            "location": AWS_STORAGE_LOCATION,
            **({"endpoint_url": AWS_S3_ENDPOINT_URL} if AWS_S3_ENDPOINT_URL else {}),
            **({"region_name": AWS_S3_REGION_NAME} if AWS_S3_REGION_NAME else {}),
            **({"access_key": AWS_ACCESS_KEY_ID} if AWS_ACCESS_KEY_ID else {}),
            **({"secret_key": AWS_SECRET_ACCESS_KEY} if AWS_SECRET_ACCESS_KEY else {}),
            **({"custom_domain": AWS_S3_CUSTOM_DOMAIN} if AWS_S3_CUSTOM_DOMAIN else {}),
        },
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATA_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024

# --- Session / CSRF / transport security -------------------------------------
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = env_int("SESSION_COOKIE_AGE", 60 * 60 * 24 * 14)
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
CSRF_COOKIE_HTTPONLY = False  # the composer reads it for HTMX header injection
CSRF_COOKIE_SAMESITE = "Lax"
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"

# Every script and stylesheet is same-origin and vendored, and no template
# contains an inline script or an inline event handler - so no 'unsafe-inline'
# and no 'unsafe-eval' are needed. `connect-src` must allow the WebSocket
# schemes; `img-src data:` covers the avatar/emoji rendering path.
CONTENT_SECURITY_POLICY = os.environ.get(
    "CONTENT_SECURITY_POLICY",
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self' ws: wss:; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "object-src 'none'",
)
# Start in report-only when rolling out a policy change to a live deployment.
CSP_REPORT_ONLY = env_bool("CSP_REPORT_ONLY", False)

if not DEBUG:
    # Cookie Secure follows SSL redirect by default so a plain-HTTP local
    # compose stack (SECURE_SSL_REDIRECT=0) can actually establish a session.
    # Production keeps the secure defaults.
    SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", True)
    SESSION_COOKIE_SECURE = env_bool("SESSION_COOKIE_SECURE", SECURE_SSL_REDIRECT)
    CSRF_COOKIE_SECURE = env_bool("CSRF_COOKIE_SECURE", SECURE_SSL_REDIRECT)
    SECURE_HSTS_SECONDS = env_int("SECURE_HSTS_SECONDS", 60 * 60 * 24 * 365)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    # Opt-in: a direct-to-origin deploy must not trust client X-Forwarded-*.
    if env_bool("BEHIND_TLS_PROXY", False):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
        USE_X_FORWARDED_HOST = True

# --- Domain limits ------------------------------------------------------------
MESSAGE_MAX_BODY_CHARS = env_int("MESSAGE_MAX_BODY_CHARS", 4000)
MESSAGE_EDIT_WINDOW_SECONDS = env_int("MESSAGE_EDIT_WINDOW_SECONDS", 60 * 60 * 24)
MESSAGE_HISTORY_PAGE_SIZE = env_int("MESSAGE_HISTORY_PAGE_SIZE", 50)
MESSAGE_REPLAY_LIMIT = env_int("MESSAGE_REPLAY_LIMIT", 100)
REALTIME_RATE_LIMIT_EVENTS = env_int("REALTIME_RATE_LIMIT_EVENTS", 30)
REALTIME_RATE_LIMIT_WINDOW_SECONDS = env_int("REALTIME_RATE_LIMIT_WINDOW_SECONDS", 10)
REALTIME_MAX_FRAME_BYTES = env_int("REALTIME_MAX_FRAME_BYTES", 32 * 1024)
DELIVERY_CURSOR_RETENTION_DAYS = env_int("DELIVERY_CURSOR_RETENTION_DAYS", 30)
ATTACHMENT_MAX_BYTES = env_int("ATTACHMENT_MAX_BYTES", 10 * 1024 * 1024)
ATTACHMENT_ORPHAN_TTL_HOURS = env_int("ATTACHMENT_ORPHAN_TTL_HOURS", 24)
# Uploads stream through this ceiling, so it must clear the attachment limit.
DATA_UPLOAD_MAX_MEMORY_SIZE = max(DATA_UPLOAD_MAX_MEMORY_SIZE, 2 * 1024 * 1024)
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
INVITATION_TTL_DAYS = env_int("INVITATION_TTL_DAYS", 14)
API_RATE_LIMIT_PER_MINUTE = env_int("API_RATE_LIMIT_PER_MINUTE", 120)
LOGIN_RATE_LIMIT_PER_USER = env_int("LOGIN_RATE_LIMIT_PER_USER", 10)
LOGIN_RATE_LIMIT_PER_IP = env_int("LOGIN_RATE_LIMIT_PER_IP", 30)
LOGIN_RATE_LIMIT_WINDOW_SECONDS = env_int("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 300)
# When enrolled, MFA is always enforced at login. These flags *require* enrollment:
# staff/superusers by default in production, and optionally every account.
MFA_CHALLENGE_TTL_SECONDS = env_int("MFA_CHALLENGE_TTL_SECONDS", 300)
MFA_RATE_LIMIT_ATTEMPTS = env_int("MFA_RATE_LIMIT_ATTEMPTS", 10)
MFA_RATE_LIMIT_WINDOW_SECONDS = env_int("MFA_RATE_LIMIT_WINDOW_SECONDS", 300)
REQUIRE_MFA = env_bool("REQUIRE_MFA", False)
REQUIRE_MFA_FOR_STAFF = env_bool("REQUIRE_MFA_FOR_STAFF", not DEBUG)
# Demo seed installs documented passwords — blocked in production unless opted in.
ALLOW_SEED_IN_PRODUCTION = env_bool("ALLOW_SEED_IN_PRODUCTION", False)
# Only honour X-Forwarded-For when a trusted proxy is actually in front of us;
# otherwise a client can mint itself a fresh throttle bucket per request.
TRUST_FORWARDED_FOR = env_bool("BEHIND_TLS_PROXY", False)

# Optional post-upload content scan (e.g. "clamdscan --no-summary --fdpass").
# Empty means scanning is disabled; public deploys should set a scanner.
ATTACHMENT_SCAN_COMMAND = os.environ.get("ATTACHMENT_SCAN_COMMAND", "").strip()

# --- Feature flags -------------------------------------------------------------
# Environment-driven so a risky surface can be dark-launched and switched off
# without a redeploy of code. Read through `operations.flags.enabled`.
FEATURE_FLAGS = {
    "attachments": env_bool("FEATURE_ATTACHMENTS", True),
    "threads": env_bool("FEATURE_THREADS", True),
    "search": env_bool("FEATURE_SEARCH", True),
    "public_api": env_bool("FEATURE_PUBLIC_API", True),
    "invitations": env_bool("FEATURE_INVITATIONS", True),
}

# --- Legal / product metadata ---------------------------------------------------
TERMS_URL = os.environ.get("TERMS_URL", "/legal/terms/")
PRIVACY_URL = os.environ.get("PRIVACY_URL", "/legal/privacy/")
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "support@example.com")
OPERATOR_NAME = os.environ.get("OPERATOR_NAME", "the deploying organisation")
LEGAL_LAST_UPDATED = os.environ.get("LEGAL_LAST_UPDATED", "")
if not DEBUG and SUPPORT_EMAIL.endswith("@example.com"):
    raise ImproperlyConfigured(
        "SUPPORT_EMAIL must be set to a real contact address when DEBUG is disabled."
    )

# --- Error tracking -------------------------------------------------------------
# Optional: set SENTRY_DSN to ship exceptions. Without it, errors still reach the
# structured log stream, which is the queryable surface documented in the
# observability runbook.
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
if SENTRY_DSN:  # pragma: no cover - exercised only when the SDK is installed
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration()],
            traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.0")),
            environment=os.environ.get("ENVIRONMENT", "production"),
            release=os.environ.get("RELEASE", ""),
            # Message bodies are customer content and must never leave the box.
            send_default_pii=False,
        )
    except ImportError:
        import warnings

        warnings.warn(
            "SENTRY_DSN is set but sentry-sdk is not installed; "
            "errors will only reach the log stream.",
            RuntimeWarning,
            stacklevel=1,
        )

# --- Logging ------------------------------------------------------------------
LOG_LEVEL = os.environ.get("LOG_LEVEL", "DEBUG" if DEBUG else "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {"()": "operations.logging.RequestIDFilter"},
    },
    "formatters": {
        "console": {
            "format": "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s",
        },
        "json": {"()": "operations.logging.JSONFormatter"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "filters": ["request_id"],
            "formatter": "json" if env_bool("LOG_JSON", not DEBUG) else "console",
        },
    },
    "root": {"handlers": ["console"], "level": LOG_LEVEL},
    "loggers": {
        "asyncio": {"level": "WARNING", "handlers": ["console"], "propagate": False},
        "django.db.backends": {"level": "WARNING", "handlers": ["console"], "propagate": False},
        "daphne": {"level": "WARNING", "handlers": ["console"], "propagate": False},
        "pulseroom": {"level": LOG_LEVEL, "handlers": ["console"], "propagate": False},
    },
}
