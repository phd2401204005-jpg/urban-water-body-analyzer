"""Read API: cities, water bodies, time series, rankings, raster layers (from files)."""
from __future__ import annotations

import json
import re
from urllib.parse import quote

from flask import Blueprint, abort, current_app, jsonify, request

from app.ext import data
from app.security import view_required
from app.services import AREA_METRICS, param_by_band, status_of, wq_bands

bp = Blueprint("data", __name__)
PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")
CLASS_COLORS = {"0": [0, 0, 0, 0], "1": [29, 78, 216, 255], "2": [20, 184, 166, 255],
                "3": [22, 163, 74, 255], "4": [212, 160, 84, 255]}
CHANGE_COLORS = {"0": [0, 0, 0, 0], "1": [29, 78, 216, 255], "2": [220, 38, 38, 255],
                 "3": [34, 197, 94, 255]}


def _period_arg(required: bool = False) -> str | None:
    p = request.args.get("period")
    if p is None:
        if required:
            abort(400, description="period=YYYY-MM is required")
        return None
    if not PERIOD_RE.match(p):
        abort(400, description="period must be YYYY-MM")
    return p


def _city_props(city_id: str) -> dict:
    c = data().cities().get(city_id)
    if c is None:
        abort(404, description="City not found")
    return c


# ---------------------------------------------------------------------------
@bp.get("/cities")
def cities():
    state = request.args.get("state")
    with_files = set(data().city_ids_with_files())
    items = []
    for cid, c in data().cities().items():
        p = c["properties"]
        if state and p.get("state") != state:
            continue
        cd = data().city(cid) if cid in with_files else None
        if cd and cd.has_data:
            status = "processed"
        elif cd and len(cd.wbs) == 0:
            status = "no_water_bodies"   # processed, but the inventory found nothing
        else:
            status = "pending"
        items.append({
            "id": cid, "name": p.get("name"), "state": p.get("state"), "district": p.get("district"),
            "area_km2": p.get("area_km2"), "centroid": [p.get("centroid_lon"), p.get("centroid_lat")],
            "n_water_bodies": len(cd.wbs) if cd else 0,
            "last_period": cd.periods[-1] if cd and cd.periods else None,
            "has_data": bool(cd and cd.has_data), "status": status})
    items.sort(key=lambda x: x["name"] or "")
    return jsonify(items=items)


@bp.get("/cities/boundaries.geojson")
def city_boundaries():
    feats = [{"type": "Feature", "geometry": c["simple"],
              "properties": {"id": cid, "name": c["properties"].get("name"), "state": c["properties"].get("state")}}
             for cid, c in data().cities().items() if c["simple"]]
    return jsonify(type="FeatureCollection", features=feats)


@bp.get("/states")
def states():
    counts: dict[str, int] = {}
    for c in data().cities().values():
        s = c["properties"].get("state")
        if s:
            counts[s] = counts.get(s, 0) + 1
    return jsonify(items=[{"state": s, "n_cities": n} for s, n in sorted(counts.items())])


@bp.get("/cities/<city_id>")
@view_required
def city_detail(city_id):
    c = _city_props(city_id)
    p = c["properties"]
    cd = data().city(city_id)
    periods, ok_periods = cd.periods, cd.ok_periods
    return jsonify(
        id=city_id, name=p.get("name"), state=p.get("state"), district=p.get("district"),
        admin_source=p.get("admin_source"), area_km2=p.get("area_km2"), utm_epsg=p.get("utm_epsg"),
        centroid=[p.get("centroid_lon"), p.get("centroid_lat")],
        n_water_bodies=len(cd.wbs),
        inventory_area_ha=sum((w["properties"].get("area_ha") or 0) for w in cd.wbs.values()) if cd.wbs else None,
        periods=periods, ok_periods=ok_periods,
        default_period=(ok_periods[-1] if ok_periods else (periods[-1] if periods else None)),
        boundary={"type": "Feature", "geometry": c["geometry"], "properties": {"id": city_id, "name": p.get("name")}})


@bp.get("/cities/<city_id>/timeseries")
@view_required
def city_timeseries(city_id):
    _city_props(city_id)
    return jsonify(city_id=city_id, rows=data().city(city_id).city_rows)


@bp.get("/cities/<city_id>/waterbodies")
@view_required
def city_waterbodies(city_id):
    """GeoJSON of all water bodies of a city, with that month's statistics flattened in."""
    _city_props(city_id)
    period = _period_arg()
    cd = data().city(city_id)
    month = cd.month(period)
    bands = wq_bands()
    feats = []
    for uid in cd.order:
        w = cd.wbs[uid]
        p = w["properties"]
        s = month.get(uid)
        props = {"wb_uid": uid, "wb_no": p.get("wb_no"), "name": p.get("name"),
                 "name_source": p.get("name_source"), "area_ha": p.get("area_ha"),
                 "manual": bool(p.get("manual")), "has_stats": s is not None}
        if s is not None:
            props.update({k: s.get(k) for k in ("qc_flag", "n_images", "observed_frac", "water_ha", "wet_frac",
                                                 "open_ha", "green_ha", "weed_ha", "dry_ha")})
            for b in bands:
                props[b] = (s["wq"].get(b) or {}).get("mean")
        feats.append({"type": "Feature", "geometry": w["geometry"], "properties": props})
    return jsonify(type="FeatureCollection", period=period, features=feats)


