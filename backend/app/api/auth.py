"""Google sign-in (ID token verified on the server) and session handling."""
from __future__ import annotations

from flask import Blueprint, abort, current_app, jsonify, request, session
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.ext import limiter, requests_store, users
from app.security import compute_auto_role, current_user, login_required, role_of
from app.storage import now_iso, public_user

bp = Blueprint("auth", __name__)
_google_req = google_requests.Request()


def _start_session(user: dict) -> None:
    session.clear()
    session["uid"] = user["id"]
    # The signed cookie also carries the verified Google profile, so the user can be restored if the
    # server's user list is lost (Render's free disk is wiped on every restart). See current_user().
    session["email"] = user["email"]
    session["profile"] = {k: user.get(k) for k in ("name", "picture", "hd", "email_verified")}
    session.permanent = True


def _me_payload(user: dict | None) -> dict:
    if user is None:
        return {"user": None}
    return {"user": public_user(user), "has_pending_request": requests_store().pending_for(user["id"]) is not None}


@bp.post("/auth/google")
@limiter.limit("20 per minute")
def google_login():
    client_id = current_app.config["GOOGLE_CLIENT_ID"]
    if not client_id:
        abort(500, description="GOOGLE_CLIENT_ID is not configured on the server.")
    token = (request.get_json(silent=True) or {}).get("credential")
    if not token:
        abort(400, description="Missing Google credential.")
    try:
        info = id_token.verify_oauth2_token(token, _google_req, client_id, clock_skew_in_seconds=10)
    except ValueError as exc:
        abort(401, description=f"Google sign-in could not be verified: {exc}")
    email = (info.get("email") or "").lower()
    if not email:
        abort(401, description="Google account has no email address.")
    existing = users().by_email(email)
    if existing and existing.get("is_blocked"):
        abort(403, description="This account has been blocked by an administrator.")
    verified = bool(info.get("email_verified"))
    hd = info.get("hd")
    u = users().upsert(email, name=info.get("name"), picture=info.get("picture"), hd=hd,
                       email_verified=verified, auto_role=compute_auto_role(email, hd, verified),
                       last_login=now_iso())
    _start_session(u)
    return jsonify(_me_payload(u))


@bp.post("/auth/dev-login")
def dev_login():
    """Local testing only (ENABLE_DEV_LOGIN=true). Try each role without Google."""
    if not current_app.config["ENABLE_DEV_LOGIN"]:
        abort(404)
    email = ((request.get_json(silent=True) or {}).get("email") or "").strip().lower()
    if "@" not in email:
        abort(400, description="Give an email address.")
    u = users().upsert(email, name=email.split("@")[0], email_verified=True,
                       auto_role=compute_auto_role(email, None, True), last_login=now_iso())
    _start_session(u)
    return jsonify(_me_payload(u))


@bp.post("/auth/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@bp.get("/auth/me")
def me():
    return jsonify(_me_payload(current_user()))


@bp.post("/access-requests")
@login_required
@limiter.limit("5 per day")
def create_access_request():
    u = current_user()
    if role_of(u) in ("iit", "admin"):
        abort(400, description="You already have download access.")
    body = request.get_json(silent=True) or {}
    inst = (body.get("institution") or "").strip()[:300]
    purpose = (body.get("purpose") or "").strip()[:4000]
    if not inst or not purpose:
        abort(400, description="Institution and purpose are required.")
    if requests_store().pending_for(u["id"]):
        abort(400, description="You already have a pending request.")
    requests_store().add(u["id"], inst, purpose)
    return jsonify(ok=True)
