"""City reports: start building, follow the progress, download the Word files.

  GET  /api/reports                          every city with its report status
  GET  /api/reports/<city_id>                status, progress and the list of files
  POST /api/reports/<city_id>                build (or rebuild) all reports of the city
  GET  /api/reports/<city_id>/files/<name>   one .docx
  GET  /api/reports/<city_id>/zip            all the reports of the city in one ZIP
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, redirect, request, send_file

from app.ext import data, limiter, published, report_jobs
from functools import wraps

from app.security import current_user, has_role, view_required
from app.storage import append_jsonl, now_iso

bp = Blueprint("reports", __name__)
SAFE_ID = re.compile(r"^[a-z0-9_\-]+$")
SAFE_FILE = re.compile(r"^[A-Za-z0-9_.\-]+\.docx$")
# about how long one report takes, for the time estimate on the page, until a real run has been timed
# on this server (9 s is a desktop computer; a small cloud instance is many times slower)
SECONDS_PER_REPORT = float(os.environ.get("REPORTS_SECONDS_PER_REPORT", "9"))
# seconds per report measured on this server, from the latest run that got anywhere
_measured = {"per_report": None}


def _elapsed(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except ValueError:
        return None


def _seconds_per_report(st: dict) -> float:
    """Seconds one report takes, from the run in progress when possible.

    The page shows (reports left) x (estimate_seconds / reports expected), so returning the real
    speed here makes its countdown right without changing the page."""
    done, total = st.get("done") or 0, st.get("total") or 0
    if st.get("state") == "running":
        el = _elapsed(st.get("started_at"))
        if el is not None and done >= 1:
            _measured["per_report"] = el / done
            return el / done
        if el is not None:  # nothing finished yet: it takes at least as long as it has run so far
            return max(_measured["per_report"] or SECONDS_PER_REPORT, el)
    elif st.get("state") == "done" and st.get("seconds") and total:
        _measured["per_report"] = float(st["seconds"]) / total
    return _measured["per_report"] or SECONDS_PER_REPORT


def _role() -> str:
    return current_app.config["REPORTS_ROLE"]


def reports_role_required(fn):
    """Building and downloading reports needs the role in REPORTS_ROLE (default: iit)."""
    @wraps(fn)
    def wrapper(*a, **kw):
        u = current_user()
        if u is None:
            abort(401, description="Please sign in.")
        if not has_role(u, _role()):
            abort(403, description="City reports are limited to users with an authorised IIT email address."
                  if _role() == "iit" else "City reports are limited to administrators.")
        return fn(*a, **kw)
    return wrapper


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _data_version(city_id: str) -> float:
    """Changes when the pipeline output or a curated name of the city changes."""
    d = data().dir
    folder = d / "cities" / city_id
    return max(_mtime(folder / f) for f in ("water_bodies.geojson", "wb_period_stats.parquet",
                                             "wb_period_stats.csv", "city_period_stats.csv")) \
        if folder.exists() else 0.0


def _city_or_404(city_id: str):
    if not SAFE_ID.match(city_id) or city_id not in data().cities():
        abort(404, description="Unknown city")
    cd = data().city(city_id)
    n = len(cd.wbs) if cd else 0
    return data().cities()[city_id]["properties"], n


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0.0
    except ValueError:
        return 0.0


def _published_for(city_id: str, st: dict, local_files: list) -> dict | None:
    """The city's reports in R2, unless a build on this server is under way or is newer."""
    pub = published().city(city_id) if published().enabled else None
    if pub is None or st.get("state") in ("running", "queued"):
        return None
    if local_files and st.get("state") == "done" and _ts(st.get("finished_at")) > _ts(pub.get("built_at")):
        return None
    return pub


def _github_estimate(n_reports: int) -> float:
    """Seconds from request to ready on the worker: pick-up and start, about 12 s a report 4 at a time, upload."""
    return 60 + 3.5 * n_reports


def _github_builds() -> bool:
    """Reports are built by GitHub Actions on request, not on this (slow, restarting) server."""
    return published().enabled and not current_app.config["REPORTS_SERVER_BUILD"]


