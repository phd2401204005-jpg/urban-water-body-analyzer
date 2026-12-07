"""Settings from environment variables (backend/.env)."""
from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip().lower() for x in os.environ.get(name, default).split(",") if x.strip()]


def _path(name: str, default: str) -> Path:
    p = Path(os.environ.get(name, default))
    return p if p.is_absolute() else (BACKEND_DIR / p).resolve()


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "")

    GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
    IIT_DOMAINS = _list("IIT_DOMAINS", "iiti.ac.in")
    ADMIN_EMAILS = _list("ADMIN_EMAILS")
    REQUIRE_LOGIN_TO_VIEW = _bool("REQUIRE_LOGIN_TO_VIEW", True)
    PUBLIC_WB_CSV = _bool("PUBLIC_WB_CSV", False)
    ENABLE_DEV_LOGIN = _bool("ENABLE_DEV_LOGIN", False)

    DATA_DIR = _path("DATA_DIR", "../data/processed")
    RELEASE_DIR = _path("RELEASE_DIR", "../data/release")
    RELEASE_VERSION = os.environ.get("RELEASE_VERSION", "v1.0")
    STORAGE_DIR = _path("STORAGE_DIR", "./storage")
    PARAMETERS_FILE = _path("PARAMETERS_FILE", "../shared/parameters.json")

    # City reports (Word): built by reports/generate_city.py in a separate process
    REPORTS_DIR = _path("REPORTS_DIR", "./storage/reports")
    REPORTS_SCRIPT = _path("REPORTS_SCRIPT", "../reports/generate_city.py")
    REPORTS_PYTHON = os.environ.get("REPORTS_PYTHON", sys.executable)
    REPORTS_CACHE_DIR = _path("REPORTS_CACHE_DIR", "../reports/cache")
    REPORTS_ROLE = os.environ.get("REPORTS_ROLE", "iit").strip().lower()   # general, iit or admin
    REPORTS_TIMEOUT_S = int(os.environ.get("REPORTS_TIMEOUT_S", str(6 * 3600)))
    # Build reports on this server when asked. Off by default once reports are published from the
    # project computer (reports/published/manifest.json exists): see app/published.py.
    REPORTS_SERVER_BUILD = _bool("REPORTS_SERVER_BUILD", False)
    # GitHub repository whose releases (reports-<city_id>) hold the published reports
    REPORTS_GITHUB_REPO = os.environ.get("REPORTS_GITHUB_REPO", "phd2401204005-jpg/urban-water-body-analyzer")
    # Reports built on a desktop computer and stored in Cloudflare R2 (reports/build_all.py, publish_r2.py)
    REPORTS_MANIFEST = _path("REPORTS_MANIFEST", "../reports/published/manifest.json")
    R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "")
    R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
    R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
    R2_BUCKET = os.environ.get("R2_BUCKET", "")

    TITILER_PUBLIC_URL = os.environ.get("TITILER_PUBLIC_URL", "/titiler").rstrip("/")
    TITILER_DATA_ROOT = os.environ.get("TITILER_DATA_ROOT", "/data/processed").rstrip("/")

    USE_X_ACCEL = _bool("USE_X_ACCEL", False)
    X_ACCEL_PREFIX = os.environ.get("X_ACCEL_PREFIX", "/protected-release")

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _bool("SESSION_COOKIE_SECURE", False)
    SESSION_COOKIE_NAME = "uwba_session"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.environ.get("SESSION_HOURS", "8")))

    SITE_CONTACT_EMAIL = os.environ.get("SITE_CONTACT_EMAIL", "")
    CUSTOM_EXPORT_MAX_ROWS = int(os.environ.get("CUSTOM_EXPORT_MAX_ROWS", "500000"))
    RATELIMIT_STORAGE_URI = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_HEADERS_ENABLED = True
