import os
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "localhost").split(",")

INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "rest_framework", "axes", "corsheaders",
    "apps.core", "apps.accounts", "apps.org", "apps.devices",
    "apps.attendance", "apps.audit",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "axes.middleware.AxesMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [], "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages"]},
}]

AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
PASSWORD_HASHERS = ["django.contrib.auth.hashers.Argon2PasswordHasher",  # pip install argon2-cffi
                    "django.contrib.auth.hashers.PBKDF2PasswordHasher"]

DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": os.environ.get("DB_NAME", "nasrda_attendance"),
    "USER": os.environ.get("DB_USER", "postgres"),
    "PASSWORD": os.environ.get("DB_PASSWORD", ""),
    "HOST": os.environ.get("DB_HOST", "localhost"),
    "PORT": os.environ.get("DB_PORT", "5432"),
}}

# WebAuthn challenges must be visible to every Gunicorn worker. Django's default
# local-memory cache is per process, which makes a challenge appear "expired" when
# the register-options and register-verify requests reach different workers. The
# database cache is shared and needs no extra service such as Redis.
CACHES = {
    "default": {
        "BACKEND": os.environ.get("DJANGO_CACHE_BACKEND", "django.core.cache.backends.db.DatabaseCache"),
        "LOCATION": os.environ.get("DJANGO_CACHE_LOCATION", "django_cache"),
        "TIMEOUT": 300,
    }
}

# ---- Time: store UTC, display Africa/Lagos ----
TIME_ZONE = "Africa/Lagos"
USE_TZ = True

# ---- DRF ----
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.AnonRateThrottle",
                                 "rest_framework.throttling.UserRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"anon": "30/min", "user": "120/min", "login": "10/min", "password_reset": "5/hour"},
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
}

# In production Django deliberately returns a generic 500 response.  Keep the
# technical traceback out of the browser, but send it to Gunicorn/systemd so an
# administrator can diagnose a failed request from `journalctl`.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
    },
}

# ---- Cookies / HTTPS ----
SESSION_COOKIE_AGE = 60 * 60 * 9          # 9h session timeout from sign-in
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_SAVE_EVERY_REQUEST = False         # expiry is 9 hours from login, not extended by activity
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o]
if not DEBUG:
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# ---- Lockout (django-axes): 5 failures -> 30 min lock per IPPIS account ----
AXES_USERNAME_FORM_FIELD = "ippis_number"
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=30)
# Do not include ``ip_address`` here: Axes treats entries in this list as
# alternatives, so a shared office IP could otherwise lock out every staff
# member using that connection.
AXES_LOCKOUT_PARAMETERS = ["username"]
AXES_RESET_ON_SUCCESS = True
# This warning assumes every deployment requires IP-based lockouts.  Here that
# would contradict the deliberate per-staff-account policy above; the login
# endpoint has its own IPPIS-keyed request throttle as a complementary limit.
SILENCED_SYSTEM_CHECKS = ["axes.W006"]

# ---- Email (optional; delivery failures are handled silently by apps.core.emailing) ----
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
_email_password = os.environ.get("EMAIL_HOST_PASSWORD", "")
# Google displays its 16-character app passwords in groups of four. Spaces are
# visual separators, not part of the credential accepted by Gmail SMTP.
EMAIL_HOST_PASSWORD = _email_password.replace(" ", "") if EMAIL_HOST.lower() == "smtp.gmail.com" else _email_password
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1").lower() in ("1", "true", "yes")
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "0").lower() in ("1", "true", "yes")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "")

# ---- WebAuthn ----
WEBAUTHN_RP_ID = os.environ.get("WEBAUTHN_RP_ID", "localhost")   # your domain, no scheme/port
# Comma-separated in .env (e.g. for a dev ngrok tunnel alongside localhost); split into a list.
WEBAUTHN_ORIGIN = [o.strip() for o in os.environ.get(
    "WEBAUTHN_ORIGIN", "http://localhost:5173").split(",") if o.strip()]
WEBAUTHN_RP_NAME = "NASRDA Attendance"

# ---- Uploads ----
MEDIA_ROOT = BASE_DIR / "media"       # serve via authenticated view or private storage in prod
MEDIA_URL = "/media/"
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

CORS_ALLOWED_ORIGINS = ["http://localhost:5173"] if DEBUG else []
CORS_ALLOW_CREDENTIALS = True
