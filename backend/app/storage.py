"""Users, access requests and logs as small JSON files (no database).

  storage/users.json            list of users
  storage/access_requests.json  list of requests
  storage/download_log.jsonl    one line per download
  storage/name_edits.jsonl      one line per rename

Writes are atomic (write to .tmp, then replace) and guarded by a lock.
Fine for one server process. With several Gunicorn workers, use --workers 1
or move to a database later.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

_lock = threading.RLock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(path: Path, default):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    tmp.replace(path)


def append_jsonl(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock, open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def read_jsonl(path: Path, limit: int = 1000) -> list[dict]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    out = []
    for ln in reversed(lines[-limit:]):
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def effective_role(u: dict) -> str:
    return u.get("role_override") or u.get("auto_role") or "general"


def public_user(u: dict) -> dict:
    d = {k: u.get(k) for k in ("id", "email", "name", "picture", "auto_role", "role_override",
                                "is_blocked", "hd", "created_at", "last_login")}
    d["role"] = effective_role(u)
    d["is_blocked"] = bool(d["is_blocked"])
    return d


class UserStore:
    def __init__(self, folder: Path):
        self.path = folder / "users.json"

    def all(self) -> list[dict]:
        with _lock:
            return _read(self.path, [])

    def get(self, uid: int | None) -> dict | None:
        if uid is None:
            return None
        return next((u for u in self.all() if u["id"] == uid), None)

    def by_email(self, email: str) -> dict | None:
        email = email.lower()
        return next((u for u in self.all() if u["email"] == email), None)

    def upsert(self, email: str, **fields) -> dict:
        email = email.lower()
        with _lock:
            users = _read(self.path, [])
            u = next((x for x in users if x["email"] == email), None)
            if u is None:
                u = {"id": max([x["id"] for x in users], default=0) + 1, "email": email,
                     "name": None, "picture": None, "hd": None, "email_verified": False,
                     "auto_role": "general", "role_override": None, "is_blocked": False,
                     "created_at": now_iso(), "last_login": None}
                users.append(u)
            u.update(fields)
            _write(self.path, users)
            return u

    def update(self, uid: int, **fields) -> dict | None:
        with _lock:
            users = _read(self.path, [])
            u = next((x for x in users if x["id"] == uid), None)
            if u is None:
                return None
            u.update(fields)
            _write(self.path, users)
            return u


class RequestStore:
    def __init__(self, folder: Path):
        self.path = folder / "access_requests.json"

    def all(self) -> list[dict]:
        with _lock:
            return _read(self.path, [])

    def pending_for(self, user_id: int) -> dict | None:
        return next((r for r in self.all() if r["user_id"] == user_id and r["status"] == "pending"), None)

    def add(self, user_id: int, institution: str, purpose: str) -> dict:
        with _lock:
            rows = _read(self.path, [])
            r = {"id": max([x["id"] for x in rows], default=0) + 1, "user_id": user_id,
                 "institution": institution, "purpose": purpose, "status": "pending",
                 "created_at": now_iso(), "decided_at": None, "decided_by": None}
            rows.append(r)
            _write(self.path, rows)
            return r

    def decide(self, req_id: int, status: str, by: int) -> dict | None:
        with _lock:
            rows = _read(self.path, [])
            r = next((x for x in rows if x["id"] == req_id), None)
            if r is None:
                return None
            r.update(status=status, decided_at=now_iso(), decided_by=by)
            _write(self.path, rows)
            return r
