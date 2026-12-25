"""Django settings for KeySpace."""

import logging
import os
import sys
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

_INSECURE_DEV_SECRET = "dev-only-insecure-keyspace-secret-change-in-production"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", _INSECURE_DEV_SECRET)

IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))
IS_TEST_RUN = bool(os.environ.get("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)
_default_debug = "False" if IS_VERCEL else "True"
DEBUG = os.environ.get("DJANGO_DEBUG", _default_debug).lower() in ("1", "true", "yes")

STRICT_SECURITY = os.environ.get("KEYSPACE_STRICT_SECURITY", "False").lower() in ("1", "true", "yes")
if not DEBUG and not IS_TEST_RUN and SECRET_KEY == _INSECURE_DEV_SECRET:
    if STRICT_SECURITY and "collectstatic" not in sys.argv and "makemigrations" not in sys.argv:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong random secret in production."
        )
    logging.getLogger("keyspace.security").critical(
        "DJANGO_SECRET_KEY is using the development fallback with DEBUG=False; set a unique secret key."
    )

ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get(
        "DJANGO_ALLOWED_HOSTS",
        "localhost,127.0.0.1,keyspace.sbs,www.keyspace.sbs,keyspace-beta.vercel.app,.vercel.app",
    ).split(",")
    if h.strip()
]

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "CSRF_TRUSTED_ORIGINS",
        "http://localhost:8000,http://127.0.0.1:8000,http://localhost:8010,http://127.0.0.1:8010,https://*.vercel.app,https://keyspace-beta.vercel.app,https://keyspace.sbs,https://www.keyspace.sbs",
    ).split(",")
    if origin.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "channels",
    "workspaces",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "keyspace_project.middleware.RequestLoggingMiddleware",
    "django.middleware.gzip.GZipMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "keyspace_project.middleware.SecurityHeadersMiddleware",
]

ROOT_URLCONF = "keyspace_project.urls"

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
            ],
        },
    },
]

WHITENOISE_AUTOREFRESH = DEBUG
WHITENOISE_MAX_AGE = int(os.environ.get("WHITENOISE_MAX_AGE", "86400"))
KEYSPACE_WS_IDLE_TIMEOUT_SECONDS = max(
    0,
    int(os.environ.get("KEYSPACE_WS_IDLE_TIMEOUT_SECONDS", "900" if (IS_VERCEL and not IS_TEST_RUN) else "0")),
)

WSGI_APPLICATION = "keyspace_project.wsgi.application"
ASGI_APPLICATION = "keyspace_project.asgi.application"

DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
if DATABASE_URL:
    _db_conf = dj_database_url.parse(
        DATABASE_URL,
        conn_max_age=int(os.environ.get("DB_CONN_MAX_AGE", "60")),
        conn_health_checks=True,
        ssl_require=not DEBUG and DATABASE_URL.startswith(("postgres://", "postgresql://")),
    )
    if _db_conf.get("ENGINE", "").endswith("postgresql"):
        _opts = dict(_db_conf.get("OPTIONS") or {})
        _opts.setdefault("connect_timeout", 5)
        _db_conf["OPTIONS"] = _opts
    DATABASES = {"default": _db_conf}
else:
    sqlite_path = Path("/tmp/keyspace.sqlite3") if IS_VERCEL else (BASE_DIR / "db.sqlite3")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": sqlite_path,
        }
    }

REDIS_URL = (os.environ.get("REDIS_URL") or os.environ.get("KV_URL") or "").strip()
if REDIS_URL and not IS_TEST_RUN:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                "hosts": [REDIS_URL],
                "capacity": int(os.environ.get("CHANNELS_CAPACITY", "1500")),
                "expiry": int(os.environ.get("CHANNELS_EXPIRY", "10")),
            },
        }
    }
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": os.environ.get("CACHE_KEY_PREFIX", "keyspace"),
            "OPTIONS": {
                "socket_connect_timeout": 3,
                "socket_timeout": 3,
            },
        }
    }
else:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    }
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "keyspace-ratelimit-cache",
        }
    }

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

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Private file storage (never exposed publicly via MEDIA_URL)
_default_private_media = "/tmp/private_media" if IS_VERCEL else str(BASE_DIR / "private_media")
PRIVATE_MEDIA_ROOT = Path(os.environ.get("PRIVATE_MEDIA_ROOT", _default_private_media))
KEYSPACE_DEFAULT_QUOTA_BYTES = int(
    os.environ.get("KEYSPACE_DEFAULT_QUOTA_BYTES", str(250 * 1024 * 1024))
)
KEYSPACE_MAX_FILE_SIZE_BYTES = int(
    os.environ.get("KEYSPACE_MAX_FILE_SIZE_BYTES", str(50 * 1024 * 1024))
)
KEYSPACE_MAX_ZIP_BYTES = int(
    os.environ.get("KEYSPACE_MAX_ZIP_BYTES", str(250 * 1024 * 1024))
)
KEYSPACE_MAX_UPLOAD_FILES = int(
    os.environ.get("KEYSPACE_MAX_UPLOAD_FILES", "50")
)
KEYSPACE_TRUSTED_PROXY_COUNT = max(
    0, int(os.environ.get("KEYSPACE_TRUSTED_PROXY_COUNT", "1" if IS_VERCEL else "0"))
)

