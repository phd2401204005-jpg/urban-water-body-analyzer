"""Flask application factory (no database: data is read from files)."""
from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

# .env must be loaded before Config reads os.environ
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from flask import Flask, jsonify, request  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402

from app.config import Config  # noqa: E402
from app.ext import init_stores, limiter  # noqa: E402

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def create_app(config_object=Config) -> Flask:
    app = Flask(__name__)
    app.config.from_object(config_object)
    app.json.sort_keys = False
    if not app.config["SECRET_KEY"] or app.config["SECRET_KEY"] == "change-me":
        raise RuntimeError("Set SECRET_KEY in backend/.env (see .env.example)")
    if app.config["ENABLE_DEV_LOGIN"] and app.config["SESSION_COOKIE_SECURE"]:
        raise RuntimeError("ENABLE_DEV_LOGIN must not be used with SESSION_COOKIE_SECURE (production).")
    app.config["STORAGE_DIR"].mkdir(parents=True, exist_ok=True)

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    limiter.init_app(app)
    init_stores(app)

    from app.api.admin import bp as admin_bp
    from app.api.auth import bp as auth_bp
    from app.api.data import bp as data_bp
    from app.api.downloads import bp as dl_bp
    from app.api.meta import bp as meta_bp
    from app.api.reports import bp as reports_bp

    for bp in (meta_bp, auth_bp, data_bp, dl_bp, admin_bp, reports_bp):
        app.register_blueprint(bp, url_prefix="/api")

    from app.cli import register_cli
    register_cli(app)

    @app.before_request
    def csrf_header_check():
        if request.method in UNSAFE and request.path.startswith("/api/"):
            if request.headers.get("X-Requested-With") != "XMLHttpRequest":
                return jsonify(error="Missing X-Requested-With header"), 403
        return None

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.errorhandler(HTTPException)
    def http_error(exc: HTTPException):
        return jsonify(error=exc.description or exc.name, status=exc.code), exc.code

    @app.errorhandler(Exception)
    def server_error(exc: Exception):
        app.logger.exception("Unhandled error")
        return jsonify(error=f"Internal server error: {exc}", status=500), 500

    return app
