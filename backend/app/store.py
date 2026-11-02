"""File-based data store. No database.

Reads the pipeline output folder (DATA_DIR) directly:
  cities.geojson
  cities/<city_id>/water_bodies.geojson
  cities/<city_id>/wb_period_stats.parquet (or .csv)
  cities/<city_id>/city_period_stats.csv
  cities/<city_id>/rasters/index.json
  curation/manual_waterbodies.geojson   (written by this backend, read by the pipeline)
  curation/curated_names.csv            (written by this backend, read by the pipeline)

Files are loaded on first use and reloaded automatically when they change on disk.
"""
from __future__ import annotations

import csv
import json
import math
import threading
from pathlib import Path

import pandas as pd
from shapely.geometry import shape

WQ_STATS = ["mean", "median", "p10", "p90", "std", "count"]
AREA_COLS = ["n_images", "total_ha", "observed_ha", "valid_ha", "observed_frac", "gapfilled_frac",
             "open_ha", "green_ha", "weed_ha", "dry_ha", "water_ha", "wet_frac"]
CITY_COLS = ["n_images", "n_wb_total", "n_wb_observed", "n_wb_wet", "total_ha", "observed_ha",
             "observed_frac", "open_ha", "green_ha", "weed_ha", "dry_ha", "water_ha"]
INT_COLS = {"n_images", "n_wb_total", "n_wb_observed", "n_wb_wet", "year", "month", "wb_no"}


def num(v):
    """NaN / inf / '' -> None, numpy -> python."""
    if v is None:
        return None
    if hasattr(v, "item"):
        v = v.item()
    if isinstance(v, str):
        if v.strip() == "":
            return None
        try:
            v = float(v)
        except ValueError:
            return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def _read_geojson(p: Path) -> list[dict]:
    if not p.exists():
        return []
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh).get("features", [])


def spherical_area_ha(geom: dict) -> float:
    """Area of a GeoJSON Polygon/MultiPolygon in hectares (spherical Earth)."""
    R = 6378137.0

    def ring_area(coords):
        total = 0.0
        n = len(coords)
        for i in range(n - 1):
            lon1, lat1 = map(math.radians, coords[i][:2])
            lon2, lat2 = map(math.radians, coords[i + 1][:2])
            total += (lon2 - lon1) * (2 + math.sin(lat1) + math.sin(lat2))
        return abs(total * R * R / 2.0)

    def poly_area(rings):
        if not rings:
            return 0.0
        return max(0.0, ring_area(rings[0]) - sum(ring_area(r) for r in rings[1:]))

    if geom["type"] == "Polygon":
        a = poly_area(geom["coordinates"])
    elif geom["type"] == "MultiPolygon":
        a = sum(poly_area(p) for p in geom["coordinates"])
    else:
        a = 0.0
    return a / 1e4