# Optional ClamAV malware scanning (clamd INSTREAM TCP or local clamscan CLI)
CLAMAV_ENABLED = os.environ.get("CLAMAV_ENABLED", "False").lower() in ("1", "true", "yes")
CLAMAV_HOST = os.environ.get("CLAMAV_HOST", "clamav").strip()
CLAMAV_PORT = int(os.environ.get("CLAMAV_PORT", "3310"))
CLAMAV_TIMEOUT_SECONDS = float(os.environ.get("CLAMAV_TIMEOUT_SECONDS", "10"))
CLAMAV_FAIL_CLOSED = os.environ.get("CLAMAV_FAIL_CLOSED", "True").lower() in ("1", "true", "yes")

# Optional S3-compatible / MinIO object storage
AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME", "").strip()
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
AWS_S3_ENDPOINT_URL = os.environ.get("AWS_S3_ENDPOINT_URL", "").strip()
AWS_S3_REGION_NAME = os.environ.get("AWS_S3_REGION_NAME", "us-east-1").strip()
AWS_S3_OBJECT_ACL = os.environ.get("AWS_S3_OBJECT_ACL", "").strip()
AWS_S3_ADDRESSING_STYLE = os.environ.get(
    "AWS_S3_ADDRESSING_STYLE",
    "path" if AWS_S3_ENDPOINT_URL else "auto",
).strip()
KEYSPACE_USE_S3 = bool(AWS_STORAGE_BUCKET_NAME and AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY)
KEYSPACE_S3_PRESIGNED_DOWNLOADS = os.environ.get(
    "KEYSPACE_S3_PRESIGNED_DOWNLOADS",
    "True" if KEYSPACE_USE_S3 else "False",
).lower() in ("1", "true", "yes")
KEYSPACE_S3_DIRECT_UPLOADS = os.environ.get(
    "KEYSPACE_S3_DIRECT_UPLOADS",
    "True" if KEYSPACE_USE_S3 else "False",
).lower() in ("1", "true", "yes")
_default_db_storage = (
    "True"
    if (IS_VERCEL and bool(DATABASE_URL) and not KEYSPACE_USE_S3 and not IS_TEST_RUN)
    else "False"
)
KEYSPACE_USE_DB_STORAGE = (
    os.environ.get("KEYSPACE_USE_DB_STORAGE", _default_db_storage).lower() in ("1", "true", "yes")
)

# Optional LiveKit SFU configuration
LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "").strip().strip('"').strip("'").rstrip("/")
LIVEKIT_API_KEY = os.environ.get("LIVEKIT_API_KEY", "").strip().strip('"').strip("'")
LIVEKIT_API_SECRET = os.environ.get("LIVEKIT_API_SECRET", "").strip().strip('"').strip("'")
LIVEKIT_TOKEN_TTL_SECONDS = max(
    300, int(os.environ.get("LIVEKIT_TOKEN_TTL_SECONDS", "1800"))
)

# Cloudflare RealtimeKit SFU configuration (server-side only; never exposed to client)
CLOUDFLARE_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CLOUDFLARE_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
CLOUDFLARE_REALTIMEKIT_APP_ID = os.environ.get("CLOUDFLARE_REALTIMEKIT_APP_ID", "").strip()
CLOUDFLARE_REALTIMEKIT_HOST_PRESET = os.environ.get(
    "CLOUDFLARE_REALTIMEKIT_HOST_PRESET", "group_call_host"
).strip()
CLOUDFLARE_REALTIMEKIT_PARTICIPANT_PRESET = os.environ.get(
    "CLOUDFLARE_REALTIMEKIT_PARTICIPANT_PRESET", "group_call_participant"
).strip()
CLOUDFLARE_REALTIMEKIT_API_BASE = (
    os.environ.get("CLOUDFLARE_REALTIMEKIT_API_BASE", "https://api.cloudflare.com/client/v4")
    .strip()
    .rstrip("/")
)
CLOUDFLARE_REALTIMEKIT_TIMEOUT_SECONDS = float(
    os.environ.get("CLOUDFLARE_REALTIMEKIT_TIMEOUT_SECONDS", "10")
)

# Security defaults
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = int(os.environ.get("SESSION_COOKIE_AGE", str(60 * 60 * 24 * 14)))
CSRF_COOKIE_SAMESITE = "Lax"
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SECURE_REDIRECT_EXEMPT = [r"^health/"]

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "True").lower() in ("1", "true", "yes")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "structured": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "structured",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.environ.get("LOG_LEVEL", "INFO"),
    },
    "loggers": {
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "keyspace": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
