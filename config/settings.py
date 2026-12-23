"""
Django settings for config project.
"""

from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv
import os

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv(
    "SECRET_KEY",
    "",
)

DEBUG = os.getenv("DJANGO_DEBUG", "true").lower() == "true"

_jobber_redirect = os.getenv("JOBBER_CLIENT_REDIRECT_URI", "")
_jobber_redirect_host = urlparse(_jobber_redirect).hostname
_frontend_url = os.getenv("FRONTEND_URL", "http://localhost:5173")
_frontend_host = urlparse(_frontend_url).hostname

# Domain only — do NOT add the public EC2 IP (blocks IP-scanning bots).
ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    ".ngrok-free.dev",
    ".ngrok.io",
    ".ngrok.app",
    "insights.cleanonthego.com",
]
for _host in (_jobber_redirect_host, _frontend_host):
    if _host and _host not in ALLOWED_HOSTS and not _host.replace(".", "").isdigit():
        ALLOWED_HOSTS.append(_host)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "django_celery_beat",
    "django_celery_results",
    "accounts",
    "integrations",
    "operations",
    "analytics",
    "insights",
    "financials",
    "taskboard",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.middleware.JWTAuthenticationMiddleware",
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

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST"),
        "PORT": os.getenv("DB_PORT"),
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
# Reports group by Quebec local dates (month boundaries). Celery crontabs carry their own UTC timezone.
TIME_ZONE = "America/Toronto"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.console.EmailBackend",
    },
}

CORS_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
    "https://insights.cleanonthego.com",
]
CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "https://insights.cleanonthego.com",
]
if _jobber_redirect.startswith("https://"):
    CSRF_TRUSTED_ORIGINS.append(f"{urlparse(_jobber_redirect).scheme}://{urlparse(_jobber_redirect).netloc}")
if _frontend_url.startswith("http"):
    CSRF_TRUSTED_ORIGINS.append(_frontend_url.rstrip("/"))

FRONTEND_URL = _frontend_url.rstrip("/")

# Financials receipts (private S3 bucket; boto3 reads AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY from the environment).
AWS_STORAGE_BUCKET_NAME = os.getenv("AWS_STORAGE_BUCKET_NAME", "")
AWS_S3_REGION_NAME = os.getenv("AWS_S3_REGION_NAME", "eu-north-1")
# Receipts are uploaded through the API (photos and PDFs up to 10 MB).
DATA_UPLOAD_MAX_MEMORY_SIZE = 12 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 12 * 1024 * 1024

# First day contractor pay from the Hub is added to expenses automatically (YYYY-MM-DD; empty = off).
# From then on Peter stops entering contractor pay by hand.
CONTRACTOR_PAY_START = os.getenv("CONTRACTOR_PAY_START", "")

ADMIN_INTERNAL_APP = {
    "API_KEY": os.getenv("ADMIN_INTERNAL_APP_API_KEY", ""),
    "BASE_URL": os.getenv("ADMIN_INTERNAL_APP_BASE_URL", "http://127.0.0.1:8000"),
    "ANALYTICS_PATH": os.getenv(
        "ADMIN_INTERNAL_APP_ANALYTICS_PATH",
        "/api/admin-internal-app/analytics/",
    ),
    "TIMEOUT": int(os.getenv("ADMIN_INTERNAL_APP_TIMEOUT", "60")),
}

PRICING_CALCULATOR_APP = {
    "API_KEY": os.getenv("PRICING_CALCULATOR_APP_API_KEY", ""),
    "BASE_URL": os.getenv("PRICING_CALCULATOR_APP_BASE_URL", "http://127.0.0.1:8002"),
    "ANALYTICS_PATH": os.getenv(
        "PRICING_CALCULATOR_APP_PRICING_CALCULATOR_PATH",
        os.getenv(
            "PRICING_CALCULATOR_APP_ANALYTICS_PATH",
            "/api/pricing-calculator/analytics/",
        ),
    ),
    "TIMEOUT": int(os.getenv("PRICING_CALCULATOR_APP_TIMEOUT", "90")),
}


def _jobber_webhook_url():
    explicit = os.getenv("JOBBER_WEBHOOK_URL", "").strip()
    if explicit:
        return explicit if explicit.endswith("/") else f"{explicit}/"
    if not _jobber_redirect:
        return ""
    url = _jobber_redirect.replace("/callback/", "/webhooks/").replace("/callback", "/webhooks")
    return url if url.endswith("/") else f"{url}/"

JOBBER = {
    "CLIENT_ID": os.getenv("JOBBER_CLIENT_ID", ""),
    "CLIENT_SECRET": os.getenv("JOBBER_CLIENT_SECRET", ""),
    "REDIRECT_URI": os.getenv("JOBBER_CLIENT_REDIRECT_URI", ""),
    "SCOPES": os.getenv("JOBBER_SCOPES", "").strip('"').strip("'"),
    "AUTH_URL": os.getenv("JOBBER_AUTH_URL", "https://api.getjobber.com/api/oauth/authorize"),
    "TOKEN_URL": os.getenv("JOBBER_TOKEN_URL", "https://api.getjobber.com/api/oauth/token"),
    "API_URL": os.getenv("JOBBER_API_URL", "https://api.getjobber.com/api/graphql"),
    "GRAPHQL_VERSION": os.getenv("JOBBER_GRAPHQL_VERSION", "2025-04-16"),
    "PAGE_SIZE": int(os.getenv("JOBBER_PAGE_SIZE", "25")),
    "WEBHOOK_URL": _jobber_webhook_url(),
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "integrations": {"level": "INFO"},
        "operations": {"level": "INFO"},
        "analytics": {"level": "INFO"},
        "celery": {"level": "INFO"},
    },
}

# ——— Celery ———
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "django-db")
CELERY_CACHE_BACKEND = "django-cache"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"
CELERY_ENABLE_UTC = True
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 60 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 55 * 60
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_RESULT_EXTENDED = True

# ——— Auth / JWT (HttpOnly cookies + hashed refresh rotation) ———
JWT_ACCESS_TOKEN_MINUTES = int(os.getenv("JWT_ACCESS_TOKEN_MINUTES", "15"))
JWT_REFRESH_TOKEN_DAYS = int(os.getenv("JWT_REFRESH_TOKEN_DAYS", "30"))
JWT_ACCESS_COOKIE_NAME = os.getenv("JWT_ACCESS_COOKIE_NAME", "peter_access")
JWT_REFRESH_COOKIE_NAME = os.getenv("JWT_REFRESH_COOKIE_NAME", "peter_refresh")
# Secure cookies in production; override with JWT_COOKIE_SECURE=true/false
JWT_COOKIE_SECURE = os.getenv("JWT_COOKIE_SECURE", "false" if DEBUG else "true").lower() == "true"
JWT_COOKIE_SAMESITE = os.getenv("JWT_COOKIE_SAMESITE", "Lax")
JWT_COOKIE_DOMAIN = os.getenv("JWT_COOKIE_DOMAIN", "") or None

# Session cookie (Jobber connect <a href>) — align with JWT cookie security
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = JWT_COOKIE_SECURE
SESSION_COOKIE_SAMESITE = JWT_COOKIE_SAMESITE
CSRF_COOKIE_SECURE = JWT_COOKIE_SECURE
CSRF_COOKIE_SAMESITE = JWT_COOKIE_SAMESITE

DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "noreply@cleanonthego.com")
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend",
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "true").lower() == "true"