class CityData:
    """Everything for one city, ready for the API."""

    def __init__(self, city_id: str, folder: Path, curation: "Curation"):
        self.city_id = city_id
        self.wbs: dict[str, dict] = {}            # uid -> {"properties", "geometry"}
        self.order: list[str] = []                # uids by wb_no
        self.city_rows: list[dict] = []
        self.rasters: list[dict] = []
        self.meta: dict | None = None

        for f in _read_geojson(folder / "water_bodies.geojson"):
            p = dict(f["properties"])
            for k in list(p):
                p[k] = num(p[k]) if k not in ("wb_uid", "city_id", "name", "name_source",
                                               "inventory_version", "manual") else p[k]
            p["manual"] = bool(p.get("manual"))
            if p.get("wb_no") is not None:
                p["wb_no"] = int(p["wb_no"])
            self.wbs[p["wb_uid"]] = {"properties": p, "geometry": f["geometry"]}
        # manual water bodies drawn in the web app and not yet in the pipeline inventory
        for f in curation.manual_for_city(city_id):
            uid = f["properties"]["wb_uid"]
            if uid not in self.wbs:
                self.wbs[uid] = {"properties": dict(f["properties"]), "geometry": f["geometry"]}
        for uid, name in curation.names.items():
            if uid in self.wbs:
                self.wbs[uid]["properties"]["name"] = name
                self.wbs[uid]["properties"]["name_source"] = "curated"
        self.order = sorted(self.wbs, key=lambda u: (self.wbs[u]["properties"].get("wb_no") or 10 ** 9, u))

        # Monthly statistics are kept as ONE compact DataFrame, loaded only when needed
        # (keeps memory low on small servers such as Render's free plan).
        self._stats_file = None
        if (folder / "wb_period_stats.parquet").exists():
            self._stats_file = folder / "wb_period_stats.parquet"
        elif (folder / "wb_period_stats.csv").exists():
            self._stats_file = folder / "wb_period_stats.csv"
        self._df = None
        self._pos: dict[str, object] = {}
        self._bands: list[str] = []

        cs = folder / "city_period_stats.csv"
        if cs.exists():
            cdf = pd.read_csv(cs).sort_values("period")
            bands = sorted({c.rsplit("_", 1)[0] for c in cdf.columns
                            if c.endswith("_count") and not c.startswith("n_")})
            for r in cdf.to_dict(orient="records"):
                row = {"period": r["period"], "year": int(r["year"]), "month": int(r["month"]),
                       "qc_flag": r["qc_flag"]}
                for c in CITY_COLS:
                    v = num(r.get(c))
                    row[c] = int(v) if (c in INT_COLS and v is not None) else v
                row["wq"] = {b: {"mean": num(r.get(f"{b}_mean")), "count": num(r.get(f"{b}_count"))}
                             for b in bands}
                self.city_rows.append(row)

        idx = folder / "rasters" / "index.json"
        if idx.exists():
            with open(idx, "r", encoding="utf-8") as fh:
                self.rasters = json.load(fh).get("layers", [])
        meta = folder / "inventory_meta.json"
        if meta.exists():
            with open(meta, "r", encoding="utf-8") as fh:
                self.meta = json.load(fh)

    @property
    def periods(self) -> list[str]:
        return [r["period"] for r in self.city_rows]

    @property
    def ok_periods(self) -> list[str]:
        return [r["period"] for r in self.city_rows if r["qc_flag"] == "ok"]

    @property
    def has_data(self) -> bool:
        return bool(self.city_rows) or self._stats_file is not None

    # ---------------- monthly statistics (lazy)
    def _frame(self):
        if self._df is None:
            if self._stats_file is None:
                self._df = pd.DataFrame()
                return self._df
            df = (pd.read_parquet(self._stats_file) if self._stats_file.suffix == ".parquet"
                  else pd.read_csv(self._stats_file))
            df = df.sort_values(["wb_uid", "period"]).reset_index(drop=True)
            # float32 halves the memory; values are satellite estimates, not exact
            for c in df.columns:
                if df[c].dtype == "float64":
                    df[c] = df[c].astype("float32")
            self._bands = sorted({c.rsplit("_", 1)[0] for c in df.columns if c.endswith("_count")})
            self._pos = df.groupby("wb_uid").indices
            self._df = df
        return self._df

    def _row(self, r: dict) -> dict:
        row = {"period": r["period"], "year": int(r["year"]), "month": int(r["month"]),
               "qc_flag": r["qc_flag"]}
        for c in AREA_COLS:
            v = num(r.get(c))
            if v is not None and c not in INT_COLS:
                v = round(float(v), 6)
            row[c] = int(v) if (c in INT_COLS and v is not None) else v
        row["wq"] = {b: {s: (None if num(r.get(f"{b}_{s}")) is None else round(float(r[f"{b}_{s}"]), 6))
                         for s in WQ_STATS} for b in self._bands}
        return row

    def rows_for(self, uid: str) -> list[dict]:
        """All months of one water body, oldest first."""
        df = self._frame()
        idx = self._pos.get(uid)
        if idx is None or not len(df):
            return []
        return [self._row(r) for r in df.iloc[idx].to_dict(orient="records")]

    def month(self, period: str | None) -> dict[str, dict]:
        """wb_uid -> row for one month."""
        df = self._frame()
        if not period or not len(df):
            return {}
        sub = df[df["period"] == period]
        return {r["wb_uid"]: self._row(r) for r in sub.to_dict(orient="records")}


