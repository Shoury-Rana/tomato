"""Django settings for Tomato Live backend."""

import os
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _parse_database_url(url: str) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError(
            f"Unsupported DATABASE_URL scheme {parsed.scheme!r}. "
            "PostgreSQL is required (postgresql://...)."
        )
    query = parse_qs(parsed.query)
    options = {}
    for key in ("sslmode", "channel_binding"):
        if key in query:
            options[key] = query[key][0]
    db_config = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parsed.path.lstrip("/")),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "localhost",
        "PORT": str(parsed.port or 5432),
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
        "CONN_HEALTH_CHECKS": True,
    }
    if options:
        db_config["OPTIONS"] = options
    return db_config


SECRET_KEY = os.getenv(
    "SECRET_KEY",
    "django-insecure-tomato-dev-only-change-in-production",
)
DEBUG = _env_bool("DEBUG", True)

ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
    if h.strip()
]
_render_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
if _render_hostname and _render_hostname not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_render_hostname)

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party
    "rest_framework",
    "rest_framework_simplejwt",
    "drf_spectacular",
    # Local apps
    "apps.common",
    "apps.accounts",
    "apps.orders",
    "apps.tracking",
    "apps.dispatch",
    "apps.payments",
    "apps.support",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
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

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://postgres:admin@localhost:5432/tomato_db"
)
DATABASES = {"default": _parse_database_url(DATABASE_URL)}

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")

AUTH_USER_MODEL = "accounts.User"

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
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "apps.common.exceptions.api_exception_handler",
    "DEFAULT_RENDERER_CLASSES": (
        "rest_framework.renderers.JSONRenderer",
    ),
}

# JWT
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=24),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "AUTH_HEADER_TYPES": ("Bearer",),
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
}

# OpenAPI / Swagger
SPECTACULAR_SETTINGS = {
    "TITLE": "Tomato Live API",
    "DESCRIPTION": "Order dispatch, rider location tracking, live SSE ETA streaming, payments, and grounded AI support.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
}

# Application settings
ENABLE_EVAL_ENDPOINTS = _env_bool("ENABLE_EVAL_ENDPOINTS", False)

PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "")
PAYMENT_WEBHOOK_TOLERANCE_SECONDS = int(
    os.getenv("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", "300")
)

DISPATCH_RADIUS_STEPS_KM = [
    float(x.strip())
    for x in os.getenv("DISPATCH_RADIUS_STEPS_KM", "3.0,6.0,12.0,25.0").split(",")
    if x.strip()
]
DISPATCH_OFFER_TTL_SECONDS = int(os.getenv("DISPATCH_OFFER_TTL_SECONDS", "30"))
DISPATCH_RETRY_BACKOFF_SECONDS = int(os.getenv("DISPATCH_RETRY_BACKOFF_SECONDS", "5"))
DISPATCH_POLL_INTERVAL_SECONDS = float(os.getenv("DISPATCH_POLL_INTERVAL_SECONDS", "0.5"))
DISPATCH_JOB_LEASE_SECONDS = int(os.getenv("DISPATCH_JOB_LEASE_SECONDS", "60"))
DISPATCH_JOB_REAPER_INTERVAL_SECONDS = float(
    os.getenv("DISPATCH_JOB_REAPER_INTERVAL_SECONDS", "15")
)
DISPATCH_WORKER_AUTOSTART = _env_bool("DISPATCH_WORKER_AUTOSTART", True)
ASGI_SYNC_EXECUTOR_WORKERS = int(os.getenv("ASGI_SYNC_EXECUTOR_WORKERS", "4"))

RIDER_HEARTBEAT_TTL_SECONDS = int(os.getenv("RIDER_HEARTBEAT_TTL_SECONDS", "60"))
SSE_KEEPALIVE_SECONDS = float(os.getenv("SSE_KEEPALIVE_SECONDS", "15"))

# ETA estimation constants
ETA_ROAD_FACTOR = float(os.getenv("ETA_ROAD_FACTOR", "1.3"))
ETA_AVG_SPEED_KMH = float(os.getenv("ETA_AVG_SPEED_KMH", "25.0"))

# AI Support (OpenAI-compatible; Groq default)
LLM_BASE_URL = os.getenv(
    "LLM_BASE_URL", "https://api.groq.com/openai/v1/chat/completions"
)
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-20b")
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "15"))

MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.console.EmailBackend",
    },
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "[{levelname}] {asctime} {name}: {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}