def _summary(city_id: str, props: dict, n: int, look: bool = False) -> dict:
    """look: also check the city's GitHub release for a newer build (single-city requests)."""
    expected = n + (1 if n >= 2 else 0)
    if _github_builds():
        if look:  # a build published while this server was down or restarting
            published().refresh(city_id, every_s=300)
        req, lv = published().pending(city_id), published().live(city_id)
        base = {"city_id": city_id, "city_name": props.get("name"), "state_name": props.get("state"),
                "n_water_bodies": n, "n_reports_expected": expected, "queue_position": None,
                "finished_at": None, "seconds": None, "failed": [], "n_files": 0, "has_zip": False,
                "outdated": False}
        if lv and lv["state"] == "running":  # the worker is building it (it reports every few seconds)
            done = min(lv["done"], expected)
            if done >= 1:  # the page shows (reports left) x estimate / expected: use the real speed
                estimate = max(1.0, (_elapsed(lv["started_at"]) or 0.0) / done) * expected
            else:
                estimate = _github_estimate(expected)
            return {**base, "estimate_seconds": round(estimate), "status": "running", "stage": "building",
                    "done": done, "total": expected,
                    "message": f"Building the reports: {lv['message']}" if done else "Building the reports",
                    "requested_at": (req or {}).get("requested_at", lv["started_at"]),
                    "started_at": lv["started_at"]}
        if req and not published().expired(req):  # asked for, the worker has not started yet
            el = max(0.0, _elapsed(req["requested_at"]) or 0.0)
            return {**base, "estimate_seconds": round(max(30.0, _github_estimate(expected) - el)),
                    "status": "running", "stage": "waiting", "done": 0, "total": expected,
                    "message": "Waiting to start", "requested_at": req["requested_at"],
                    "started_at": req["requested_at"]}
        if lv and lv["state"] == "failed":
            return {**base, "estimate_seconds": round(_github_estimate(expected)), "status": "failed",
                    "stage": "failed", "done": 0, "total": expected,
                    "message": lv.get("message") or "The reports could not be built. Please generate them again.",
                    "requested_at": lv["started_at"], "started_at": lv["started_at"]}
    st = report_jobs().status(city_id)
    files, zp = report_jobs().files(city_id)
    pub = _published_for(city_id, st, files)
    if pub is not None:
        nf, total = len(pub["files"]), pub.get("total") or len(pub["files"])
        failed = pub.get("failed", [])
        msg = f"{nf} of {total} reports built" + (f"; failed: {'; '.join(failed)}" if failed else "")
        return {
            "city_id": city_id, "city_name": props.get("name"), "state_name": props.get("state"),
            "n_water_bodies": n, "n_reports_expected": n + (1 if n >= 2 else 0),
            "estimate_seconds": round(_github_estimate(expected) if _github_builds()
                                      else expected * _seconds_per_report(st) + 20),
            "status": "done", "stage": "done", "done": total, "total": total, "message": msg,
            "queue_position": None, "requested_at": pub.get("built_at"), "started_at": pub.get("built_at"),
            "finished_at": pub.get("built_at"), "seconds": pub.get("seconds"), "failed": failed,
            "n_files": nf, "has_zip": bool(pub.get("zip")), "outdated": False, "published": True,
        }
    dv = _data_version(city_id)
    ready = st.get("state") == "done" and bool(files)
    return {
        "city_id": city_id, "city_name": props.get("name"), "state_name": props.get("state"),
        "n_water_bodies": n,
        "n_reports_expected": n + (1 if n >= 2 else 0),
        "estimate_seconds": round(_github_estimate(expected) if _github_builds()
                                  else expected * _seconds_per_report(st) + (20 if st.get("state") != "running" else 0)),
        "status": st.get("state", "none"),
        "stage": st.get("stage"), "done": st.get("done", 0), "total": st.get("total", 0),
        "message": st.get("message"), "queue_position": st.get("queue_position"),
        "requested_at": st.get("requested_at"), "started_at": st.get("started_at"),
        "finished_at": st.get("finished_at"), "seconds": st.get("seconds"), "failed": st.get("failed", []),
        "n_files": len(files), "has_zip": zp is not None,
        "outdated": bool(ready and st.get("data_version") and dv > float(st["data_version"]) + 1),
    }


def _log(item: str, kind: str) -> None:
    u = current_user()
    append_jsonl(current_app.config["STORAGE_DIR"] / "download_log.jsonl", {
        "time": now_iso(), "user_id": u["id"] if u else None, "email": u["email"] if u else None,
        "item": item[:500], "kind": kind, "ip": request.remote_addr})


