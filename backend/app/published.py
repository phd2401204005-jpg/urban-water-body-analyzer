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
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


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


class PublishedReports:
    def __init__(self, manifest: Path, account_id: str, access_key: str, secret_key: str, bucket: str):
        self.manifest = manifest
        self.creds = (account_id, access_key, secret_key, bucket)
        self._lock = threading.Lock()
        self._mtime = None
        self._cities: dict = {}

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

    def city(self, city_id: str) -> dict | None:
        return self._load().get(city_id)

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
