"""Who is signed in, what role they have, and route guards.

Roles (low to high): general < iit < admin
  general - any Google account: view and query
  iit     - verified email on an allowed IIT domain: bulk downloads
  admin   - ADMIN_EMAILS or set by another admin
Every check happens here on the server. The frontend only hides buttons.
"""
from __future__ import annotations

from functools import wraps

from flask import abort, current_app, g, session

from app.ext import users
from app.storage import effective_role

ROLE_RANK = {"general": 1, "iit": 2, "admin": 3}
VALID_ROLES = tuple(ROLE_RANK)


def domain_allowed(email: str, hd: str | None, domains: list[str]) -> bool:
    email = (email or "").lower()
    dom = email.rsplit("@", 1)[-1] if "@" in email else ""
    for d in domains:
        if hd and (hd.lower() == d or hd.lower().endswith("." + d)):
            return True
        if dom == d or dom.endswith("." + d):
            return True
    return False


def compute_auto_role(email: str, hd: str | None, email_verified: bool) -> str:
    cfg = current_app.config
    if not email_verified:
        return "general"
    if email.lower() in cfg["ADMIN_EMAILS"]:
        return "admin"
    if domain_allowed(email, hd, cfg["IIT_DOMAINS"]):
        return "iit"
    return "general"


def current_user() -> dict | None:
    if "user" in g:
        return g.user
    # Identify the user by the email in the signed session cookie, not by the numeric id: ids are
    # handed out again if users.json is lost, which would sign one person in as another.
    email = session.get("email")
    u = users().by_email(email) if email else None
    if u is None and email:
        # users.json was lost (server restarted on an ephemeral disk): rebuild the record from the
        # Google profile that was verified at sign-in.
        p = session.get("profile") or {}
        verified = bool(p.get("email_verified"))
        u = users().upsert(email, name=p.get("name"), picture=p.get("picture"), hd=p.get("hd"),
                           email_verified=verified, auto_role=compute_auto_role(email, p.get("hd"), verified))
    if u is not None and session.get("uid") != u["id"]:
        session["uid"] = u["id"]
    if u is not None and u.get("is_blocked"):
        session.clear()
        u = None
    g.user = u
    return u


def role_of(u: dict | None) -> str | None:
    return effective_role(u) if u else None


def has_role(u: dict | None, role: str) -> bool:
    return bool(u) and ROLE_RANK.get(effective_role(u), 0) >= ROLE_RANK[role]


def view_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if current_app.config["REQUIRE_LOGIN_TO_VIEW"] and current_user() is None:
            abort(401, description="Please sign in with Google to view this data.")
        return fn(*a, **kw)
    return wrapper


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if current_user() is None:
            abort(401, description="Please sign in.")
        return fn(*a, **kw)
    return wrapper


def role_required(role: str):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            u = current_user()
            if u is None:
                abort(401, description="Please sign in.")
            if not has_role(u, role):
                msg = ("Bulk downloads are limited to users with an authorised IIT email address."
                       if role == "iit" else "Administrator access required.")
                abort(403, description=msg)
            return fn(*a, **kw)
        return wrapper
    return deco
