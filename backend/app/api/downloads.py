"""Downloads with access control and an audit log (files only, no database)."""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, jsonify, request, send_file

from app.ext import data, limiter
from app.security import current_user, has_role, login_required, role_required
from app.services import read_json_file, wq_bands
from app.storage import append_jsonl, now_iso
from app.store import AREA_COLS, WQ_STATS

bp = Blueprint("downloads", __name__)
SAFE_ID = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _release_root() -> Path:
    c = current_app.config
    return (c["RELEASE_DIR"] / c["RELEASE_VERSION"]).resolve()


def _manifest() -> dict | None:
    return read_json_file(_release_root() / "manifest.json")


def _log(item: str, kind: str) -> None:
    u = current_user()
    append_jsonl(current_app.config["STORAGE_DIR"] / "download_log.jsonl", {
        "time": now_iso(), "user_id": u["id"] if u else None, "email": u["email"] if u else None,
        "item": item[:500], "kind": kind, "ip": request.remote_addr})


@bp.get("/downloads/catalog")
def catalog():
    m = _manifest()
    can_bulk = has_role(current_user(), "iit")
    if not m:
        return jsonify(release=None, items=[], can_bulk=can_bulk, public_wb_csv=current_app.config["PUBLIC_WB_CSV"])
    names = {cid: c["properties"].get("name") for cid, c in data().cities().items()}
    items = [{k: it.get(k) for k in ("id", "title", "scope", "city_id", "format", "size_bytes", "sha256")}
             | {"city_name": names.get(it.get("city_id")), "allowed": can_bulk} for it in m.get("items", [])]
    return jsonify(release=m.get("release"), title=m.get("title"), license=m.get("license"),
                   created=m.get("created"), items=items, can_bulk=can_bulk,
                   public_wb_csv=current_app.config["PUBLIC_WB_CSV"])


@bp.get("/downloads/file/<item_id>")
@role_required("iit")
@limiter.limit("60 per hour")
def download_file(item_id):
    if not SAFE_ID.match(item_id):
        abort(400)
    item = next((it for it in (_manifest() or {}).get("items", []) if it["id"] == item_id), None)
    if item is None:
        abort(404, description="File not in the current release")
    root = _release_root()
    path = (root / item["path"]).resolve()
    if root not in path.parents or not path.is_file():
        abort(404)
    _log(item["path"], "release_file")
    if current_app.config["USE_X_ACCEL"]:
        resp = Response(status=200)
        resp.headers["X-Accel-Redirect"] = f"{current_app.config['X_ACCEL_PREFIX']}/{item['path']}"
        resp.headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
        resp.headers["Content-Type"] = "application/octet-stream"
        return resp
    return send_file(path, as_attachment=True, download_name=path.name)


def _header() -> list[str]:
    return ["wb_uid", "name", "city_id", "period", "year", "month", "qc_flag"] + AREA_COLS + \
           [f"{b}_{s}" for b in wq_bands() for s in WQ_STATS]


def _row(uid: str, name: str, city_id: str, s: dict) -> list:
    r = [uid, name, city_id, s["period"], s["year"], s["month"], s["qc_flag"]]
    r += [s.get(c) for c in AREA_COLS]
    for b in wq_bands():
        v = s["wq"].get(b) or {}
        r += [v.get(k) for k in WQ_STATS]
    return r


@bp.get("/downloads/waterbody/<uid>.csv")
@login_required
@limiter.limit("120 per hour")
def waterbody_csv(uid):
    if not (current_app.config["PUBLIC_WB_CSV"] or has_role(current_user(), "iit")):
        abort(403, description="Downloads are limited to users with an authorised IIT email address.")
    cd, w = data().find_wb(uid)
    if w is None:
        abort(404)
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(_header())
    for s in cd.rows_for(uid):
        wr.writerow(_row(uid, w["properties"].get("name"), cd.city_id, s))
    _log(f"waterbody:{uid}", "wb_csv")
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="water_body_{uid}.csv"'})


@bp.post("/downloads/custom")
@role_required("iit")
@limiter.limit("20 per hour")
def custom_export():
    body = request.get_json(silent=True) or {}
    cities = [c for c in body.get("cities", []) if isinstance(c, str) and c in data().cities()]
    start, end = body.get("start"), body.get("end")
    months = {int(m) for m in body.get("months", []) if str(m).isdigit()}
    qc = set(body.get("qc") or ["ok", "low_coverage", "no_images"])
    with_geom = bool(body.get("include_geometry", False))
    if not cities:
        abort(400, description="Choose at least one city.")
    limit = current_app.config["CUSTOM_EXPORT_MAX_ROWS"]
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(_header())
    n = 0
    feats = []
    for cid in cities:
        cd = data().city(cid)
        for uid in cd.order:
            name = cd.wbs[uid]["properties"].get("name")
            for s in cd.rows_for(uid):
                if start and s["period"] < start:
                    continue
                if end and s["period"] > end:
                    continue
                if months and s["month"] not in months:
                    continue
                if s["qc_flag"] not in qc:
                    continue
                n += 1
                if n > limit:
                    abort(400, description=f"More than {limit} rows selected. Narrow the selection or use the prebuilt bundles.")
                wr.writerow(_row(uid, name, cid, s))
            if with_geom:
                feats.append({"type": "Feature", "geometry": cd.wbs[uid]["geometry"],
                              "properties": {"city_id": cid, **cd.wbs[uid]["properties"]}})
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("wb_period_stats.csv", buf.getvalue())
        if with_geom:
            z.writestr("water_bodies.geojson", json.dumps({"type": "FeatureCollection", "features": feats}))
        z.writestr("README.txt",
                   "Custom export from the Urban Water Body Analyzer.\n"
                   f"Cities: {', '.join(cities)}\nFrom: {start or 'first'}  To: {end or 'last'}\n"
                   f"Months: {sorted(months) or 'all'}\nQC flags: {sorted(qc)}\nRows: {n}\n"
                   "Column descriptions: DATA_DICTIONARY.csv in the full release.\n"
                   "Water quality values are indicative (not calibrated with field data).\n")
    _log(f"custom:{','.join(cities)}:{start}:{end}", "custom")
    return Response(mem.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="uwba_custom_export.zip"'})
