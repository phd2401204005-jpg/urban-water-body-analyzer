"""Administrator endpoints. Curation is written straight into data/processed/curation/,
the same files the pipeline reads, so no export step is needed."""
from __future__ import annotations

import csv
import json
import threading

from flask import Blueprint, abort, current_app, jsonify, request
from shapely.geometry import MultiPolygon, Polygon, mapping, shape

from app.ext import data, requests_store, users
from app.security import VALID_ROLES, current_user, role_required
from app.services import geohash, read_runs
from app.storage import append_jsonl, now_iso, public_user, read_jsonl
from app.store import spherical_area_ha

bp = Blueprint("admin", __name__)
_lock = threading.RLock()


def _cur_dir():
    d = current_app.config["DATA_DIR"] / "curation"
    d.mkdir(parents=True, exist_ok=True)
    return d


@bp.get("/admin/users")
@role_required("admin")
def list_users():
    s = (request.args.get("q") or "").strip().lower()
    us = [u for u in users().all() if not s or s in u["email"]]
    us.sort(key=lambda u: u.get("created_at") or "", reverse=True)
    return jsonify(items=[public_user(u) for u in us[:500]])


@bp.patch("/admin/users/<int:user_id>")
@role_required("admin")
def update_user(user_id):
    u = users().get(user_id)
    if u is None:
        abort(404)
    body = request.get_json(silent=True) or {}
    me = current_user()
    fields = {}
    if "role_override" in body:
        r = body["role_override"]
        if r not in (None, "") and r not in VALID_ROLES:
            abort(400, description="Unknown role")
        if u["id"] == me["id"] and r not in (None, "", "admin"):
            abort(400, description="You cannot remove your own admin role.")
        fields["role_override"] = r or None
    if "is_blocked" in body:
        if u["id"] == me["id"]:
            abort(400, description="You cannot block yourself.")
        fields["is_blocked"] = bool(body["is_blocked"])
    return jsonify(public_user(users().update(user_id, **fields)))


@bp.get("/admin/access-requests")
@role_required("admin")
def access_requests():
    rows = sorted(requests_store().all(), key=lambda r: r["created_at"], reverse=True)
    return jsonify(items=[{**r, "user": public_user(users().get(r["user_id"])) if users().get(r["user_id"]) else None}
                          for r in rows[:500]])


@bp.patch("/admin/access-requests/<int:req_id>")
@role_required("admin")
def decide_request(req_id):
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("approved", "rejected"):
        abort(400, description="status must be approved or rejected")
    r = requests_store().decide(req_id, status, current_user()["id"])
    if r is None:
        abort(404)
    if status == "approved":
        u = users().get(r["user_id"])
        if u and not u.get("role_override") and u.get("auto_role") == "general":
            users().update(u["id"], role_override="iit")
    return jsonify(ok=True)


@bp.get("/admin/download-log")
@role_required("admin")
def download_log():
    rows = read_jsonl(current_app.config["STORAGE_DIR"] / "download_log.jsonl", 1000)
    return jsonify(items=[{"id": i, "created_at": r.get("time"), **r} for i, r in enumerate(rows)])


@bp.get("/admin/runs")
@role_required("admin")
def runs():
    return jsonify(items=read_runs(100))


@bp.patch("/admin/waterbodies/<uid>")
@role_required("admin")
def rename_wb(uid):
    cd, w = data().find_wb(uid)
    if w is None:
        abort(404)
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not name or len(name) > 300:
        abort(400, description="Name must be 1-300 characters.")
    with _lock:
        p = _cur_dir() / "curated_names.csv"
        rows = []
        if p.exists():
            with open(p, "r", encoding="utf-8", newline="") as fh:
                rows = [r for r in csv.DictReader(fh) if r.get("wb_uid") != uid]
        rows.append({"wb_uid": uid, "city_id": cd.city_id, "name": name})
        with open(p, "w", encoding="utf-8", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=["wb_uid", "city_id", "name"])
            wr.writeheader()
            wr.writerows(rows)
    append_jsonl(current_app.config["STORAGE_DIR"] / "name_edits.jsonl", {
        "time": now_iso(), "wb_uid": uid, "old_name": w["properties"].get("name"), "new_name": name,
        "user": current_user()["email"]})
    return jsonify(ok=True, uid=uid, name=name)


def _manual_path():
    return _cur_dir() / "manual_waterbodies.geojson"


def _read_manual() -> list[dict]:
    p = _manual_path()
    if not p.exists():
        return []
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh).get("features", [])


def _write_manual(feats: list[dict]) -> None:
    p = _manual_path()
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"type": "FeatureCollection", "features": feats}, fh)
    tmp.replace(p)


@bp.post("/admin/waterbodies")
@role_required("admin")
def add_manual_wb():
    """A water body the automatic method missed. Its statistics appear after the next
    pipeline run (python -m wbpipe inventory + stats for that city)."""
    body = request.get_json(silent=True) or {}
    city_id = body.get("city_id") or ""
    if city_id not in data().cities():
        abort(400, description="Unknown city")
    try:
        g = shape(body["geometry"])
    except Exception:
        abort(400, description="Invalid geometry")
    if isinstance(g, Polygon):
        g = MultiPolygon([g])
    if not isinstance(g, MultiPolygon) or not g.is_valid or g.is_empty:
        abort(400, description="Draw a simple polygon (at least 3 points, edges must not cross).")
    c = g.centroid
    with _lock:
        feats = _read_manual()
        taken = {f["properties"]["wb_uid"] for f in feats}
        k = 9
        uid = geohash(c.y, c.x, k)
        while (uid in taken or data().find_wb(uid)[1] is not None) and k < 12:
            k += 1
            uid = geohash(c.y, c.x, k)
        if uid in taken or data().find_wb(uid)[1] is not None:
            abort(409, description="A water body already exists at this location.")
        geom = mapping(g)
        geom = json.loads(json.dumps(geom))  # tuples -> lists
        area = spherical_area_ha(geom)
        name = (body.get("name") or "").strip()[:300] or f"Manual {uid}"
        feats.append({"type": "Feature", "geometry": geom, "properties": {
            "wb_uid": uid, "city_id": city_id, "name": name, "name_source": "curated", "manual": True,
            "area_ha": area, "centroid_lon": c.x, "centroid_lat": c.y, "wb_no": None,
            "inventory_version": "manual", "created_by": current_user()["email"], "created_at": now_iso()}})
        _write_manual(feats)
    return jsonify(ok=True, uid=uid, area_ha=area)


@bp.delete("/admin/waterbodies/<uid>")
@role_required("admin")
def delete_manual_wb(uid):
    with _lock:
        feats = _read_manual()
        keep = [f for f in feats if f["properties"]["wb_uid"] != uid]
        if len(keep) == len(feats):
            abort(400, description="Only manually added water bodies (not yet in the inventory) can be deleted.")
        _write_manual(keep)
    return jsonify(ok=True)