@bp.get("/reports")
@view_required
def list_reports():
    with_files = set(data().city_ids_with_files())
    if _github_builds():  # pick up cities published since the last deploy
        published().refresh_all(sorted(with_files))
    items = []
    for cid, c in data().cities().items():
        cd = data().city(cid) if cid in with_files else None
        n = len(cd.wbs) if cd else 0
        items.append(_summary(cid, c["properties"], n))
    items.sort(key=lambda x: x["city_name"] or "")
    u = current_user()
    return jsonify(items=items, can_generate=has_role(u, _role()), can_download=has_role(u, _role()),
                   role_needed=_role())


@bp.post("/reports/worker/<city_id>")
@limiter.limit("600 per hour")
def worker_report(city_id):
    """Progress and results from the report worker (GitHub Actions), signed by GitHub."""
    from app.worker_auth import verify_worker
    _city_or_404(city_id)
    try:
        verify_worker(request.headers.get("Authorization"), current_app.config["REPORTS_GITHUB_REPO"])
    except ValueError as e:
        abort(401, description=str(e))
    published().worker_update(city_id, request.get_json(silent=True) or {})
    return jsonify(ok=True)


@bp.get("/reports/requests")
@limiter.limit("120 per hour")
def build_requests():
    """Cities waiting to be built, for the GitHub Actions workflow (only city ids and times)."""
    pend = published().all_pending() if _github_builds() else {}
    building = sorted(c for c in published().live_cities() if (published().live(c) or {}).get("state") == "running")
    return jsonify(cities=[{"city_id": c, "requested_at": r["requested_at"]} for c, r in sorted(pend.items())
                           if not published().expired(r)],
                   building=building)


@bp.get("/reports/<city_id>")
@view_required
def city_report(city_id):
    props, n = _city_or_404(city_id)
    out = _summary(city_id, props, n, look=True)
    files = published().files(city_id) if out.get("published") else report_jobs().files(city_id)[0]
    u = current_user()
    out.update(files=files, can_generate=has_role(u, _role()), can_download=has_role(u, _role()),
               role_needed=_role())
    return jsonify(out)


@bp.post("/reports/<city_id>")
@reports_role_required
@limiter.limit("20 per hour")
def start_reports(city_id):
    props, n = _city_or_404(city_id)
    if n == 0:
        abort(400, description=f"{props.get('name')} has no mapped water bodies, so there is nothing to report.")
    u = current_user()
    if _github_builds():
        # Built by GitHub Actions (.github/workflows/city-reports.yml), which picks up the request within
        # a few minutes. Building here is many times slower and is lost whenever the server restarts.
        req, lv = published().pending(city_id), published().live(city_id)
        if (req and not published().expired(req)) or (lv and lv["state"] == "running"):
            abort(409, description="The reports of this city are already being built.")
        published().request(city_id, u["email"] if u else None)
        _log(f"reports:{city_id}", "report_build")
        out = _summary(city_id, props, n)
        out.update(files=[], can_generate=True, can_download=True, role_needed=_role())
        return jsonify(out), 202
    try:
        report_jobs().start(city_id, u["email"] if u else None, _data_version(city_id))
    except RuntimeError as e:
        abort(409, description=str(e))
    _log(f"reports:{city_id}", "report_build")
    out = _summary(city_id, props, n)
    out.update(files=[], can_generate=True, can_download=True, role_needed=_role())
    return jsonify(out), 202


@bp.get("/reports/<city_id>/files/<name>")
@reports_role_required
@limiter.limit("300 per hour")
def report_file(city_id, name):
    _city_or_404(city_id)
    if not SAFE_FILE.match(name):
        abort(400)
    if _published_for(city_id, report_jobs().status(city_id), report_jobs().files(city_id)[0]):
        url = published().url(city_id, name)
        if url:
            _log(f"report:{city_id}/{name}", "report_file")
            return redirect(url, code=302)
    f = report_jobs().find_file(city_id, name)
    if f is None:
        abort(404, description="Report not found. Build the reports of this city first.")
    _log(f"report:{city_id}/{name}", "report_file")
    return send_file(f, as_attachment=True, download_name=f.name,
                     mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@bp.get("/reports/<city_id>/zip")
@reports_role_required
@limiter.limit("60 per hour")
def report_zip(city_id):
    _city_or_404(city_id)
    files, zp = report_jobs().files(city_id)
    if _published_for(city_id, report_jobs().status(city_id), files):
        url = published().url(city_id)
        if url:
            _log(f"reports_zip:{city_id}", "report_zip")
            return redirect(url, code=302)
    if zp is None:
        abort(404, description="No reports yet. Build the reports of this city first.")
    _log(f"reports_zip:{city_id}", "report_zip")
    return send_file(zp, as_attachment=True, download_name=zp.name, mimetype="application/zip")
