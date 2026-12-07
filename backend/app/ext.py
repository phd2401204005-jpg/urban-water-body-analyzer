"""Shared objects: rate limiter and the file stores."""
from __future__ import annotations

from flask import current_app, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from app.published import PublishedReports
from app.reports import ReportJobs
from app.storage import RequestStore, UserStore
from app.store import DataStore


def _limit_key() -> str:
    uid = session.get("uid")
    return f"user:{uid}" if uid else f"ip:{get_remote_address()}"


limiter = Limiter(key_func=_limit_key, default_limits=[])


def init_stores(app) -> None:
    app.extensions["uwba_data"] = DataStore(app.config["DATA_DIR"])
    app.extensions["uwba_users"] = UserStore(app.config["STORAGE_DIR"])
    app.extensions["uwba_requests"] = RequestStore(app.config["STORAGE_DIR"])
    c = app.config
    app.extensions["uwba_reports"] = ReportJobs(c["REPORTS_DIR"], c["REPORTS_SCRIPT"], c["REPORTS_PYTHON"],
                                                c["DATA_DIR"], c["REPORTS_CACHE_DIR"], c["REPORTS_TIMEOUT_S"])
    app.extensions["uwba_published"] = PublishedReports(c["REPORTS_MANIFEST"], c["R2_ACCOUNT_ID"],
                                                        c["R2_ACCESS_KEY_ID"], c["R2_SECRET_ACCESS_KEY"],
                                                        c["R2_BUCKET"], storage=c["STORAGE_DIR"],
                                                        github_repo=c["REPORTS_GITHUB_REPO"])


def data() -> DataStore:
    return current_app.extensions["uwba_data"]


def users() -> UserStore:
    return current_app.extensions["uwba_users"]


def report_jobs() -> ReportJobs:
    return current_app.extensions["uwba_reports"]


def published() -> PublishedReports:
    return current_app.extensions["uwba_published"]


def requests_store() -> RequestStore:
    return current_app.extensions["uwba_requests"]