@bp.get("/cities/<city_id>/rasters")
@view_required
def city_rasters(city_id):
    _city_props(city_id)
    cfg = current_app.config
    base = cfg["TITILER_PUBLIC_URL"]
    out = []
    for e in data().city(city_id).rasters:
        url = quote(f"{cfg['TITILER_DATA_ROOT']}/{e['file']}", safe="")
        tiles = f"{base}/cog/tiles/WebMercatorQuad/{{z}}/{{x}}/{{y}}.png?url={url}"
        item = {"kind": e["kind"], "key": e["key"], "scale_m": e.get("scale_m"), "bands": e["bands"]}
        if e["kind"] in ("classes", "change"):
            cmap = CLASS_COLORS if e["kind"] == "classes" else CHANGE_COLORS
            item["tiles"] = tiles + "&bidx=1&colormap=" + quote(json.dumps(cmap), safe="")
        else:
            item["band_tiles"] = {}
            for i, b in enumerate(e["bands"], start=1):
                rng = (e.get("ranges") or {}).get(b)
                if not rng:
                    continue
                p = param_by_band(b)
                cmap_name = "rdylbu_r" if (p and p["high_bad"]) else "rdylbu"
                lo = rng["p2"]
                hi = rng["p98"] if rng["p98"] > rng["p2"] else rng["p2"] + 1e-6
                item["band_tiles"][b] = {
                    "tiles": f"{tiles}&bidx={i}&nodata={e.get('nodata', -9999)}&rescale={lo},{hi}&colormap_name={cmap_name}",
                    "min": lo, "max": hi, "colormap": cmap_name}
        out.append(item)
    return jsonify(city_id=city_id, layers=out)


# ---------------------------------------------------------------------------
@bp.get("/waterbodies/<uid>")
@view_required
def wb_detail(uid):
    cd, w = data().find_wb(uid)
    if w is None:
        abort(404, description="Water body not found")
    p = w["properties"]
    city = data().cities()[cd.city_id]["properties"]
    return jsonify(
        uid=uid, wb_no=p.get("wb_no"), name=p.get("name"), name_source=p.get("name_source"),
        city_id=cd.city_id, city_name=city.get("name"), state=city.get("state"),
        area_ha=p.get("area_ha"), perimeter_m=p.get("perimeter_m"), shape_index=p.get("shape_index"),
        mean_width_m=p.get("mean_width_m"), manual=bool(p.get("manual")),
        inventory_version=p.get("inventory_version"), centroid=[p.get("centroid_lon"), p.get("centroid_lat")],
        feature={"type": "Feature", "geometry": w["geometry"], "properties": {"wb_uid": uid, "name": p.get("name")}})


@bp.get("/waterbodies/<uid>/timeseries")
@view_required
def wb_timeseries(uid):
    cd, w = data().find_wb(uid)
    if w is None:
        abort(404, description="Water body not found")
    return jsonify(uid=uid, rows=cd.rows_for(uid))


# ---------------------------------------------------------------------------
@bp.get("/periods")
@view_required
def periods():
    city = request.args.get("city")
    ids = [city] if city else data().city_ids_with_files()
    out: set[str] = set()
    for cid in ids:
        cd = data().city(cid)
        if cd:
            out |= set(cd.periods)
    return jsonify(periods=sorted(out))


@bp.get("/rankings")
@view_required
def rankings():
    """Rank water bodies by a parameter for one month, worst first."""
    param = request.args.get("param", "chla")
    period = _period_arg(required=True)
    city = request.args.get("city")
    state = request.args.get("state")
    include_low = request.args.get("include_low_coverage") == "true"
    limit = max(1, min(int(request.args.get("limit", 50)), 1000))
    area_keys = {m["key"]: m for m in AREA_METRICS}
    p = param_by_band(param)
    if p is None and param not in area_keys:
        abort(400, description="Unknown parameter")
    high_bad = p["high_bad"] if p else area_keys[param]["high_bad"]
    flags = ("ok", "low_coverage") if include_low else ("ok",)

    cities = data().cities()
    rows = []
    for cid in ([city] if city else data().city_ids_with_files()):
        if cid not in cities:
            continue
        cp = cities[cid]["properties"]
        if state and cp.get("state") != state:
            continue
        cd = data().city(cid)
        for uid, s in cd.month(period).items():
            if s["qc_flag"] not in flags or uid not in cd.wbs:
                continue
            v = (s["wq"].get(param) or {}).get("mean") if p else s.get(param)
            if v is None:
                continue
            wp = cd.wbs[uid]["properties"]
            rows.append({"wb_uid": uid, "name": wp.get("name"), "area_ha": wp.get("area_ha"),
                         "city_id": cid, "city_name": cp.get("name"), "state": cp.get("state"),
                         "value": v, "qc_flag": s["qc_flag"]})
    rows.sort(key=lambda r: r["value"], reverse=high_bad)
    n = len(rows)
    items = []
    for i, r in enumerate(rows[:limit]):
        r["rank"] = i + 1
        r["worse_than_pct"] = round(100.0 * (n - 1 - i) / (n - 1), 1) if n > 1 else 100.0
        r["status"] = status_of(param, r["value"]) if p else None
        items.append(r)
    return jsonify(param=param, period=period, high_bad=high_bad, total=n, items=items)
