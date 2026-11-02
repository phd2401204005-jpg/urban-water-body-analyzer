"""Site metadata, overview numbers, search."""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from app.ext import data
from app.security import current_user, view_required
from app.services import AREA_METRICS, parameters, read_runs

bp = Blueprint("meta", __name__)


def _method_config():
    for cid in data().city_ids_with_files():
        c = data().city(cid)
        if c and c.meta and "config" in c.meta:
            return c.meta["config"]
    return None


@bp.get("/health")
def health():
    return jsonify(ok=True, data_dir_found=current_app.config["DATA_DIR"].exists())


@bp.get("/meta")
def meta():
    c = current_app.config
    return jsonify(
        parameters=parameters(), area_metrics=AREA_METRICS,
        google_client_id=c["GOOGLE_CLIENT_ID"], require_login_to_view=c["REQUIRE_LOGIN_TO_VIEW"],
        public_wb_csv=c["PUBLIC_WB_CSV"], dev_login_enabled=c["ENABLE_DEV_LOGIN"],
        iit_domains=c["IIT_DOMAINS"], contact_email=c["SITE_CONTACT_EMAIL"],
        method_config=_method_config())


@bp.get("/overview")
def overview():
    cities = data().cities()
    states = {c["properties"].get("state") for c in cities.values() if c["properties"].get("state")}
    n_wb, inv_area, processed, periods = 0, 0.0, 0, []
    for cid in data().city_ids_with_files():
        c = data().city(cid)
        n_wb += len(c.wbs)
        inv_area += sum((w["properties"].get("area_ha") or 0) for w in c.wbs.values())
        if c.city_rows or len(c.wbs) == 0:   # an empty inventory is also a finished result
            processed += 1
        if c.city_rows:
            periods += [c.city_rows[0]["period"], c.city_rows[-1]["period"]]
    runs = [r for r in read_runs(20) if r.get("status") == "ok"][:5]
    return jsonify(n_cities=len(cities), n_states=len(states), n_cities_processed=processed,
                   n_water_bodies=n_wb, inventory_area_ha=inv_area if n_wb else None,
                   first_period=min(periods) if periods else None,
                   last_period=max(periods) if periods else None, recent_runs=runs)


@bp.get("/featured-cities")
def featured_cities():
    visible = current_user() is not None or not current_app.config["REQUIRE_LOGIN_TO_VIEW"]
    cities = data().cities()
    out = []
    for cid in data().city_ids_with_files():
        c = data().city(cid)
        ok = [r for r in c.city_rows if r["qc_flag"] == "ok"]
        if not ok:
            continue
        s = ok[-1]
        p = cities[cid]["properties"]
        out.append({"id": cid, "name": p.get("name"), "state": p.get("state"), "period": s["period"],
                    "n_wb_total": s["n_wb_total"], "n_wb_wet": s["n_wb_wet"] if visible else None,
                    "water_ha": s["water_ha"] if visible else None})
    out.sort(key=lambda x: x["n_wb_total"] or 0, reverse=True)
    return jsonify(items=out[: int(request.args.get("limit", 6))], values_visible=visible)


@bp.get("/search")
@view_required
def search():
    q = (request.args.get("q") or "").strip().lower()
    if len(q) < 2:
        return jsonify(cities=[], water_bodies=[])
    cities = data().cities()
    cres = [{"id": cid, "name": c["properties"].get("name"), "state": c["properties"].get("state")}
            for cid, c in cities.items()
            if q in " ".join(str(c["properties"].get(k) or "") for k in ("name", "state", "district")).lower()]
    wres = []
    for cid in data().city_ids_with_files():
        c = data().city(cid)
        for uid, w in c.wbs.items():
            p = w["properties"]
            if p.get("name_source") != "auto" and q in str(p.get("name") or "").lower():
                wres.append({"uid": uid, "name": p.get("name"), "city_id": cid,
                             "city_name": cities[cid]["properties"].get("name"), "area_ha": p.get("area_ha")})
    wres.sort(key=lambda x: x["area_ha"] or 0, reverse=True)
    return jsonify(cities=sorted(cres, key=lambda x: x["name"] or "")[:10], water_bodies=wres[:15])
