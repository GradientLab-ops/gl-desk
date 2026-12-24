import os
import ssl
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

from django.core.management.utils import get_random_secret_key

BASE_DIR = Path(__file__).resolve().parent.parent

if (BASE_DIR / ".env").exists():
    for line in (BASE_DIR / ".env").read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.lstrip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))

env = os.environ.get

# Python from python.org has no certificate list on a Mac until its installer script is run; use the system's.
if not ssl.get_default_verify_paths().cafile and Path("/etc/ssl/cert.pem").exists():
    os.environ.setdefault("SSL_CERT_FILE", "/etc/ssl/cert.pem")

# Vercel sets VERCEL=1. Its disk is read-only apart from /tmp, which is wiped, so nothing may be saved next to the code.
LOG_FILE = BASE_DIR / "logs" / "gldesk.log"
try:  # actually opening the file is the only test Vercel's disk cannot fool
    LOG_FILE.parent.mkdir(exist_ok=True)
    LOG_FILE.open("a").close()
    _writable = True
except OSError:
    _writable = False
ON_VERCEL = bool(env("VERCEL")) or not _writable
if ON_VERCEL and not env("SECRET_KEY"):
    raise RuntimeError("Set SECRET_KEY in Vercel > Settings > Environment Variables.")

_key_file = BASE_DIR / ".secret_key"
if not env("SECRET_KEY") and not _key_file.exists():
    _key_file.touch(mode=0o600)
    _key_file.write_text(get_random_secret_key())
SECRET_KEY = env("SECRET_KEY") or _key_file.read_text()

DEBUG = env("DEBUG", "0") == "1"
ALLOWED_HOSTS = env("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
BASE_URL = env("BASE_URL", "http://localhost:8000").rstrip("/")
if BASE_URL.startswith("https://"):
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = SECURE_SSL_REDIRECT = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    CSRF_TRUSTED_ORIGINS = [BASE_URL]

INSTALLED_APPS = [
    "desk",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "desk.middleware.UserTimezoneMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
]

# Only our own scripts may run, so text typed into a lead can never become code.
SECURE_CSP = {
    "default-src": ["'self'"], "style-src": ["'self'", "'unsafe-inline'"], "img-src": ["'self'", "data:"],
    "frame-ancestors": ["'none'"], "base-uri": ["'self'"], "form-action": ["'self'"],
}

ROOT_URLCONF = "gldesk.urls"
WSGI_APPLICATION = "gldesk.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "desk.middleware.shell",
            ],
        },
    },
]

# DATABASE_URL (the Supabase Postgres string) is used when set; without it the app falls back to the local SQLite file.
if env("DATABASE_URL"):
    _db = urlsplit(env("DATABASE_URL"))
    DATABASES = {
        "default": {
            "ENGINE": "gldesk.postgres",
            "NAME": _db.path.lstrip("/") or "postgres",
            "USER": unquote(_db.username or ""),
            "PASSWORD": unquote(_db.password or ""),
            "HOST": _db.hostname,
            "PORT": _db.port or 5432,
            "CONN_MAX_AGE": None,  # connecting takes a third of a second, so each thread keeps its connection
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": {"sslmode": "require"},
        }
    }
else:
    # IMMEDIATE takes the write lock first, so two people cannot double-book a trainer at once.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": env("DATABASE_PATH") or BASE_DIR / "db.sqlite3",
            "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20},
        }
    }

AUTH_USER_MODEL = "desk.User"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "day"
LOGOUT_REDIRECT_URL = "login"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{name}"}
    for name in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]

LANGUAGE_CODE = "en-gb"
TIME_ZONE = "Asia/Kolkata"
USE_TZ = True

STATIC_URL = "static/"
WHITENOISE_USE_FINDERS = True  # serves CSS and scripts straight from the code, no collect step
WHITENOISE_AUTOREFRESH = True  # otherwise a file that changes while the app runs is sent cut off
WHITENOISE_MIMETYPES = {"prefetch.json": "application/speculationrules+json"}
MEDIA_ROOT = BASE_DIR / "media"  # only served through the permission-checked view
BACKUP_DIR = Path(env("BACKUP_DIR") or ("/tmp/backups" if ON_VERCEL else BASE_DIR / "backups"))
CRON_SECRET = env("CRON_SECRET", "")  # lets an outside timer run the reminders on Vercel, which has no always-on process
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"  # the app is one process, so its memory can hold them
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"}},
    "handlers": {
        # logging opens every listed handler, used or not, so the log file is left out entirely on Vercel
        **({} if ON_VERCEL else {"file": {
            "class": "logging.handlers.RotatingFileHandler", "filename": LOG_FILE,
            "maxBytes": 2_000_000, "backupCount": 5, "formatter": "plain", "level": "WARNING",
        }}),
        "console": {"class": "logging.StreamHandler", "formatter": "plain"},
    },
    "loggers": {"django.request": {"level": "ERROR"}},  # a 403 or 404 is an answer, not a fault
    # tests provoke errors on purpose; they must not land in the log people read for real faults
    # Vercel keeps what goes to the console under the project's Logs tab.
    "root": {"handlers": ["console"] if ON_VERCEL or sys.argv[1:2] == ["test"] else ["file", "console"], "level": "WARNING"},
}

OPENROUTER_API_KEY = env("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = env("OPENROUTER_MODEL") or "anthropic/claude-haiku-5.5"

# Scrum notes from Google Meet; `manage.py connect_drive` fills in the refresh token.
GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REFRESH_TOKEN = env("GOOGLE_REFRESH_TOKEN", "")
SCRUM_FOLDER = env("SCRUM_FOLDER", "")

EMAIL_HOST_SET = bool(env("EMAIL_HOST"))
DEFAULT_FROM_EMAIL = env("EMAIL_USER") or "gl-desk@localhost"
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": env("EMAIL_HOST"),
            "port": int(env("EMAIL_PORT") or 587),
            "username": env("EMAIL_USER"),
            "password": env("EMAIL_PASSWORD"),
            "use_tls": True,
            "timeout": 20,
        },
    }
    if EMAIL_HOST_SET
    else {"BACKEND": "django.core.mail.backends.console.EmailBackend"}
}