class Curation:
    """Manual water bodies and curated names (editable from the web app)."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.manual: list[dict] = _read_geojson(folder / "manual_waterbodies.geojson")
        self.names: dict[str, str] = {}
        p = folder / "curated_names.csv"
        if p.exists():
            with open(p, "r", encoding="utf-8", newline="") as fh:
                for r in csv.DictReader(fh):
                    if r.get("wb_uid") and r.get("name"):
                        self.names[r["wb_uid"]] = r["name"]

    def manual_for_city(self, city_id: str) -> list[dict]:
        return [f for f in self.manual if f["properties"].get("city_id") == city_id]


class DataStore:
    def __init__(self, data_dir: Path):
        self.dir = data_dir
        self.cur_dir = data_dir / "curation"
        self._lock = threading.RLock()
        self._cities: dict[str, dict] | None = None
        self._cities_key = None
        self._city: dict[str, tuple] = {}     # city_id -> (key, CityData)
        self._cur: Curation | None = None
        self._cur_key = None

    # ---------------- curation
    def _cur_files(self):
        return (_mtime(self.cur_dir / "manual_waterbodies.geojson"), _mtime(self.cur_dir / "curated_names.csv"))

    def curation(self) -> Curation:
        with self._lock:
            key = self._cur_files()
            if self._cur is None or key != self._cur_key:
                self._cur = Curation(self.cur_dir)
                self._cur_key = key
            return self._cur

    # ---------------- cities
    def cities(self) -> dict[str, dict]:
        """city_id -> {"properties", "geometry", "shape_simple"}"""
        p = self.dir / "cities.geojson"
        with self._lock:
            key = _mtime(p)
            if self._cities is None or key != self._cities_key:
                out = {}
                for f in _read_geojson(p):
                    props = {k: (num(v) if k in ("area_km2", "centroid_lon", "centroid_lat", "utm_epsg", "n_parts") else v)
                             for k, v in f["properties"].items()}
                    for k in ("state", "district", "admin_source"):
                        if isinstance(props.get(k), float):  # NaN from pandas
                            props[k] = None
                    geom = f.get("geometry")
                    simple = None
                    if geom:
                        try:
                            simple = shape(geom).simplify(0.001, preserve_topology=True).__geo_interface__
                        except Exception:
                            simple = geom
                    out[props["city_id"]] = {"properties": props, "geometry": geom, "simple": simple}
                self._cities = out
                self._cities_key = key
            return self._cities

    def city_ids_with_files(self) -> list[str]:
        root = self.dir / "cities"
        if not root.exists():
            return []
        return sorted(d.name for d in root.iterdir() if d.is_dir() and (d / "water_bodies.geojson").exists())

    def city(self, city_id: str) -> CityData | None:
        folder = self.dir / "cities" / city_id
        if city_id not in self.cities():
            return None
        files = ["water_bodies.geojson", "wb_period_stats.parquet", "wb_period_stats.csv",
                 "city_period_stats.csv", "rasters/index.json", "inventory_meta.json"]
        key = tuple(_mtime(folder / f) for f in files) + self._cur_files()
        with self._lock:
            hit = self._city.get(city_id)
            if hit and hit[0] == key:
                return hit[1]
            data = CityData(city_id, folder, self.curation())
            self._city[city_id] = (key, data)
            return data

    def find_wb(self, uid: str) -> tuple[CityData, dict] | tuple[None, None]:
        candidates = set(self.city_ids_with_files())
        candidates |= {f["properties"].get("city_id") for f in self.curation().manual}
        for cid in sorted(c for c in candidates if c):
            c = self.city(cid)
            if c and uid in c.wbs:
                return c, c.wbs[uid]
        return None, None

    def invalidate(self) -> None:
        with self._lock:
            self._cities = None
            self._city.clear()
            self._cur = None
