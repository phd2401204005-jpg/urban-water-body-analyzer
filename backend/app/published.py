"""Reports built on a desktop computer and stored outside Render (see reports/build_all.py).

reports/published/manifest.json (committed to git) lists every city's files. Each file has either
  "url": a public link, e.g. a GitHub release asset (reports/publish_github.py), or
  "key": an object in a private Cloudflare R2 bucket (reports/publish_r2.py), served through a
         short-lived signed link; needs R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET.
The backend checks the user's sign-in and role as for any download, then redirects to the file, so the
files never pass through this server. REPORTS_MANIFEST sets the path of the manifest.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests


def _q(s: str, safe: str = "-_.~") -> str:
    return quote(s, safe=safe)


def presign_get(account_id: str, access_key: str, secret_key: str, bucket: str, key: str,
                expires: int = 600, filename: str | None = None, now: datetime | None = None) -> str:
    """A signed GET link to an object in R2 (AWS Signature V4, query-string form)."""
    now = now or datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    region, service = "auto", "s3"
    host = f"{account_id}.r2.cloudflarestorage.com"
    scope = f"{day}/{region}/{service}/aws4_request"
    path = "/" + _q(bucket) + "/" + "/".join(_q(p) for p in key.split("/"))
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    if filename:
        params["response-content-disposition"] = f'attachment; filename="{filename}"'
    query = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(params.items()))
    canonical = "\n".join(["GET", path, query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])

    def h(k: bytes, msg: str) -> bytes:
        return hmac.new(k, msg.encode(), hashlib.sha256).digest()

    k = h(h(h(h(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{path}?{query}&X-Amz-Signature={sig}"


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0.0
    except ValueError:
        return 0.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PublishedReports:
    """Committed manifest + newer builds found in the GitHub releases + build requests for GitHub Actions.

    Generate on the reports page records a request (requests.json). The workflow
    .github/workflows/city-reports.yml asks for the requests every few minutes (GET /api/reports/requests),
    builds those cities and uploads them to the release reports-<city_id>, with a manifest.json. This
    class reads that manifest, so a new build shows up without a redeploy.
    """
    REQUEST_TIMEOUT_S = 3 * 3600  # a request not built by then is reported as failed

    def __init__(self, manifest: Path, account_id: str, access_key: str, secret_key: str, bucket: str,
                 storage: Path | None = None, github_repo: str = ""):
        self.manifest = manifest
        self.creds = (account_id, access_key, secret_key, bucket)
        self.repo = github_repo
        self._lock = threading.RLock()  # refresh() calls city() while holding it
        self._mtime = None
        self._cities: dict = {}
        self._req_path = (storage / "report_requests.json") if storage else None
        self._overlay_path = (storage / "report_overlay.json") if storage else None
        self._requests: dict = self._read(self._req_path)
        self._overlay: dict = self._read(self._overlay_path)
        self._checked: dict[str, float] = {}
        self._live_path = (storage / "report_live.json") if storage else None
        self._live: dict = self._read(self._live_path)  # what the worker last told us, per city

    @staticmethod
    def _read(p: Path | None) -> dict:
        try:
            return json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _write(p: Path | None, data: dict) -> None:
        if not p:
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)

    # ---------------- build requests (GitHub Actions)
    def request(self, city_id: str, by: str | None) -> dict:
        with self._lock:
            self._requests[city_id] = {"requested_at": _now_iso(), "requested_by": by}
            self._write(self._req_path, self._requests)
            self._checked.pop(city_id, None)
            return self._requests[city_id]

    def pending(self, city_id: str) -> dict | None:
        return self._requests.get(city_id)

    LIVE_STALE_S = 180  # no word from the worker for this long: the build stopped

    def worker_update(self, city_id: str, body: dict) -> None:
        """The worker's report (POST /api/reports/worker/<city>): running, done (with the files) or failed."""
        state = body.get("state")
        with self._lock:
            if state == "done" and body.get("entry", {}).get("files"):
                self._overlay[city_id] = body["entry"]
                self._write(self._overlay_path, self._overlay)
                self._live.pop(city_id, None)
                req = self._requests.get(city_id)
                if req and _ts(body["entry"].get("built_at")) >= _ts(req["requested_at"]) - 60:
                    del self._requests[city_id]
                    self._write(self._req_path, self._requests)
            else:
                self._live[city_id] = {
                    "state": "failed" if state == "failed" else "running",
                    "started_at": body.get("started_at") or _now_iso(), "updated_at": _now_iso(),
                    "done": int(body.get("done") or 0), "total": int(body.get("total") or 0),
                    "message": str(body.get("message") or "")[:300],
                }
                if state == "failed":
                    self._requests.pop(city_id, None)
                    self._write(self._req_path, self._requests)
            self._write(self._live_path, self._live)

    def live_cities(self) -> list[str]:
        return list(self._live)

    def live(self, city_id: str) -> dict | None:
        """The worker's status of a build of this city, if one is running or just failed."""
        lv = self._live.get(city_id)
        if not lv:
            return None
        if lv["state"] == "running" and time.time() - _ts(lv["updated_at"]) > self.LIVE_STALE_S:
            return {**lv, "state": "failed", "message": "The build stopped. Please generate the reports again."}
        if lv["state"] == "failed" and time.time() - _ts(lv["updated_at"]) > 6 * 3600:
            return None
        cur = self.city(city_id)
        if cur and _ts(cur.get("built_at")) >= _ts(lv["started_at"]):
            return None  # a newer build has been published since
        return lv

    def all_pending(self) -> dict:
        return dict(self._requests)

    def expired(self, req: dict) -> bool:
        return time.time() - _ts(req.get("requested_at")) > self.REQUEST_TIMEOUT_S

    def refresh(self, city_id: str, every_s: float) -> None:
        """Look for a newer build in the city's GitHub release (at most once every every_s seconds)."""
        if not self.repo:
            return
        now = time.time()
        if now - self._checked.get(city_id, 0) < every_s:
            return
        self._checked[city_id] = now
        base = f"https://github.com/{self.repo}/releases/download/reports-{city_id}"
        url = f"{base}/manifest.json"
        try:
            r = requests.get(url, timeout=10)
            if r.status_code != 200:
                return
            remote = r.json()
        except (requests.RequestException, ValueError):
            return
        if not remote.get("files"):
            return
        with self._lock:
            cur = self.city(city_id)
            if cur is None or _ts(remote.get("built_at")) > _ts(cur.get("built_at")):
                self._overlay[city_id] = remote
                self._write(self._overlay_path, self._overlay)
            req = self._requests.get(city_id)
            if req and _ts(remote.get("built_at")) >= _ts(req["requested_at"]):
                del self._requests[city_id]
                self._write(self._req_path, self._requests)

    @property
    def enabled(self) -> bool:
        return self.manifest.exists()

    def _load(self) -> dict:
        if not self.enabled:
            return {}
        with self._lock:
            m = self.manifest.stat().st_mtime
            if m != self._mtime:
                self._cities = json.loads(self.manifest.read_text(encoding="utf-8")).get("cities", {})
                self._mtime = m
            return self._cities

    def refresh_all(self, city_ids: list[str], every_s: float = 600) -> None:
        """Look for new builds of every city, in the background (at most one sweep at a time)."""
        if not self.repo or getattr(self, "_sweeping", False):
            return

        def sweep():
            try:
                for c in city_ids:
                    self.refresh(c, every_s)
            finally:
                self._sweeping = False

        self._sweeping = True
        threading.Thread(target=sweep, name="report-sweep", daemon=True).start()

    def city(self, city_id: str) -> dict | None:
        a, b = self._load().get(city_id), self._overlay.get(city_id)
        if a and b:
            return b if _ts(b.get("built_at")) > _ts(a.get("built_at")) else a
        return a or b

    def files(self, city_id: str) -> list[dict]:
        c = self.city(city_id)
        return [{"name": f["name"], "size_bytes": f["size_bytes"], "kind": f["kind"]} for f in c["files"]] if c else []

    def url(self, city_id: str, name: str | None = None) -> str | None:
        """Signed link to one report (name) or to the city's ZIP (no name)."""
        c = self.city(city_id)
        if not c:
            return None
        if name is None:
            obj = c.get("zip")
        else:
            obj = next((f for f in c["files"] if f["name"] == name), None)
        if not obj:
            return None
        if obj.get("url"):
            return obj["url"]
        if obj.get("key") and all(self.creds):
            return presign_get(*self.creds, key=obj["key"], filename=obj["name"])
        return None
