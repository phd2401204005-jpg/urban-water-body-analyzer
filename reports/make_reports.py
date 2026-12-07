"""Build one Word report per water body of a city, in the format of the
reference report "Bilawali_Talab_Full_Report (1).docx".

    python reports/make_reports.py                      # Indore, all water bodies
    python reports/make_reports.py --city bhopal        # any city in data/processed/cities
    python reports/make_reports.py --only 1 5           # only WB-1 and WB-5
    python reports/make_reports.py --out D:/somewhere   # write to D:/somewhere/<City>/

Inputs (all read-only):
    data/processed/cities/<city>/water_bodies.geojson
    data/processed/cities/<city>/wb_period_stats.csv
    shared/parameters.json                        rating levels (same as the platform)
    reports/template/report_template.docx         Word template (styles, footers, page sections), a copy of the
                                                  reference report "Bilawali_Talab_Full_Report (1).docx"
    reports/cache/<city>/                         OSM names and Nominatim localities of that city
    reports/cache/tiles/                          Esri map tiles
Environment (optional, used by the web app): UWBA_DATA_DIR (data/processed), UWBA_REPORT_CACHE (reports/cache)
Output:
    reports/<City>/WB-xx_<Name>_Report.docx
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import math
import os
import re
import shutil
import tempfile
import time
import urllib.request
from xml.sax.saxutils import escape

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Polygon as MplPolygon, Patch  # noqa: E402
from PIL import Image  # noqa: E402
from shapely.geometry import shape, Point  # noqa: E402
from docx import Document  # noqa: E402
from docx.shared import Inches  # noqa: E402
from docx.oxml import parse_xml, OxmlElement  # noqa: E402
from docx.oxml.ns import qn, nsdecls  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("UWBA_DATA_DIR") or os.path.join(ROOT, "data", "processed")
TEMPLATE = os.path.join(ROOT, "reports", "template", "report_template.docx")
if not os.path.exists(TEMPLATE):
    TEMPLATE = os.path.join(ROOT, "Bilawali_Talab_Full_Report (1).docx")
CACHE = os.environ.get("UWBA_REPORT_CACHE") or os.path.join(ROOT, "reports", "cache")
CITY_CENTRE = (22.7187, 75.8553)  # Rajwada, the old centre of Indore (kept for old imports)
REPORT_MONTH = time.strftime("%B %Y")

MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONF = ["January", "February", "March", "April", "May", "June", "July", "August",
        "September", "October", "November", "December"]

# Water body names, in this order: a name curated in the web app, the overrides below, a name
# given by the platform, an OpenStreetMap water feature inside the outline (see osm_names()), and
# last "Water Body near <locality> (WB-n)". WB-1 of Indore keeps the name of the reference report.
NAME_OVERRIDES = {1: "Bilawali Talab"}
# Locality used for water bodies with no name in OSM, where Nominatim gives only "Indore City"
# (WB-18: named places around it in OSM are in Kabitkhedi).
LOCALITY_OVERRIDES = {18: "Kabitkhedi"}
LOCATION_OVERRIDES = {
    1: ("Bilawali Talab is a shallow lake on the south-western side of Indore, close to the villages "
        "of Limbodi and Kalod Kartal. It is a rain-fed water body, so the amount of water in it depends "
        "a great deal on the monsoon and on how fast the water is lost afterwards through evaporation, "
        "seepage and use. The satellite record is a useful way of seeing this, because it shows every "
        "month, including the months in which nobody visits the lake."),
}
# Settings that only apply to one city. Other cities use the centre of their boundary.
CITY_SETTINGS = {
    "indore": {"centre": (22.7187, 75.8553, "Rajwada"), "region": "the Malwa plateau",
               "names": NAME_OVERRIDES, "localities": LOCALITY_OVERRIDES, "locations": LOCATION_OVERRIDES},
}

# ---------------------------------------------------------------- parameters
BANDS = ["chla", "turbidity", "tsm", "cdom", "cyano", "secchi", "tsi", "wtemp"]
LABEL = {"chla": "Chlorophyll-a", "turbidity": "Turbidity", "tsm": "Total suspended matter",
         "cdom": "CDOM", "cyano": "Cyanobacteria", "secchi": "Secchi depth",
         "tsi": "Trophic State Index", "wtemp": "Water temperature"}
LOWER = {"chla": "chlorophyll-a", "turbidity": "turbidity", "tsm": "total suspended matter",
         "cdom": "CDOM", "cyano": "cyanobacteria", "secchi": "Secchi depth",
         "tsi": "the Trophic State Index", "wtemp": "temperature"}
LONG = {"chla": "Chlorophyll-a", "turbidity": "Turbidity", "tsm": "Total suspended matter",
        "cdom": "Coloured dissolved organic matter (CDOM)", "cyano": "Cyanobacteria",
        "secchi": "Secchi depth", "tsi": "Trophic State Index (TSI)", "wtemp": "Water temperature"}
LONGLOW = {"chla": "chlorophyll-a", "turbidity": "turbidity", "tsm": "total suspended matter",
           "cdom": "coloured dissolved organic matter", "cyano": "cyanobacteria",
           "secchi": "secchi depth", "tsi": "trophic state index", "wtemp": "water temperature"}
SHORT = {"chla": "Chl-a", "turbidity": "Turb.", "tsm": "TSM", "cdom": "CDOM", "cyano": "Cyano",
         "secchi": "Secchi", "tsi": "TSI", "wtemp": "Temp."}
UNIT = {"chla": "mg/m³", "turbidity": "NTU", "tsm": "g/m³", "cdom": "mg/L", "cyano": "10³ cells/mL",
        "secchi": "m", "tsi": "index", "wtemp": "°C"}
UNIT_TEXT = {"chla": "mg/m³", "turbidity": "NTU", "tsm": "g/m³", "cdom": "mg/L",
             "cyano": "thousand cells/mL", "secchi": "m", "tsi": "", "wtemp": "°C"}


def spearman(a, b):
    """Spearman rank correlation without scipy (pandas' method="spearman" imports scipy)."""
    d = pd.concat([pd.Series(a), pd.Series(b)], axis=1).dropna()
    if len(d) < 2:
        return np.nan
    return d.iloc[:, 0].rank().corr(d.iloc[:, 1].rank())


def SU(b, flat=False, name=None, unit=None):
    """Short indicator name with its unit, for table headers: the unit goes on a second line."""
    name = name or SHORT[b]
    if b == "tsi":
        return name
    if unit is None:
        unit = UNIT[b] if flat else UNIT[b].replace(" ", "\n")  # 10³ / cells/mL on two lines
    if flat:
        return f"{name} ({unit})"
    return f"{name}\n({unit})"


def HU(name, unit="ha"):
    """Table header with the unit on a second line, e.g. Open / (ha)."""
    return f"{name}\n({unit})"


def LU(b, sep=" "):
    """Full indicator name with its unit, for chart titles."""
    return LABEL[b] if b == "tsi" else f"{LABEL[b]}{sep}({UNIT[b]})"


PLURAL = {"cyano"}  # "cyanobacteria were"
DEFN = {
    "chla": "Chlorophyll-a is the green pigment of algae, and is the most direct measure of how much algae "
            "there is in the water. The unit used here is mg/m³.",
    "turbidity": "Turbidity measures how cloudy the water is because of suspended particles such as silt, "
                 "clay and algae. The unit used here is NTU.",
    "tsm": "Total suspended matter is the weight of solid material floating in a cubic metre of water, and "
           "is closely linked to turbidity. The unit used here is g/m³.",
    "cdom": "CDOM is the dissolved organic matter that gives water a yellow-brown colour. It comes from "
            "decaying plants and from the soil of the catchment. The unit used here is mg/L.",
    "cyano": "Cyanobacteria are blue-green algae. Some of them produce toxins, so the platform uses the "
             "cyanobacteria count as a warning indicator. The unit used here is thousand cells/mL.",
    "secchi": "Secchi depth is the depth to which a white disc can be seen in the water, so it is a direct "
              "measure of how clear the water is. A higher value is better. The unit used here is m.",
    "tsi": "The Trophic State Index is a single number that describes how nutrient-rich a lake is. Values "
           "above 50 are generally taken to indicate a eutrophic, nutrient-rich lake. The unit used here "
           "is index.",
    "wtemp": "Water temperature is the surface temperature of the water as measured by the MODIS satellite "
             "sensor. The unit used here is °C.",
}

with open(os.path.join(ROOT, "shared", "parameters.json"), encoding="utf-8") as fh:
    PARAMS = {p["band"]: p for p in json.load(fh)["parameters"]}


def rating(band, v):
    """Same rule as backend/app/services.py status_of()."""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    p = PARAMS[band]
    if p["high_bad"]:
        return "Good" if v <= p["good"] else ("Moderate" if v <= p["warn"] else "Poor")
    return "Good" if v >= p["good"] else ("Moderate" if v >= p["warn"] else "Poor")


def high_bad(band):
    return PARAMS[band]["high_bad"]


# ---------------------------------------------------------------- formatting
def isnum(v):
    return v is not None and not (isinstance(v, float) and math.isnan(v))


def trim(s):
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def lst(items):
    items = [str(i) for i in items]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def plural(n, word, pl=None):
    return f"{n} {word if n == 1 else (pl or word + 's')}"


def cap(s):
    return s[:1].upper() + s[1:]


class Fmt:
    """Number formats that adapt to the size of the water body."""

    def __init__(self, ext):
        self.ext = ext
        self.dp = 0 if ext >= 100 else (1 if ext >= 10 else 2)

    def ha(self, v):  # area in text and in summary tables
        if not isnum(v):
            return "–"
        s = f"{v:.{self.dp}f}"
        return "0" if float(s) == 0 else s

    def ha_small(self, v):  # green / weed
        if not isnum(v):
            return "–"
        return f"{v:.{max(1, self.dp)}f}"

    def ha_signed(self, v):
        s = self.ha(abs(v))
        if s == "0":
            return "0"
        return ("+" if v >= 0 else "-") + s


def fq(band, v):
    """Indicator values in the month-wise and month-by-year tables."""
    if not isnum(v):
        return "–"
    d = {"chla": 1, "turbidity": 0, "tsm": 0, "cdom": 1, "cyano": 0, "secchi": 2, "tsi": 1, "wtemp": 1}[band]
    if band in ("turbidity", "tsm") and v < 10:
        d = 1
    return f"{v:.{d}f}"


def ft(band, v):
    """Indicator values in the text."""
    if not isnum(v):
        return "–"
    if band == "cyano":
        return f"{v:,.0f}"
    if band == "secchi":
        return f"{v:.2f}"
    return f"{v:.1f}"


def ftu(band, v):
    """Indicator value in the text, with its unit."""
    t = ft(band, v)
    return t + (" " + UNIT_TEXT[band] if UNIT_TEXT[band] and t != "–" else "")


def fA(band, v):
    """Indicator values in Annexure A (about four significant figures, as in the reference)."""
    if not isnum(v):
        return "–"
    if band == "secchi":
        return f"{v:.2f}"
    if band == "cyano" and v >= 1000:
        return f"{v:.0f}"
    return f"{v:.1f}" if v >= 100 else f"{v:.2f}"


def fAarea(v):
    if not isnum(v):
        return "–"
    return trim(f"{v:.1f}") if v >= 100 else trim(f"{v:.2f}")


# ---------------------------------------------------------------- data
def load_city(city):
    base = os.path.join(DATA_DIR, "cities", city)
    with open(os.path.join(base, "water_bodies.geojson"), encoding="utf-8") as fh:
        gj = json.load(fh)
    if os.path.exists(os.path.join(base, "wb_period_stats.csv")):
        stats = pd.read_csv(os.path.join(base, "wb_period_stats.csv"))
    else:
        stats = pd.read_parquet(os.path.join(base, "wb_period_stats.parquet"))
    with open(os.path.join(DATA_DIR, "cities.geojson"), encoding="utf-8") as fh:
        cities = json.load(fh)
    cprops = next(f["properties"] for f in cities["features"] if f["properties"]["city_id"] == city)
    return gj["features"], stats, cprops


def city_cache(city):
    d = os.path.join(CACHE, city)
    os.makedirs(d, exist_ok=True)
    return d


def curated_names():
    """Names typed in the web app (Admin > rename), by wb_uid."""
    import csv
    p = os.path.join(DATA_DIR, "curation", "curated_names.csv")
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8", newline="") as fh:
        return {r["wb_uid"]: r["name"] for r in csv.DictReader(fh) if r.get("wb_uid") and r.get("name")}


def osm_names(features, city="indore"):
    """Name each water body after a named OSM water feature whose centre lies inside it."""
    if not features:
        return {}
    path = os.path.join(city_cache(city), "osm_water.json")
    if not os.path.exists(path):
        geoms = [shape(f["geometry"]) for f in features]
        w = min(g.bounds[0] for g in geoms) - 0.01
        s = min(g.bounds[1] for g in geoms) - 0.01
        e = max(g.bounds[2] for g in geoms) + 0.01
        n = max(g.bounds[3] for g in geoms) + 0.01
        q = (f'[out:json][timeout:60];(way["natural"="water"]({s},{w},{n},{e});'
             f'relation["natural"="water"]({s},{w},{n},{e});way["landuse"="reservoir"]({s},{w},{n},{e});'
             f'relation["landuse"="reservoir"]({s},{w},{n},{e});way["water"]({s},{w},{n},{e});'
             f'relation["water"]({s},{w},{n},{e}););out center tags;')
        import urllib.parse
        req = urllib.request.Request("https://overpass-api.de/api/interpreter",
                                     data=urllib.parse.urlencode({"data": q}).encode(),
                                     headers={"User-Agent": "uwba-report-builder"})
        try:
            raw = urllib.request.urlopen(req, timeout=75).read()
            json.loads(raw)["elements"]
        except Exception as e:  # no names from OSM this time; the next run tries again
            print(f"OpenStreetMap names not available ({e}); using localities only", flush=True)
            return {}
        with open(path, "wb") as fh:
            fh.write(raw)
    with open(path, encoding="utf-8") as fh:
        els = json.load(fh)["elements"]
    named = []
    for el in els:
        t = el.get("tags", {})
        nm = t.get("name:en") or t.get("name")
        if not nm or "center" not in el or nm.lower().startswith("local water"):
            continue
        named.append((nm, Point(el["center"]["lon"], el["center"]["lat"])))
    out = {}
    for f in features:
        g = shape(f["geometry"]).buffer(0.0003)  # about 30 m, as in pipeline/wbpipe/names.py
        hits = [nm for nm, pt in named if g.contains(pt)]
        if hits:
            out[f["properties"]["wb_no"]] = hits[0]
    return out


def split_same_names(out, features):
    """The same name on two or more water bodies: tell them apart by position."""
    by_name = {}
    for no, nm in out.items():
        by_name.setdefault(nm, []).append(no)
    lon = {f["properties"]["wb_no"]: f["properties"]["centroid_lon"] for f in features}
    for nm, nos in by_name.items():
        if len(nos) == 2:
            west, east = sorted(nos, key=lambda k: lon[k])
            out[west] = f"{nm} (western part)"
            out[east] = f"{nm} (eastern part)"
        elif len(nos) > 2:
            for k, no in enumerate(sorted(nos), 1):
                out[no] = f"{nm} (part {k})"
    return out


def localities(features, city="indore", city_name="Indore"):
    path = os.path.join(city_cache(city), "nominatim.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    else:
        data = {}
    changed = False
    fails = 0
    for f in features:
        p = f["properties"]
        if p["wb_uid"] in data:
            continue
        if fails >= 3:  # the service is not answering: build without these names rather than wait
            break
        url = (f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat={p['centroid_lat']}"
               f"&lon={p['centroid_lon']}&zoom=16&addressdetails=1&accept-language=en")
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(
                url, headers={"User-Agent": "uwba-report-builder/1.0"}), timeout=20).read())
            data[p["wb_uid"]] = r.get("address", {})
            changed = True
            fails = 0
            time.sleep(1.2)
        except Exception:  # not cached, so the next run asks again
            fails += 1
    if changed:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    out = {}
    for uid, a in data.items():
        if not a:
            continue
        loc = (a.get("suburb") or a.get("village") or a.get("city_district") or a.get("neighbourhood")
               or a.get("quarter") or a.get("hamlet") or a.get("town"))
        if loc and loc.lower() not in (city_name.lower(), f"{city_name.lower()} city"):
            out[uid] = loc
    return out


class WB:
    """All the numbers for one water body."""

    def __init__(self, feat, stats, name, locality, n_total, city_name):
        p = feat["properties"]
        self.p = p
        self.no = p["wb_no"]
        self.uid = p["wb_uid"]
        self.geom = shape(feat["geometry"])
        self.ext = float(p["area_ha"])
        self.named = name is not None
        self.name = name or f"Water Body {self.no}"
        self.title_name = (name.upper() if name else f"WATER BODY {self.no} (WB-{self.no})")
        self.locality = locality
        self.n_total = n_total
        self.city = city_name
        self.L = "lake" if self.ext >= 10 else "pond"
        self.f = Fmt(self.ext)

        d = stats[stats.wb_uid == self.uid].sort_values("period").reset_index(drop=True)
        d = d.rename(columns={f"{b}_mean": b for b in BANDS})
        d["usable"] = d.qc_flag.isin(["ok", "low_coverage"])
        d["wq"] = d.usable & d.chla.notna()
        d["water_pct"] = d.wet_frac * 100
        d["cls_sum"] = d[["open_ha", "green_ha", "weed_ha", "dry_ha"]].sum(axis=1, min_count=1)
        for b in BANDS:
            d[b + "_r"] = [rating(b, v) if w else None for v, w in zip(d[b], d.wq)]
        self.d = d
        self.years = sorted(d.year.unique())
        self.u = d[d.usable]
        self.q = d[d.wq]
        self.n = len(d)
        self.n_use = len(self.u)
        self.n_ok = int((d.qc_flag == "ok").sum())
        self.n_low = int((d.qc_flag == "low_coverage").sum())
        self.n_none = int((d.qc_flag == "no_images").sum())
        self.n_wq = len(self.q)
        first, last = d.iloc[0], d.iloc[-1]
        self.start = f"{MONF[first.month - 1]} {first.year}"
        self.end = f"{MONF[last.month - 1]} {last.year}"
        self.span = f"{self.start} to {self.end}"
        self.last_year = int(last.year)
        self.last_month = int(last.month)

    def row(self, y, m):
        r = self.d[(self.d.year == y) & (self.d.month == m)]
        return None if r.empty else r.iloc[0]

    def mlabel(self, r):
        return f"{MONF[int(r.month) - 1]} {int(r.year)}"

    def year_rows(self, y):
        return self.d[self.d.year == y]

    def yearly(self):
        rows = []
        for y in self.years:
            u = self.u[self.u.year == y]
            q = self.q[self.q.year == y]
            r = {"year": y, "months": len(self.year_rows(y)), "n": len(u), "nq": len(q)}
            if len(u):
                r.update(open_mean=u.open_ha.mean(), dry_mean=u.dry_ha.mean(),
                         open_max=u.open_ha.max(), open_min=u.open_ha.min(),
                         open_max_m=int(u.loc[u.open_ha.idxmax()].month),
                         open_min_m=int(u.loc[u.open_ha.idxmin()].month),
                         dry_max=u.dry_ha.max(), dry_max_m=int(u.loc[u.dry_ha.idxmax()].month),
                         green_max=u.green_ha.max(), green_max_m=int(u.loc[u.green_ha.idxmax()].month),
                         weed_max=u.weed_ha.max(), weed_max_m=int(u.loc[u.weed_ha.idxmax()].month))
            for b in BANDS:
                r[b] = q[b].mean() if len(q) else np.nan
                r[b + "_poor"] = int((q[b + "_r"] == "Poor").sum())
            rows.append(r)
        return pd.DataFrame(rows).set_index("year")


# ---------------------------------------------------------------- charts
def _finite_limits(orig):
    """Axis limits computed from an indicator with no values come out as NaN; keep the automatic
    limits then instead of failing the whole report (matters for small or odd water bodies)."""
    def wrapper(self, *args, **kw):
        vals = list(args[0]) if len(args) == 1 and isinstance(args[0], (tuple, list)) else list(args)
        vals += [kw[k] for k in ("bottom", "top", "left", "right") if kw.get(k) is not None]
        try:
            if any(v is not None and not math.isfinite(float(v)) for v in vals):
                return None
        except (TypeError, ValueError):
            pass
        return orig(self, *args, **kw)
    return wrapper


from matplotlib.axes import Axes  # noqa: E402
Axes.set_xlim = _finite_limits(Axes.set_xlim)
Axes.set_ylim = _finite_limits(Axes.set_ylim)

C_OPEN, C_GREEN, C_WEED, C_DRY = "#1d4ed8", "#14b8a6", "#16a34a", "#d4a050"
C_GOOD, C_MOD, C_POOR = "#2e7d32", "#e0a526", "#b3261e"
YEAR_COLORS = ["#1d4ed8", "#d97706", "#16a34a", "#b91c1c", "#7c3aed", "#0891b2", "#be185d", "#475569",
               "#65a30d", "#c2410c"]

plt.rcParams.update({
    "font.family": "serif", "font.serif": ["DejaVu Serif"], "font.size": 9,
    "axes.spines.top": False, "axes.spines.right": False, "axes.titlesize": 10,
    "axes.titlelocation": "left", "legend.frameon": False, "savefig.dpi": int(os.environ.get("REPORT_DPI", "200")),
    "axes.unicode_minus": False,
})


def save(fig, path):
    fig.savefig(path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


def stack(ax, x, o, g, w, dr, width=0.7):
    o, g, w, dr = (np.nan_to_num(np.asarray(a, float)) for a in (o, g, w, dr))
    ax.bar(x, o, width, color=C_OPEN)
    ax.bar(x, g, width, bottom=o, color=C_GREEN)
    ax.bar(x, w, width, bottom=o + g, color=C_WEED)
    ax.bar(x, dr, width, bottom=o + g + w, color=C_DRY)


def thresholds(ax, band):
    p = PARAMS[band]
    ax.axhline(p["warn"], color=C_POOR, ls="--", lw=0.8)
    ax.axhline(p["good"], color=C_GOOD, ls="--", lw=0.8)


def area_legend(fig, y=0.0, long=False):
    h = [Patch(color=C_OPEN, label="Open water"), Patch(color=C_GREEN, label="Green / algae"),
         Patch(color=C_WEED, label="Weed-covered" if long else "Weed"), Patch(color=C_DRY, label="Dry bed")]
    fig.legend(handles=h, loc="lower center", ncol=4, fontsize=8, bbox_to_anchor=(0.5, y))


def nice_ylim(ax, vals, band=None, include=()):
    vals = [v for v in vals if isnum(v)] + list(include)
    if not vals:
        return
    lo, hi = min(vals), max(vals)
    if band in ("tsi", "wtemp"):
        pad = max((hi - lo) * 0.08, 0.5)
        ax.set_ylim(lo - pad, hi + pad)


class Charts:
    def __init__(self, wb: WB, out):
        self.wb, self.out = wb, out

    def p(self, name):
        return os.path.join(self.out, name + ".png")

    # Figure 2
    def january(self, cm, years):
        wb = self.wb
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(7.2, 3.0), gridspec_kw={"width_ratios": [1.25, 1]})
        rows = [wb.row(y, cm) for y in years]
        x = np.arange(len(years))
        stack(a1, x, [r.open_ha for r in rows], [r.green_ha for r in rows], [r.weed_ha for r in rows],
              [r.dry_ha for r in rows])
        a1.axhline(wb.ext, color="#333", ls="--", lw=0.8)
        for i, r in enumerate(rows):
            if r.open_ha > wb.ext * 0.12:
                a1.text(i, r.open_ha / 2, wb.f.ha(r.open_ha), ha="center", va="center", color="white", fontsize=8)
        a1.set_xticks(x, [str(y) for y in years], fontsize=8)
        a1.set_ylim(0, wb.ext * 1.16)
        a1.set_ylabel("Area (ha)")
        a1.set_title(f"{MONF[cm - 1]} water area", loc="center")
        dlt = [rows[i].open_ha - rows[i - 1].open_ha for i in range(1, len(rows))]
        xx = np.arange(len(dlt))
        a2.bar(xx, dlt, 0.6, color=[C_GOOD if v >= 0 else C_POOR for v in dlt])
        a2.axhline(0, color="black", lw=0.8)
        span = max([abs(v) for v in dlt] + [wb.ext * 0.02])
        for i, v in enumerate(dlt):
            a2.text(i, v + (span * 0.04 if v >= 0 else -span * 0.04), wb.f.ha_signed(v),
                    ha="center", va="bottom" if v >= 0 else "top", fontsize=8)
        a2.set_ylim(min(min(dlt), 0) - span * 0.25, max(max(dlt), 0) + span * 0.25)
        a2.set_xticks(xx, [str(y)[2:] for y in years[1:]])
        a2.set_xlabel("Year (20xx)", fontsize=8)
        a2.set_title(f"Change from previous {MONF[cm - 1]} (ha)", loc="center")
        area_legend(fig, -0.02)
        fig.tight_layout(rect=(0, 0.06, 1, 1))
        return save(fig, self.p("fig02_january"))

    # Figure 3
    def all_months(self):
        wb = self.wb
        d = wb.d
        fig, ax = plt.subplots(figsize=(7.2, 3.0))
        x = np.arange(len(d))
        u = d.usable.values
        stack(ax, x[u], d.open_ha[u], d.green_ha[u], d.weed_ha[u], d.dry_ha[u], width=0.8)
        ticks = [i for i, r in enumerate(d.itertuples()) if r.month in (1, 7)]
        ax.set_xticks(ticks, [f"{MON[d.month[i] - 1]}\n{d.year[i]}" for i in ticks], fontsize=7)
        ax.set_xlim(-1, len(d))
        ax.set_ylabel("Area (ha)")
        area_legend(fig, -0.03, long=True)
        fig.tight_layout(rect=(0, 0.07, 1, 1))
        return save(fig, self.p("fig03_all_months"))

    # Figure 4
    def yearly_area(self, Y):
        wb = self.wb
        Y = Y[Y.n > 0]
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(6.6, 2.75))
        x = np.arange(len(Y))
        a1.bar(x, Y.open_mean, 0.65, color=C_OPEN)
        a1.bar(x, Y.dry_mean, 0.65, bottom=Y.open_mean, color=C_DRY)
        a1.axhline(wb.ext, color="#333", ls="--", lw=0.8)
        for i, v in enumerate(Y.open_mean):
            if v > wb.ext * 0.12:
                a1.text(i, v / 2, wb.f.ha(v), ha="center", va="center", color="white", fontsize=8)
        a1.set_xticks(x, [str(y) for y in Y.index], fontsize=7)
        a1.set_ylim(0, wb.ext * 1.12)
        a1.set_title("Mean monthly open water and dry bed (ha)", fontsize=9)
        a2.bar(x, Y.open_max - Y.open_min, 0.35, bottom=Y.open_min, color="#879ff0")
        a2.scatter(x, Y.open_mean, marker="_", s=300, color="black", linewidths=1.2, zorder=3)
        a2.set_xticks(x, [str(y) for y in Y.index], fontsize=7)
        a2.set_ylim(0, wb.ext * 1.05)
        a2.set_title("Lowest, mean and highest month (ha)", fontsize=9)
        fig.tight_layout()
        return save(fig, self.p("fig04_yearly_area"))

    # Figures 5..: one per year
    def year(self, y, idx):
        wb = self.wb
        d = wb.year_rows(y)
        fig, axs = plt.subplots(2, 2, figsize=(6.4, 4.6))
        ax = axs[0, 0]
        x = np.arange(1, 13)
        vals = {m: wb.row(y, m) for m in x}
        o, g, w, dr = [], [], [], []
        for m in x:
            r = vals[m]
            ok = r is not None and r.usable
            o.append(r.open_ha if ok else 0)
            g.append(r.green_ha if ok else 0)
            w.append(r.weed_ha if ok else 0)
            dr.append(r.dry_ha if ok else 0)
        stack(ax, x, o, g, w, dr, width=0.75)
        top = max([a + b + c + e for a, b, c, e in zip(o, g, w, dr)] + [wb.ext * 0.3])
        for m in x:
            r = vals[m]
            if r is not None and not r.usable:
                ax.text(m, top * 0.03, "–", ha="center", va="bottom", color="#777", fontsize=8)
        ax.set_ylim(0, top * 1.06)
        ax.set_xticks(x, [s[0] for s in MON], fontsize=8)
        ax.set_xlim(0.4, 12.6)
        ax.set_title(f"Water area, {y} (ha)")
        for ax, b in zip([axs[0, 1], axs[1, 0], axs[1, 1]], ["chla", "turbidity", "cyano"]):
            q = d[d.wq]
            if len(q):
                ax.plot(q.month, q[b], "-o", color=C_OPEN, ms=3.5, lw=1.2)
                thresholds(ax, b)
            else:
                ax.text(6.5, 0.5, "no water quality values in this year", ha="center", va="center",
                        fontsize=8, color="#777", transform=ax.transData)
                ax.set_ylim(0, 1)
                ax.set_yticks([])
            ax.set_xticks(x, [s[0] for s in MON], fontsize=8)
            ax.set_xlim(0.4, 12.6)
            ax.set_title(f"{LABEL[b]} ({UNIT[b]}), {y}")
        fig.text(0.5, -0.01, "Dashed lines: red = warning level, green = good level. A dash in the area panel "
                             "means no usable image in that month.", ha="center", fontsize=7)
        fig.tight_layout()
        return save(fig, self.p(f"fig{idx:02d}_year_{y}"))

    # Figures 13..20
    def indicator(self, b, idx):
        wb = self.wb
        fig, ax = plt.subplots(figsize=(6.6, 2.85))
        allv = []
        for k, y in enumerate(wb.years):
            q = wb.q[wb.q.year == y]
            if len(q):
                ax.plot(q.month, q[b], "-o", ms=3, lw=1.2, color=YEAR_COLORS[k % len(YEAR_COLORS)], label=str(y))
                allv += list(q[b])
        thresholds(ax, b)
        nice_ylim(ax, allv, b, include=[PARAMS[b]["good"], PARAMS[b]["warn"]] if b != "wtemp" else [])
        ax.set_xticks(range(1, 13), MON, fontsize=8)
        ax.set_ylabel(f"{LABEL[b]} ({UNIT[b]})" if b != "tsi" else LABEL[b], fontsize=8)
        h, lab = ax.get_legend_handles_labels()
        if h:
            fig.legend(h, lab, loc="lower center", ncol=min(len(h), 8), fontsize=8, bbox_to_anchor=(0.5, -0.02))
        fig.tight_layout(rect=(0, 0.08, 1, 1))
        return save(fig, self.p(f"fig{idx:02d}_{b}"))

    # Figure 21
    def yearly_means(self, Y, idx):
        fig, axs = plt.subplots(2, 4, figsize=(6.6, 3.7))
        for ax, b in zip(axs.flat, BANDS):
            yy = Y[Y[b].notna()]
            ax.bar(np.arange(len(yy)), yy[b], 0.68, color=C_OPEN)
            ax.set_xticks(np.arange(len(yy)), [str(y)[2:] for y in yy.index], fontsize=7)
            ax.tick_params(axis="y", labelsize=7)
            if b in ("tsi", "wtemp") and len(yy):
                lo, hi = yy[b].min(), yy[b].max()
                pad = max((hi - lo) * 0.25, 0.5)
                ax.set_ylim(lo - pad, hi + pad)
            ax.set_title(LU(b, "\n"), fontsize=8.5)
        fig.text(0.5, -0.01, "Yearly mean of the monthly values (x-axis: year, 20xx).", ha="center", fontsize=7.5)
        fig.tight_layout()
        return save(fig, self.p(f"fig{idx:02d}_yearly_means"))

    # Figure 22
    def ratings(self, counts, n, idx):
        fig, ax = plt.subplots(figsize=(6.6, 2.6))
        yl = [LABEL[b] for b in BANDS][::-1]
        left = np.zeros(len(BANDS))
        for cls, col in [("Good", C_GOOD), ("Moderate", C_MOD), ("Poor", C_POOR)]:
            v = np.array([counts[b][cls] for b in BANDS][::-1], float)
            ax.barh(yl, v, left=left, color=col, height=0.65, label=cls)
            for i, (l, w) in enumerate(zip(left, v)):
                if w >= max(2, n * 0.04):
                    ax.text(l + w / 2, i, str(int(w)), ha="center", va="center", color="white", fontsize=8)
            left += v
        ax.set_xlim(0, max(n, 1))
        ax.tick_params(axis="y", labelsize=8)
        ax.set_xlabel(f"Number of months (of {n})", fontsize=8)
        fig.legend(loc="lower center", ncol=3, fontsize=8, bbox_to_anchor=(0.55, -0.04))
        fig.tight_layout(rect=(0, 0.08, 1, 1))
        return save(fig, self.p(f"fig{idx:02d}_ratings"))

    # Figure 23
    def scatter(self, rho, idx):
        wb = self.wb
        fig, axs = plt.subplots(2, 4, figsize=(6.6, 3.7))
        for ax, b in zip(axs.flat, BANDS):
            ax.scatter(wb.q.open_ha, wb.q[b], s=9, color=C_OPEN, alpha=0.75)
            r = rho.get(b)
            if isnum(r):
                ax.text(0.97, 0.9, f"ρ={r:.2f}", transform=ax.transAxes, ha="right", fontsize=8)
            ax.tick_params(labelsize=7)
            ax.set_title(LU(b, "\n"), fontsize=8.5)
        fig.text(0.5, -0.01, f"x-axis: open water area (ha); ρ = Spearman rank correlation, {wb.n_wq} months.",
                 ha="center", fontsize=7.5)
        fig.tight_layout()
        return save(fig, self.p(f"fig{idx:02d}_scatter"))

    # Figure A1
    def calendar_area(self):
        wb = self.wb
        fig, axs = plt.subplots(4, 3, figsize=(7.0, 7.6))
        top = max(wb.u.cls_sum.max(), wb.ext * 0.3) * 1.06
        for m, ax in zip(range(1, 13), axs.flat):
            x = np.arange(len(wb.years))
            rows = [wb.row(y, m) for y in wb.years]
            ok = [r is not None and r.usable for r in rows]
            stack(ax, x, [r.open_ha if k else 0 for r, k in zip(rows, ok)],
                  [r.green_ha if k else 0 for r, k in zip(rows, ok)],
                  [r.weed_ha if k else 0 for r, k in zip(rows, ok)],
                  [r.dry_ha if k else 0 for r, k in zip(rows, ok)])
            for i, k in enumerate(ok):
                if not k:
                    ax.text(i, top * 0.03, "–", ha="center", va="bottom", color="#777", fontsize=8)
            ax.set_ylim(0, top)
            ax.set_xticks(x, [str(y)[2:] for y in wb.years], fontsize=8)
            ax.tick_params(axis="y", labelsize=8)
            ax.set_title(MON[m - 1], fontsize=10)
        fig.text(0.5, -0.005, "Water area in ha for each calendar month (x-axis: year, 20xx). A dash means no usable "
                              "observation. Blue = open water, tan = dry bed.", ha="center", fontsize=7.5)
        fig.tight_layout()
        return save(fig, self.p("figA1_calendar_area"))

    # Figure A2
    def month_quality(self, m):
        wb = self.wb
        q = wb.q[wb.q.month == m]
        fig, axs = plt.subplots(4, 2, figsize=(7.0, 6.8))
        for ax, b in zip(axs.flat, BANDS):
            ax.plot([str(y)[2:] for y in q.year], q[b], "-o", color=C_OPEN, ms=3.5, lw=1.2)
            thresholds(ax, b)
            vals = [v for v in q[b] if isnum(v)] + [PARAMS[b]["warn"]]
            ax.set_ylim(0, max(vals) * 1.2)
            ax.tick_params(labelsize=7.5)
            ax.set_title(f"{LABEL[b]} ({UNIT[b]})" if b != "tsi" else LABEL[b], fontsize=9)
        fig.tight_layout()
        return save(fig, self.p("figA2_month_quality"))


# ---------------------------------------------------------------- satellite map
TILE_URLS = {
    "img": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    "lbl": "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/"
           "MapServer/tile/{z}/{y}/{x}",
}


def tile(layer, z, x, y):
    path = os.path.join(CACHE, "tiles", layer, str(z), str(x), f"{y}.png")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        url = TILE_URLS[layer].format(z=z, x=x, y=y)
        for attempt in range(4):
            try:
                data = urllib.request.urlopen(urllib.request.Request(
                    url, headers={"User-Agent": "uwba-report-builder/1.0"}), timeout=60).read()
                break
            except Exception:
                time.sleep(2 + 3 * attempt)
        else:
            raise RuntimeError(f"could not download map tile {url}")
        tmp = f"{path}.{os.getpid()}.part"   # several builds can run at once: never leave half a tile
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    return Image.open(path).convert("RGBA")


def prefetch_tiles(z, tx0, ty0, tx1, ty1, layers=("img", "lbl")):
    """Download the tiles of a map 8 at a time (one after another, a big map waited minutes)."""
    from concurrent.futures import ThreadPoolExecutor
    jobs = [(layer, z, tx, ty) for layer in layers for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1)
            if not os.path.exists(os.path.join(CACHE, "tiles", layer, str(z), str(tx), f"{ty}.png"))]
    if jobs:
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda j: tile(*j), jobs))


def lonlat_px(lon, lat, z):
    n = 256 * 2 ** z
    lr = math.radians(lat)
    return (lon + 180) / 360 * n, (1 - math.log(math.tan(lr) + 1 / math.cos(lr)) / math.pi) / 2 * n


def satellite_map(wb: WB, path):
    W, H = 1030, 524
    minx, miny, maxx, maxy = wb.geom.bounds
    clon, clat = (minx + maxx) / 2, (miny + maxy) / 2
    mlat = 111320.0
    mlon = 111320.0 * math.cos(math.radians(clat))
    wm = max((maxx - minx) * mlon * 1.45, (maxy - miny) * mlat * 1.45 * W / H, 600.0)
    z = int(math.floor(math.log2(156543.03 * math.cos(math.radians(clat)) * W / wm)))
    z = max(10, min(18, z))
    cx, cy = lonlat_px(clon, clat, z)
    mpp = 156543.03 * math.cos(math.radians(clat)) / 2 ** z
    wpx = wm / mpp
    hpx = wpx * H / W
    x0, y0, x1, y1 = cx - wpx / 2, cy - hpx / 2, cx + wpx / 2, cy + hpx / 2
    tx0, ty0, tx1, ty1 = int(x0 // 256), int(y0 // 256), int(x1 // 256), int(y1 // 256)
    prefetch_tiles(z, tx0, ty0, tx1, ty1)
    mos = {}
    for layer in ("img", "lbl"):
        im = Image.new("RGBA", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256))
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                im.paste(tile(layer, z, tx, ty), ((tx - tx0) * 256, (ty - ty0) * 256))
        box = (int(x0 - tx0 * 256), int(y0 - ty0 * 256), int(x1 - tx0 * 256), int(y1 - ty0 * 256))
        mos[layer] = im.crop(box).resize((W, H), Image.LANCZOS)
    sx = W / (x1 - x0)
    fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
    ax = fig.add_axes((0, 0, 1, 1))
    ax.imshow(mos["img"], extent=(0, W, H, 0))
    geoms = list(wb.geom.geoms) if wb.geom.geom_type == "MultiPolygon" else [wb.geom]
    for g in geoms:
        pts = [((lonlat_px(lo, la, z)[0] - x0) * sx, (lonlat_px(lo, la, z)[1] - y0) * sx)
               for lo, la in g.exterior.coords]
        ax.add_patch(MplPolygon(pts, closed=True, facecolor=(0.11, 0.30, 0.85, 0.62), edgecolor="none"))
        ax.add_patch(MplPolygon(pts, closed=True, facecolor="none", edgecolor="#ff1a1a", lw=2.6))
    ax.imshow(mos["lbl"], extent=(0, W, H, 0))
    px, py = lonlat_px(wb.p["centroid_lon"], wb.p["centroid_lat"], z)
    ax.plot((px - x0) * sx, (py - y0) * sx, marker="*", color="#ff1a1a", ms=7)
    # scale bar
    m_per_out_px = mpp / sx
    target = W * 0.12 * m_per_out_px
    nice = min([50, 100, 200, 250, 500, 1000, 2000, 5000], key=lambda v: abs(v - target))
    blen = nice / m_per_out_px
    ax.add_patch(plt.Rectangle((12, H - 30), blen, 18, facecolor="white", edgecolor="#555", alpha=0.85))
    ax.text(12 + 6, H - 21, f"{nice} m" if nice < 1000 else f"{nice // 1000} km", fontsize=8, va="center")
    ax.text(W - 14, H - 18, "Imagery © Esri, Maxar, Earthstar Geographics", ha="right", va="center", fontsize=9,
            bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="none"))
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)
    ax.axis("off")
    return save_photo(fig, path)


def save_photo(fig, path):
    """Save a satellite map as JPEG (a PNG of imagery is about 1 MB; this is about 0.15 MB). Returns its path."""
    jpg = os.path.splitext(path)[0] + ".jpg"
    fig.savefig(jpg, dpi=100, format="jpg", pil_kwargs={"quality": 85, "optimize": True})
    plt.close(fig)
    return jpg


# ---------------------------------------------------------------- docx writer
SZ = '<w:sz w:val="20"/><w:szCs w:val="20"/>'
BORDER = ('<w:tcBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
          '<w:left w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
          '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
          '<w:right w:val="single" w:sz="4" w:space="0" w:color="000000"/></w:tcBorders>')
TBL_BORDERS = ('<w:tblBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
               '<w:left w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
               '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
               '<w:right w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
               '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
               '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/></w:tblBorders>')
RCOL = {"Good": "1B7F3B", "Moderate": "9A6700", "Poor": "B3261E"}


def run_xml(text, b=False, color=None, page_break=False):
    rpr = ("<w:b/><w:bCs/>" if b else "") + (f'<w:color w:val="{color}"/>' if color else "") + SZ
    if page_break:
        return f'<w:r><w:rPr>{rpr}</w:rPr><w:br w:type="page"/></w:r>'
    parts = []
    for i, t in enumerate(text.split("\n")):  # a line break inside a cell, e.g. a unit under its header
        if i:
            parts.append("<w:br/>")
        sp = ' xml:space="preserve"' if (t[:1].isspace() or t[-1:].isspace()) else ""
        parts.append(f"<w:t{sp}>{escape(t)}</w:t>")
    return f"<w:r><w:rPr>{rpr}</w:rPr>{''.join(parts)}</w:r>"


class Writer:
    def __init__(self, title):
        self.doc = Document(TEMPLATE)
        body = self.doc.element.body
        self.body = body
        sect_ps = [p for p in body.iterchildren(qn("w:p"))
                   if p.pPr is not None and p.pPr.find(qn("w:sectPr")) is not None]
        self.sect_portrait = copy.deepcopy(sect_ps[0].pPr.find(qn("w:sectPr")))
        self.sect_landscape = copy.deepcopy(sect_ps[1].pPr.find(qn("w:sectPr")))
        self.final = body.find(qn("w:sectPr"))
        for el in list(body):
            if el is not self.final:
                body.remove(el)
        for rid, rel in list(self.doc.part.rels.items()):
            if rel.reltype.endswith("/image"):
                del self.doc.part.rels[rid]
        cp = self.doc.core_properties
        cp.title = title
        cp.author = "Urban Water Body Analyzer"
        cp.last_modified_by = "Urban Water Body Analyzer"
        cp.comments = ""
        cp.subject = ""
        cp.keywords = ""
        self.fig_no = 0

    def add(self, xml):
        el = parse_xml(xml)
        self.final.addprevious(el)
        return el

    def para(self, content, jc=None, before=None, after=None, line=None, keep=False, style=None, b=False):
        sp = ""
        if before is not None or after is not None or line is not None:
            sp = "<w:spacing" + (f' w:before="{before}"' if before is not None else "") + \
                 (f' w:after="{after}"' if after is not None else "") + \
                 (f' w:line="{line}" w:lineRule="auto"' if line is not None else "") + "/>"
        ppr = (f'<w:pStyle w:val="{style}"/>' if style else "") + ("<w:keepNext/>" if keep else "") + sp + \
              (f'<w:jc w:val="{jc}"/>' if jc else "") + f"<w:rPr>{SZ}</w:rPr>"
        if isinstance(content, str):
            runs = run_xml(content, b=b) if content else ""
        else:
            runs = "".join(run_xml(t, **kw) for t, kw in content)
        return self.add(f"<w:p {nsdecls('w')}><w:pPr>{ppr}</w:pPr>{runs}</w:p>")

    def text(self, s):
        return self.para(s, jc="both", after=120, line=300)

    def note(self, s):
        return self.para(s, jc="both", after=100, line=300)

    def blank(self):
        return self.para("", jc="both", after=60, line=300)

    def h1(self, s):
        return self.para(s, style="Heading1")

    def h2(self, s):
        return self.para(s, style="Heading2")

    def page_break(self):
        return self.add(f"<w:p {nsdecls('w')}><w:pPr><w:rPr>{SZ}</w:rPr></w:pPr>"
                        f"{run_xml('', page_break=True)}</w:p>")

    def section_break(self, landscape_before=False):
        sect = copy.deepcopy(self.sect_landscape if landscape_before else self.sect_portrait)
        p = parse_xml(f"<w:p {nsdecls('w')}><w:pPr><w:rPr>{SZ}</w:rPr></w:pPr></w:p>")
        p.pPr.append(sect)
        self.final.addprevious(p)

    def table_title(self, s):
        return self.para(s, keep=True, before=120, after=70, b=True)

    def figure(self, path, width_in, caption):
        with Image.open(path) as im:
            w, h = im.size
        inline = self.doc.part.new_pic_inline(path, Inches(width_in), Inches(width_in * h / w))
        p = self.add(f"<w:p {nsdecls('w')}><w:pPr><w:keepNext/><w:spacing w:before=\"80\"/>"
                     f"<w:jc w:val=\"center\"/><w:rPr>{SZ}</w:rPr></w:pPr></w:p>")
        r = OxmlElement("w:r")
        r.append(parse_xml(f"<w:rPr {nsdecls('w')}><w:noProof/>{SZ}</w:rPr>"))
        drw = OxmlElement("w:drawing")
        drw.append(inline)
        r.append(drw)
        p.append(r)
        self.para(caption, jc="center", before=40, after=200)

    def table(self, widths, rows, header=True, annex=False, first_left=False, keep=None):
        """rows: list of lists; a cell is a str, or a list of (text, run-kwargs) for coloured cells."""
        total = sum(widths)
        mar = ('<w:tcMar><w:top w:w="4" w:type="dxa"/><w:left w:w="40" w:type="dxa"/><w:bottom w:w="4" '
               'w:type="dxa"/><w:right w:w="40" w:type="dxa"/></w:tcMar>') if annex else \
              ('<w:tcMar><w:top w:w="45" w:type="dxa"/><w:left w:w="70" w:type="dxa"/><w:bottom w:w="45" '
               'w:type="dxa"/><w:right w:w="70" w:type="dxa"/></w:tcMar>')
        ind = '<w:tblInd w:w="-3" w:type="dxa"/>' if annex else ""
        x = [f'<w:tbl {nsdecls("w")}><w:tblPr><w:tblW w:w="{total}" w:type="dxa"/>{ind}{TBL_BORDERS}'
             '<w:tblCellMar><w:left w:w="10" w:type="dxa"/><w:right w:w="10" w:type="dxa"/></w:tblCellMar>'
             '<w:tblLook w:val="0000" w:firstRow="0" w:lastRow="0" w:firstColumn="0" w:lastColumn="0" '
             'w:noHBand="0" w:noVBand="0"/></w:tblPr><w:tblGrid>']
        x += [f'<w:gridCol w:w="{w}"/>' for w in widths]
        x.append("</w:tblGrid>")
        for ri, row in enumerate(rows):
            is_head = header and ri == 0
            x.append("<w:tr><w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if is_head else "") + "</w:trPr>")
            for ci, (cell, w) in enumerate(zip(row, widths)):
                shd = '<w:shd w:val="clear" w:color="auto" w:fill="E7E6E6"/>' if is_head else ""
                left = (annex or first_left) and ci == 0 and not is_head
                jc = "" if left else '<w:jc w:val="center"/>'
                keep_x = "" if (annex or keep is False or (keep is None and len(rows) > 16)) else "<w:keepNext/>"
                if isinstance(cell, str):
                    runs = run_xml(cell, b=is_head)
                else:
                    runs = "".join(run_xml(t, **kw) for t, kw in cell)
                x.append(f'<w:tc><w:tcPr><w:tcW w:w="{w}" w:type="dxa"/>{BORDER}{shd}{mar}</w:tcPr>'
                         f'<w:p><w:pPr>{keep_x}{jc}<w:rPr>{SZ}</w:rPr></w:pPr>{runs}</w:p></w:tc>')
            x.append("</w:tr>")
        x.append("</w:tbl>")
        return self.add("".join(x))

    def save(self, path):
        self.doc.save(path)


def rated(band, v, fmt=fA):
    r = rating(band, v)
    if r is None:
        return "–"
    col = RCOL[r]
    return [(fmt(band, v) + " ", {"color": col}), (r[0], {"b": True, "color": col})]


# ---------------------------------------------------------------- text helpers
def compass(lat1, lon1, lat2, lon2):
    dy = (lat2 - lat1) * 111.32
    dx = (lon2 - lon1) * 111.32 * math.cos(math.radians(lat1))
    dist = math.hypot(dx, dy)
    ang = (math.degrees(math.atan2(dx, dy)) + 360) % 360
    names = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"]
    return dist, names[int((ang + 22.5) // 45) % 8]


def month_list(ms):
    return lst([MONF[m - 1] for m in ms])


def poor_years(wb, b):
    """Years that hold most of the Poor months of an indicator."""
    q = wb.q
    c = q[q[b + "_r"] == "Poor"].groupby("year").size()
    if c.empty:
        return []
    share = c / q.groupby("year").size().reindex(c.index)
    top = share[share >= 0.6].index.tolist()
    return top if 0 < len(top) < len(wb.years) else []


def rho_text(b, r, L):
    if not isnum(r):
        return ""
    if b == "secchi":
        if r >= 0.3:
            return f"The water is clearer when the {L} holds more water."
        if r <= -0.3:
            return f"The water tends to be less clear when the {L} is fuller."
        return f"It does not follow the size of the {L} closely."
    if r <= -0.5:
        return (f"It is closely tied to the amount of water in the {L}: the values are high when the {L} "
                f"is small and low when it is full.")
    if r <= -0.3:
        return f"It tends to be higher when the {L} holds less water, although the link is not strong."
    if r >= 0.3:
        return f"It tends to be higher when the {L} is fuller."
    return f"It does not follow the size of the {L} closely."


# ---------------------------------------------------------------- the report
def build(wb: WB, out_path, workdir):
    f = wb.f
    L = wb.L
    N = wb.name
    ch = Charts(wb, workdir)
    Y = wb.yearly()
    yrs_data = [y for y in wb.years if Y.loc[y, "n"] > 0]
    yrs_q = [y for y in wb.years if Y.loc[y, "nq"] > 0]
    figno = [0]

    def fig_caption(s):
        figno[0] += 1
        return f"Figure {figno[0]}: {s}"

    W = Writer(f"Water area and water quality of {N}, {wb.city}")

    # ----- title page
    W.para([(f"WATER AREA AND WATER QUALITY OF {wb.title_name}, {wb.city.upper()}", {"b": True})],
           jc="center", before=2200, after=200)
    W.para(f"A month-by-month satellite assessment, {wb.span}", jc="center", after=120)
    W.para("Data source: Urban Water Body Analyzer", jc="center", after=120)
    W.para("Water, Climate and Sustainability Lab, Indian Institute of Technology Indore", jc="center", after=120)
    W.para(REPORT_MONTH, jc="center", after=120)
    W.page_break()

    # ----- contents
    W.h1("Contents")
    toc = ["1. Introduction", "2. Study Area: Profile of the Lake" if L == "lake" else "2. Study Area: Profile of the Pond",
           "3. Data and Methods", "4. Change in Water Area, Year by Year",
           f"5. Year-wise Description, {wb.years[0]} to {wb.years[-1]}",
           "6. Indicator-wise Analysis of Water Quality", "7. Water Area and Water Quality Together",
           "8. Summary and Conclusions", f"Annexure A: Month-wise Table, {wb.span}",
           "Annexure B: Month-by-Year Tables for Every Parameter", "Annexure C: Quality Ratings, Counted by Year",
           "Annexure D: Calendar-month Charts"]
    for t in toc:
        W.para(t, after=60, line=300)
    W.page_break()

    # ----- 1. Introduction
    W.h1("1. Introduction")
    W.text(f"This report describes how the water area and the water quality of {N} in {wb.city} changed from "
           f"{wb.span}. It is report {wb.no} of a series of {wb.n_total} reports, one for each of the "
           f"{wb.n_total} water bodies of {wb.city} mapped on the platform. All the numbers come from the Urban "
           f"Water Body Analyzer of the Water, Climate and Sustainability Lab at IIT Indore, which works from "
           f"satellite images and gives a separate set of values for each month.")
    W.text(f"The report is arranged so that the yearly picture comes first and the monthly detail follows. "
           f"Chapter 4 follows the change in water area through the years. Chapter 5 goes through each year from "
           f"{wb.years[0]} to {wb.years[-1]} month by month, saying how much open water there was, how much of the "
           f"{L} was dry or covered with algae or weeds, and what the water quality was like. Chapter 6 takes the "
           f"eight water quality indicators one at a time and looks at how each of them behaved over the whole "
           f"period, and Chapter 7 puts area and quality together. The complete month-wise table, with every value "
           f"for every month, is given in Annexure A, and the same data are laid out in month-by-year tables in "
           f"Annexure B.")
    if wb.location_text:
        W.text(wb.location_text)
    else:
        clat, clon, cname = wb.centre
        dist, dirn = compass(clat, clon, wb.p["centroid_lat"], wb.p["centroid_lon"])
        size = "large" if wb.ext >= 100 else ("medium-sized" if wb.ext >= 20 else ("small" if wb.ext >= 5 else "very small"))
        cc = f"the city centre ({cname})" if cname else "the centre of the city"
        where = f"about {dist:.1f} km {dirn} of {cc}" if dist >= 1 else f"close to {cc}"
        loc = f", in the {wb.locality} area" if wb.locality else ""
        W.text(f"{N} is a {size} water body {where}{loc}, with a maximum mapped extent of {f.ha(wb.ext) if wb.ext >= 1 else f'{wb.ext:.2f}'} ha. "
               f"Like most water bodies of {wb.region} it is filled mainly by the monsoon rains, so the amount "
               f"of water in it depends a great deal on the monsoon and on how fast the water is lost afterwards "
               f"through evaporation, seepage and use. The satellite record is a useful way of seeing this, because "
               f"it shows every month, including the months in which nobody visits the {L}.")
    W.figure(satellite_map(wb, ch.p("fig01_map")), 3.75,
             fig_caption(f"{N} (outlined in red) on satellite imagery. Source: Urban Water Body Analyzer"))

    # ----- 2. Study area
    W.h1(toc[1])
    s_idx = wb.p["shape_index"]
    if s_idx > 2:
        shp = ("A circle has an index of 1, so a value above 2 means that the shoreline is irregular, with bays "
               f"and shallow margins. Such margins are the first parts of a {L} to dry out or to fill with weeds")
    elif s_idx > 1.5:
        shp = ("A circle has an index of 1, so a value between 1.5 and 2 means that the shoreline is moderately "
               f"irregular. Shallow margins and bays are the first parts of a {L} to dry out or to fill with weeds")
    else:
        shp = ("A circle has an index of 1, so a value this close to 1 means that the outline is fairly compact, "
               "with few bays or long, narrow arms")
    cv = wb.u.open_ha.std() / max(wb.u.open_ha.mean(), 1e-9)
    if s_idx > 1.5:
        shp += (f", which is one reason why the {L} changes so much from month to month." if cv > 0.2
                else ", although this " + L + " changes relatively little from month to month.")
    else:
        shp += "."
    W.text(f"The platform gives a short profile for each water body, which is reproduced in Table 1. The maximum "
           f"extent of {N} is {wb.ext:.1f} ha. This is the largest area that the platform has ever mapped as water "
           f"for the {L}, and all the percentages of water used in this report are measured against it. The "
           f"perimeter is {wb.p['perimeter_m'] / 1000:.2f} km and the mean width is {wb.p['mean_width_m']:.0f} m. "
           f"The shape index is {s_idx:.2f}. {shp}")
    W.table_title(f"Table 1: Profile of {N}" + ("" if "(WB-" in N else f" (water body {wb.no})"))
    rows = [["Item", "Value"], ["Maximum extent", f"{wb.ext:.1f} ha"],
            ["Perimeter", f"{wb.p['perimeter_m'] / 1000:.2f} km"], ["Shape index", f"{s_idx:.2f}"],
            ["Mean width", f"{wb.p['mean_width_m']:.0f} m"],
            ["Centre of the " + L, f"{wb.p['centroid_lat']:.5f} N, {wb.p['centroid_lon']:.5f} E"],
            ["Months in the record", f"{wb.n} ({wb.span})"],
            ["Months with data", f"{wb.n_use} ({wb.n_ok} with no clouds and {wb.n_low} partly cloudy)"]]
    if wb.n_wq < wb.n_use:
        rows.append(["Months with water quality values", str(wb.n_wq)])
    rows.append(["Platform ID", f"WB-{wb.no} ({wb.uid})"])
    W.table([4000, 5026], rows)
    W.blank()
    none = wb.d[wb.d.qc_flag == "no_images"]
    mons = none.month.isin([6, 7, 8, 9]).sum()
    t = (f"Of the {wb.n} months, {wb.n_ok} have images with no clouds and another {wb.n_low} are partly cloudy. The platform "
         f"still reports values for the partly cloudy months, so they are used in this report and are marked as "
         f"partly cloudy in the annexure. The other {wb.n_none} months had no usable image. ")
    if wb.n_none and mons / wb.n_none >= 0.5:
        t += ("Most of these fall in the monsoon, from June to September, when cloud cover is heavy. This is an "
              f"important limit of the data: the months in which the {L} fills up are the months that are most "
              "often missing, so the exact timing of the monsoon refill can only be seen from the months on either side.")
    W.text(t)

    # ----- 3. Data and methods
    W.h1("3. Data and Methods")
    W.h2("3.1 Water area classes")
    t = (f"For every month the platform divides the mapped area of the {L} into four classes. Open water is water "
         "that is clear of any cover. Green or algae-covered water is water where a green layer, mostly algae, is "
         "present on the surface. Weed-covered water is water where floating or emergent plants such as water "
         "hyacinth cover the surface. Dry bed is the part of the lake bed that has no water at all. ")
    low_sum = wb.u.loc[wb.u.cls_sum.idxmin()]
    if low_sum.cls_sum < 0.9 * wb.ext:
        t += (f"The four classes together cover the {L} in a month with no clouds, but they do not always add up to the "
              f"{wb.ext:.1f} ha maximum extent. In the dry months the water that has gone is no longer counted as "
              f"{L} at all, and the dry bed is the part that is still visible as bare ground, so the sum of the "
              f"classes can fall to about {f.ha(low_sum.cls_sum)} ha (as in {wb.mlabel(low_sum)}). ")
    else:
        t += (f"The four classes together cover almost the whole {wb.ext:.1f} ha maximum extent in every month with "
              "data. ")
    t += ("For this reason the open water area is used as the main measure of how much water there is, and the "
          "water percentage in Annexure A is the share of the maximum extent that was open or green water, as "
          "given by the platform.")
    W.text(t)
    W.h2("3.2 Water quality indicators")
    W.text(f"The platform also gives the average value of eight water quality indicators over the open and green "
           f"water of the {L} in each month. These are chlorophyll-a, turbidity, total suspended matter, coloured "
           f"dissolved organic matter (CDOM), cyanobacteria, Secchi depth, the Trophic State Index and water "
           f"temperature. Each value is shown with a rating of Good, Moderate or Poor. The units and the levels at "
           f"which the rating changes are given in Table 2. These are the levels used by the platform for its "
           f"ratings. They are not national standards, and they are used here only to follow the platform.")
    W.table_title("Table 2: Indicators, units and the levels used by the platform for rating")
    rows = [["Indicator", "Unit", "Good", "Moderate", "Poor"]]
    for b in BANDS:
        p = PARAMS[b]
        g, wv = trim(f"{p['good']:.1f}"), trim(f"{p['warn']:.1f}")
        if p["high_bad"]:
            rows.append([LABEL[b], UNIT[b], f"{g} or below", f"above {g} to {wv}", f"above {wv}"])
        else:
            rows.append([LABEL[b], UNIT[b], f"{float(g):.1f} and above", f"{float(wv):.1f} to {float(g):.1f}",
                         f"below {float(wv):.1f}"])
    W.table([2300, 1300, 1700, 1850, 1876], rows, first_left=False)
    W.blank()
    small_t = ("" if wb.ext >= 100 else
               f" The MODIS pixel is about 1 km across, which is larger than this {L}, so for a water body of this "
               "size the temperature also reflects the land around it and should be read with caution.")
    W.text("A few of these need a comment. Chlorophyll-a is a measure of the amount of algae in the water. Turbidity "
           "and total suspended matter both describe how much material is floating in the water, and in a shallow "
           "water body they depend on the wind, on the amount of silt washed in, and on how much the bottom is "
           "stirred up when the water is low. CDOM is the brown colour from dissolved organic matter, which comes "
           "from decaying plants and from the surrounding catchment. Cyanobacteria, or blue-green algae, are the "
           "group of algae that can form harmful blooms. Secchi depth is how deep a white disc can be seen below "
           "the surface, so a higher value means clearer water. The Trophic State Index combines the algae and "
           "clarity measures into a single number, where a higher value means a more nutrient-rich lake. Water "
           "temperature comes from the MODIS satellite sensor and is a surface temperature." + small_t)
    W.h2("3.3 Completeness of the monthly values")
    nowq = wb.u[~wb.u.wq]
    t = (f"All the values in this report were taken directly from the platform's monthly records for this water "
         f"body, so none of them is read off a chart or estimated. ")
    if len(nowq):
        t += (f"In {plural(len(nowq), 'month')} with a usable image ({lst([wb.mlabel(r) for _, r in nowq.iterrows()]) if len(nowq) <= 8 else 'listed in Annexure A'}) "
              f"the {L} had too little open or green water for the water quality to be measured, so these months "
              f"have area values but no water quality values. The water quality statistics in this report are "
              f"therefore based on {wb.n_wq} months, and the area statistics on {wb.n_use} months.")
    else:
        t += f"Every month with a usable image also has a full set of water quality values, {wb.n_wq} months in all."
    W.text(t)
    W.h2("3.4 Coverage by year")
    W.table_title("Table 3: Number of months with usable images, by year")
    rows = [["Year", "Months in record", "No Cloudy", "Partly cloudy", "Months with No data", "Months with data"]]
    for y in wb.years:
        dy = wb.year_rows(y)
        rows.append([str(y), str(len(dy)), str((dy.qc_flag == "ok").sum()), str((dy.qc_flag == "low_coverage").sum()),
                     str((dy.qc_flag == "no_images").sum()), str(dy.usable.sum())])
    W.table([1500, 1500, 1600, 1600, 1600, 1226], rows)
    W.blank()
    nn = {y: int((wb.year_rows(y).qc_flag == "no_images").sum()) for y in wb.years}
    full = [y for y in wb.years if nn[y] == 0 and len(wb.year_rows(y)) == 12]
    t = ""
    if wb.last_month < 12:
        t += (f"The record for {wb.last_year} ends in {MONF[wb.last_month - 1]}, so it has only "
              f"{['', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'eleven'][wb.last_month]} months. ")
    others = [v for y, v in nn.items() if y not in full]
    if others:
        lo, hi = min(others), max(others)
        t += f"In every other year there {'is' if hi == 1 else 'are'} {lo if lo == hi else f'{lo} to {hi}'} {'month' if hi == 1 else 'months'} with no image"
        if full:
            pc = {y: int((wb.year_rows(y).qc_flag == 'low_coverage').sum()) for y in full}
            t += (f", and in {lst(full)} the images were available for all twelve months"
                  + (f", although {lst([f'{pc[y]} of them in {y}' for y in full if pc[y]])} are partly cloudy" if any(pc.values()) else "")
                  + ".")
        else:
            t += "."
    W.text(t)

    # ----- 4. Change in water area
    W.h1("4. Change in Water Area, Year by Year")
    # month used for the year-to-year comparison
    cm = None
    for m in [1, 12, 2, 11, 10, 3]:
        if all((wb.row(y, m) is not None and wb.row(y, m).usable) for y in wb.years):
            cm = m
            break
    if cm is None:
        cm = int(wb.u.groupby("month").size().idxmax())
    cmyears = [y for y in wb.years if wb.row(y, cm) is not None and wb.row(y, cm).usable]
    cmr = {y: wb.row(y, cm) for y in cmyears}
    CM = MONF[cm - 1]
    CMS = CM[:-1] + "ies" if CM.endswith("ary") else CM + "s"
    W.h2(f"4.1 {CM} of each year")
    allclear = all(cmr[y].qc_flag == "ok" for y in cmyears)
    med = np.median([cmr[y].open_ha for y in cmyears])
    t = (f"{CM} is the month in which every year has {'an image with no clouds' if allclear else 'a usable image'}"
         + (f" and in which the {L} is usually close to full" if med >= 0.8 * wb.ext else "")
         + ", so it is the cleanest way to compare one year with another. ")
    ylow = min(cmyears, key=lambda y: cmr[y].open_ha)
    r = cmr[ylow]
    t += (f"{CM} {ylow} was the lowest {CM} in the record: only {f.ha(r.open_ha)} ha of open water, with about "
          f"{f.ha(r.green_ha)} ha of algae-covered water, {f.ha(r.weed_ha)} ha of weeds and {f.ha(r.dry_ha)} ha of dry bed. ")
    oth = [cmr[y].open_ha for y in cmyears if y != ylow]
    if oth:
        t += f"Every other {CM} had between {f.ha(min(oth))} and {f.ha(max(oth))} ha of open water. "
    nearfull = [y for y in cmyears if cmr[y].open_ha >= 0.95 * wb.ext]
    if nearfull and len(nearfull) < len(cmyears):
        t += f"In {lst(nearfull)} the {L} was almost at its full extent. "
    elif nearfull:
        t += f"In every year the {L} was almost at its full extent in {CM}. "
    # run at the end of the record
    vals = [cmr[y].open_ha for y in cmyears]
    k = len(vals) - 1
    while k > 0 and vals[k] < vals[k - 1] - 0.005 * wb.ext:
        k -= 1
    if len(vals) - 1 - k >= 2:
        ys = cmyears[k:]
        t += (f"From {ys[0]} the {CM} water has dropped every year, to "
              f"{lst([f'{f.ha(cmr[y].open_ha)} ha in {y}' for y in ys[1:]])}. ")
        pct = (1 - vals[-1] / vals[k]) * 100 if vals[k] else 0
        t += f"The {CM} {ys[-1]} figure is about {pct:.0f} per cent below {CM} {ys[0]}."
    else:
        k = len(vals) - 1
        while k > 0 and vals[k] > vals[k - 1] + 0.005 * wb.ext:
            k -= 1
        if len(vals) - 1 - k >= 2:
            ys = cmyears[k:]
            t += (f"From {ys[0]} the {CM} water has risen every year, to "
                  f"{lst([f'{f.ha(cmr[y].open_ha)} ha in {y}' for y in ys[1:]])}.")
    W.text(t.strip())
    W.figure(ch.january(cm, cmyears), 6.25,
             fig_caption(f"Water area in {CM} of each year, and the change from the previous {CM}"))
    if len(cmyears) > 1:
        dl = [(cmyears[i], cmr[cmyears[i]].open_ha - cmr[cmyears[i - 1]].open_ha) for i in range(1, len(cmyears))]
        big = max(dl, key=lambda x: abs(x[1]))
        prev = cmyears[cmyears.index(big[0]) - 1]

        def chg(v):
            if f.ha(abs(v)) == "0":
                return "no change"
            return f"a {'rise' if v >= 0 else 'fall'} of {f.ha(abs(v))} ha"

        rest = [x for x in dl if x is not big]
        small = [x for x in rest if abs(x[1]) < 0.05 * wb.ext]
        large = [x for x in rest if abs(x[1]) >= 0.05 * wb.ext]
        t = f"The biggest change between two {CMS} was the {'rise' if big[1] >= 0 else 'fall'} of {f.ha(abs(big[1]))} ha between {prev} and {big[0]}."
        if small and large:
            t += (f" The other changes were small in {lst([f'{y} ({chg(v)})' for y, v in small])}, and larger in "
                  f"{lst([f'{y} ({chg(v)})' for y, v in large])}.")
        elif small:
            t += f" All the other changes were small: {lst([f'{y} ({chg(v)})' for y, v in small])}."
        elif large:
            t += f" The changes in the other years were {lst([f'{chg(v)} in {y}' for y, v in large])}."
        W.text(t)

    W.h2("4.2 All months together")
    cmean = wb.u.groupby("month").open_ha.mean()
    mx, mn = cmean.max(), cmean.min()
    fullest = [m for m in cmean.index if cmean[m] >= mx - 0.05 * (mx - mn) - 1e-9 and mx - mn > 0] or [int(cmean.idxmax())]
    smallest = [m for m in cmean.index if cmean[m] <= mn + 0.10 * (mx - mn) + 1e-9] or [int(cmean.idxmin())]
    t = (f"{CM} alone does not show how much the {L} shrinks every dry season. Figure {figno[0] + 1} shows the "
         f"area of every month with data. ")
    if mx - mn < 0.1 * wb.ext:
        t += (f"The difference between the fullest and the emptiest calendar month is small, about "
              f"{f.ha(mx - mn)} ha on average, so the {L} holds much the same amount of water through the year. ")
    else:
        t += (f"The pattern repeats each year. Averaged over all the years, the {L} is fullest in "
              f"{month_list(fullest)}, with about {f.ha(mx)} ha of open water, and smallest in "
              f"{month_list(smallest)}, with about {f.ha(mn)} ha, after which the monsoon fills it again. ")
    lowm = int((wb.u.water_ha < 0.1 * wb.ext).sum())
    if lowm >= 0.5 * wb.n_use:
        t += (f"For most of the record the platform maps little or no water inside the outline of {N}: in {lowm} of "
              f"the {wb.n_use} months with data, open and green water together covered less than 10 per cent of the "
              f"maximum extent. The rest of the outline was not classed as water, weeds or dry bed in those months, "
              f"which usually means it was covered by vegetation or was too small or mixed for the satellite to "
              f"classify. The figures in this report describe what the satellite saw and should be read with this "
              f"in mind. ")
    monsoon_missing = wb.d[(wb.d.qc_flag == "no_images") & wb.d.month.isin([6, 7, 8, 9])]
    if len(monsoon_missing) >= 3:
        t += ("In several years the monsoon months are missing from the record because of cloud, so the figure "
              "has gaps there.")
    W.text(t.strip())
    W.figure(ch.all_months(), 6.25, fig_caption(f"Water area by class for every month with data, {wb.span}"))

    W.h2("4.3 Yearly summary")
    W.table_title("Table 4: Open water area and dry bed by year (ha)")
    rows = [["Year", "Months", HU("Mean open water"), HU("Highest month"), HU("Lowest month"), HU("Mean dry bed"),
             HU("Largest dry bed")]]
    for y in yrs_data:
        r = Y.loc[y]
        rows.append([str(y), str(int(r.n)), f.ha(r.open_mean), f"{f.ha(r.open_max)} ({MON[int(r.open_max_m) - 1]})",
                     f"{f.ha(r.open_min)} ({MON[int(r.open_min_m) - 1]})", f.ha(r.dry_mean),
                     f"{f.ha(r.dry_max)} ({MON[int(r.dry_max_m) - 1]})"])
    W.table([794, 796, 1235, 1484, 1483, 1285, 1949], rows)
    W.blank()
    W.figure(ch.yearly_area(Y), 5.83,
             fig_caption("Yearly mean open water and dry bed, and the lowest and highest month of each year"))
    Yd = Y.loc[yrs_data]
    ylo, yhi = Yd.open_mean.idxmin(), Yd.open_mean.idxmax()
    ties = [y for y in yrs_data if f.ha(Yd.loc[y, "open_mean"]) == f.ha(Yd.loc[yhi, "open_mean"])]
    t = (f"The average open water area was lowest in {ylo}, at {f.ha(Yd.loc[ylo, 'open_mean'])} ha, and highest in "
         f"{lst(ties)}, at {f.ha(Yd.loc[yhi, 'open_mean'])} ha"
         + (", the best years in the record. " if len(ties) > 1 else ", the best year in the record. "))
    ch_list = [f"{f.ha_signed(Yd.loc[yrs_data[i], 'open_mean'] - Yd.loc[yrs_data[i - 1], 'open_mean'])} ha in {yrs_data[i]}"
               for i in range(1, len(yrs_data))]
    if ch_list:
        t += f"The year-to-year changes in the average were {lst(ch_list)}. "
    last = wb.last_year
    if wb.last_month < 12 and last in yrs_data:
        miss = [m for m in (7, 8, 9) if wb.row(last, m) is None or not wb.row(last, m).usable]
        t += (f"Because {last} covers only {plural(int(Yd.loc[last, 'n']), 'month')} with data"
              + (", and misses the monsoon months," if miss else "")
              + " its average is not exactly comparable with the full years.")
    W.text(t.strip())
    lows = [f"{f.ha(Yd.loc[y, 'open_min'])} ha in {MONF[int(Yd.loc[y, 'open_min_m']) - 1]} {y}" for y in yrs_data]
    t = f"The yearly low point of the {L} has also varied. The lowest values were {lst(lows)}. "
    empty = [y for y in yrs_data if Yd.loc[y, "open_min"] < 0.05 * wb.ext]
    if empty:
        t += (f"In {'every year' if len(empty) == len(yrs_data) else lst(empty)} the open water fell below 5 per cent "
              f"of the maximum extent, which means the {L} was almost empty. ")
    dmax, dmin = Yd.dry_mean.idxmax(), Yd.dry_mean.idxmin()
    if Yd.dry_mean.max() >= 0.02 * wb.ext:
        t += (f"The dry bed tells the same story: it averaged about {f.ha(Yd.loc[dmax, 'dry_mean'])} ha in {dmax}, "
              f"but only {f.ha(Yd.loc[dmin, 'dry_mean'])} ha in {dmin}.")
    elif f.ha(Yd.dry_max.max()) == "0":
        t += "The platform mapped no dry bed in any month."
    else:
        t += f"The dry bed stayed small in every year, with a yearly mean of at most {f.ha(Yd.dry_mean.max())} ha."
    W.text(t.strip())

    # ----- 5. Year-wise
    W.h1(f"5. Year-wise Description, {wb.years[0]} to {wb.years[-1]}")
    W.text("This chapter gives a short overview of each year. Each year starts with a short description, then gives "
           "a figure showing the water area and three of the water quality indicators, and then a table with a "
           "one-line overview of every month. The full values and ratings for every month are in Annexure A and "
           "Annexure B.")
    overall_mean = Yd.open_mean.mean()
    rec_green = wb.u.green_ha.max()
    rec_weed = wb.u.weed_ha.max()
    for i, y in enumerate(wb.years, 1):
        W.h2(f"5.{i} The year {y}")
        dy = wb.year_rows(y)
        u = dy[dy.usable]
        q = dy[dy.wq]
        s = []
        if not len(u):
            s.append(f"There is no usable image for any month of {y}.")
        else:
            r = Y.loc[y]
            if y == ylo and len(yrs_data) > 2:
                s.append(f"{y} was the weakest year in the record for water area, with an average of "
                         f"{f.ha(r.open_mean)} ha of open water.")
            elif y in ties and len(yrs_data) > 2:
                s.append(f"{y} was {'one of the best years' if len(ties) > 1 else 'the best year'} in the record for "
                         f"water area, with an average of {f.ha(r.open_mean)} ha of open water.")
            else:
                rel = ("close to" if abs(r.open_mean - overall_mean) <= 0.05 * wb.ext else
                       ("above" if r.open_mean > overall_mean else "below"))
                s.append(f"In {y} the average open water was {f.ha(r.open_mean)} ha, {rel} the average of all years "
                         f"({f.ha(overall_mean)} ha).")
            fr = u.iloc[0]
            dry_s = f" and {f.ha(fr.dry_ha)} ha of dry bed" if fr.dry_ha >= 0.01 * wb.ext else ""
            if fr.month == 1:
                s.append(f"The {L} began the year with {f.ha(fr.open_ha)} ha of open water{dry_s}.")
            else:
                s.append(f"The first month with data, {MONF[int(fr.month) - 1]}, had {f.ha(fr.open_ha)} ha of open water{dry_s}.")
            if r.open_min >= 0.85 * wb.ext:
                s.append(f"The {L} stayed close to full through the year: open water never fell below "
                         f"{f.ha(r.open_min)} ha, and the dry bed was at most {f.ha(r.dry_max)} ha.")
            else:
                t = f"Open water fell to its lowest, {f.ha(r.open_min)} ha, in {MONF[int(r.open_min_m) - 1]}"
                if r.open_min < 0.05 * wb.ext:
                    t += f", when the {L} was almost empty"
                if r.dry_max >= 0.02 * wb.ext:
                    t += f", and the dry bed reached {f.ha(r.dry_max)} ha in {MONF[int(r.dry_max_m) - 1]}"
                elif f.ha(r.dry_max) == "0":
                    t += ", and no dry bed was mapped"
                else:
                    t += f", while the dry bed never exceeded {f.ha(r.dry_max)} ha"
                s.append(t + ".")
                after = u[u.month > r.open_min_m]
                if len(after):
                    best = after.loc[after.open_ha.idxmax()]
                    if best.open_ha - r.open_min >= 0.1 * wb.ext:
                        s.append(f"After the monsoon it was back to {f.ha(best.open_ha)} ha in {MONF[int(best.month) - 1]}"
                                 + (", close to its full extent." if best.open_ha >= 0.9 * wb.ext else "."))
            if rec_green > 0.005 * wb.ext and r.green_max == rec_green:
                s.append(f"The algae-covered area reached {f.ha_small(r.green_max)} ha in {MONF[int(r.green_max_m) - 1]}, "
                         f"its highest value in the record.")
            if rec_weed > 0.005 * wb.ext and r.weed_max == rec_weed:
                s.append(f"Weed-covered water reached {f.ha_small(r.weed_max)} ha in {MONF[int(r.weed_max_m) - 1]}, "
                         f"the highest in the record.")
            if len(q) and len(yrs_q) >= 3:
                worst, bestq = [], []
                for b in BANDS:
                    col = Y.loc[yrs_q, b].dropna()
                    if len(col) < 3 or not isnum(Y.loc[y, b]):
                        continue
                    hb = high_bad(b)
                    if Y.loc[y, b] == (col.max() if hb else col.min()):
                        worst.append(LOWER[b].replace("the ", ""))
                    elif Y.loc[y, b] == (col.min() if hb else col.max()):
                        bestq.append(LOWER[b].replace("the ", ""))
                if worst:
                    s.append(f"For water quality, the yearly mean{'s' if len(worst) > 1 else ''} of {lst(worst)} "
                             f"{'were' if len(worst) > 1 else 'was'} the least favourable of all years.")
                if bestq:
                    s.append(f"{'The' if not worst else 'On the other hand, the'} yearly mean{'s' if len(bestq) > 1 else ''} "
                             f"of {lst(bestq)} {'were' if len(bestq) > 1 else 'was'} the most favourable of all years.")
                allpoor = [b for b in BANDS if (q[b + "_r"] == "Poor").all()]
                if allpoor:
                    nm = [LOWER[b].replace("the ", "") for b in allpoor]
                    s.append(f"{cap(lst(nm))} {'were' if len(nm) > 1 or allpoor == ['cyano'] else 'was'} rated Poor in "
                             f"every month with water quality data.")
            elif not len(q):
                s.append(f"There are no water quality values for {y}, because the {L} had too little open water "
                         f"in the months with images.")
        noimg = dy[dy.qc_flag == "no_images"].month.tolist()
        if noimg:
            s.append(f"{month_list(noimg)} {'has' if len(noimg) == 1 else 'have'} no usable image.")
        nq = u[~u.wq].month.tolist()
        if nq and len(q):
            s.append(f"In {month_list(nq)} there was too little open water to measure the water quality.")
        if y == wb.last_year and wb.last_month < 12:
            s.append(f"The record for {y} ends in {MONF[wb.last_month - 1]}.")
        W.text(" ".join(s))
        W.figure(ch.year(y, figno[0] + 1), 5.83,
                 fig_caption(f"Water area, chlorophyll-a, turbidity and cyanobacteria in {y}, month by month"))
        W.table_title(f"Table 5.{i}: Month-wise overview of {y}")
        rows = [["Month", HU("Open"), HU("Green"), HU("Weed"), HU("Dry")]
                + [SU(b) for b in ("chla", "turbidity", "cyano")] + [SU("secchi", unit="depth m.")]]
        for _, r in dy.iterrows():
            ml = MON[int(r.month) - 1] + ("*" if r.qc_flag == "low_coverage" else "")
            if not r.usable:
                rows.append([ml] + ["–"] * 8)
            else:
                rows.append([ml, f.ha(r.open_ha), f.ha_small(r.green_ha), f.ha_small(r.weed_ha), f.ha(r.dry_ha),
                             fq("chla", r.chla), fq("turbidity", r.turbidity), fq("cyano", r.cyano),
                             fq("secchi", r.secchi)])
        W.table([1000, 1000, 1000, 900, 900, 1100, 1000, 1126, 1000], rows)
        W.note("* partly cloudy month; – no usable image or no water quality value.")
        if len(u):
            r = Y.loc[y]
            t = f"Taking the {plural(len(u), 'month')} of {y} together, the average open water was {f.ha(r.open_mean)} ha."
            if len(q):
                av = [f"chlorophyll-a {ft('chla', r.chla)} mg/m³", f"turbidity {ft('turbidity', r.turbidity)} NTU",
                      f"total suspended matter {ft('tsm', r.tsm)} g/m³", f"CDOM {ft('cdom', r.cdom)} mg/L",
                      f"cyanobacteria {ft('cyano', r.cyano)} thousand cells/mL",
                      f"Secchi depth {ft('secchi', r.secchi)} m", f"Trophic State Index {r.tsi:.2f}",
                      f"temperature {ft('wtemp', r.wtemp)} °C"]
                t += f" The yearly averages of the indicators were {lst(av)}."
                if len(q) < len(u):
                    t += f" Water quality values are available for {len(q)} of these months."
                order = ["cyano", "secchi", "turbidity", "tsm", "chla", "cdom", "wtemp"]
                pr = [f"{LOWER[b]} in {int(r[b + '_poor'])}" for b in order]
                pr[0] = f"cyanobacteria were rated Poor in {int(r['cyano_poor'])}"
                t += f" Out of {plural(len(q), 'month')}, {lst(pr)}."
                tsi_c = q.tsi_r.value_counts()
                if tsi_c.get("Moderate", 0) == len(q):
                    t += " The Trophic State Index was Moderate in every month."
                else:
                    parts = [f"{c} in {plural(int(tsi_c.get(c, 0)), 'month')}" for c in ("Good", "Moderate", "Poor")
                             if tsi_c.get(c, 0)]
                    t += f" The Trophic State Index was rated {lst(parts)}."
            W.text(t)

    # ----- 6. Indicators
    W.h1("6. Indicator-wise Analysis of Water Quality")
    W.text(f"This chapter looks at each of the eight indicators over the whole record. For every indicator the text "
           f"gives the range and the average of the {wb.n_wq} monthly values, the number of months in each rating "
           f"class, the way the indicator changes through the calendar year, and the yearly averages. The figure for "
           f"each indicator shows one line for every year, so that the same calendar month can be compared across "
           f"years. The dashed lines are the levels used for the ratings (red for the warning level and green for "
           f"the good level).")
    q = wb.q
    rho = {}
    if wb.n_wq >= 8:
        for b in BANDS:
            rho[b] = spearman(q.open_ha, q[b])
    counts = {}
    for k, b in enumerate(BANDS, 1):
        W.h2(f"6.{k} {LONG[b]}")
        q = wb.q[wb.q[b].notna()]     # some indicators can be missing in a month that has others
        nq = len(q)
        vc = q[b + "_r"].value_counts()
        counts[b] = {c: int(vc.get(c, 0)) for c in ("Good", "Moderate", "Poor")}
        s = [DEFN[b]]
        if nq == 0:
            W.text(" ".join(s) + f" There are no values of this indicator for this {L}.")
            continue
        s.append(rho_text(b, rho.get(b), L))
        imax, imin = q[b].idxmax(), q[b].idxmin()
        if b == "secchi":
            s.append(f"The clearest month was {wb.mlabel(q.loc[imax])}, with {ft(b, q.loc[imax, b])} m, and the least "
                     f"clear was {wb.mlabel(q.loc[imin])}, with {ft(b, q.loc[imin, b])} m.")
            s.append("The Secchi depth given by the platform is calculated from chlorophyll-a, so it moves in the "
                     "opposite direction to chlorophyll-a.")
        else:
            rr = q.loc[imax]
            s.append(f"The highest single value of the record, {ftu(b, rr[b])}, "
                     f"was in {wb.mlabel(rr)}, when the {L} had {f.ha(rr.open_ha)} ha of open water.")
        c = counts[b]
        n = nq
        if c["Poor"] == 0:
            s.append(f"No month was rated Poor.")
        elif c["Poor"] == n:
            s.append(f"Every one of the {n} months was rated Poor.")
        else:
            py = poor_years(wb, b)
            s.append(f"The rating was Poor in {c['Poor']} of the {n} months" + (f", mostly in {lst(py)}." if py else "."))
        if b == "tsi":
            s.append(f"The average of {q.tsi.mean():.1f} means that the {L} is "
                     + ("nutrient-rich through most of the year." if q.tsi.mean() > 50 else "not strongly nutrient-rich on average."))
        if b == "wtemp" and wb.ext < 100:
            s.append(f"Because the MODIS pixel is larger than the {L}, this value partly reflects the surrounding land.")
        W.text(" ".join(x for x in s if x))
        cal = q.groupby("month")[b].mean()
        W.text(f"Over the {nq} months the value ranged from {ftu(b, q.loc[imin, b])} in {wb.mlabel(q.loc[imin])} to "
               f"{ftu(b, q.loc[imax, b])} in {wb.mlabel(q.loc[imax])}. The mean was {ftu(b, q[b].mean())} and the median "
               f"{ftu(b, q[b].median())}. The platform rated {plural(c['Good'], 'month')} Good, "
               f"{plural(c['Moderate'], 'month')} Moderate and {plural(c['Poor'], 'month')} Poor. Averaged over all "
               f"the years, the calendar month with the highest value was {MONF[int(cal.idxmax()) - 1]} "
               f"({ftu(b, cal.max())}) and the month with the lowest was {MONF[int(cal.idxmin()) - 1]} ({ftu(b, cal.min())}).")
        W.figure(ch.indicator(b, figno[0] + 1), 5.83, fig_caption(f"{LONG[b]} by calendar month, one line for each year"))
        yv = Y.loc[yrs_q, b]
        t = (f"By year, the average of {LONGLOW[b]}" + (f" (in {UNIT_TEXT[b]})" if UNIT_TEXT[b] else "")
             + f" was {lst([f'{ft(b, yv[y])} in {y}' for y in yrs_q])}.")
        if len(yrs_q) >= 2:
            hb = high_bad(b)
            good_y = yv.idxmin() if hb else yv.idxmax()
            bad_y = yv.idxmax() if hb else yv.idxmin()
            t += f" The most favourable year was {good_y} and the least favourable was {bad_y}."
        missing = [y for y in wb.years if y not in yrs_q]
        if missing:
            t += f" There are no values for {lst(missing)}."
        W.text(t)
    W.table_title("Table 6: Yearly mean of each indicator")
    rows = [["Year"] + [SU(b) for b in BANDS]]
    for y in wb.years:
        rows.append([str(y)] + [fq(b, Y.loc[y, b]) if b not in ("turbidity", "tsm") else ft(b, Y.loc[y, b])
                                for b in BANDS])
    W.table([760, 980, 980, 980, 980, 1100, 980, 1000, 1266], rows)
    W.figure(ch.yearly_means(Y, figno[0] + 1), 5.83, fig_caption("Yearly mean of each indicator"))
    q = wb.q
    W.h2("6.9 Ratings over the whole record")
    srt = sorted(BANDS, key=lambda b: -counts[b]["Poor"])
    poor = [b for b in srt if counts[b]["Poor"] > 0]
    never = [b for b in BANDS if counts[b]["Poor"] == 0]
    t = f"Figure {figno[0] + 1} counts the ratings given to the eight indicators over the {wb.n_wq} months."
    if poor:
        top = poor[:4]
        parts = [f"{LOWER[b].replace('the ', '')} in {plural(counts[b]['Poor'], 'month')}" for b in top]
        parts[0] = (f"{cap(LOWER[top[0]].replace('the ', ''))} {'were' if top[0] in PLURAL else 'was'} Poor in "
                    f"{plural(counts[top[0]]['Poor'], 'month')}")
        t += f" {lst(parts)}."
        rest = poor[4:]
        if rest:
            t += " " + cap(lst([f"{LOWER[b].replace('the ', '')} was Poor in {plural(counts[b]['Poor'], 'month')}"
                                 for b in rest])) + "."
    if never:
        t += f" {cap(lst([LOWER[b] for b in never]))} {'were' if len(never) > 1 else 'was'} never rated Poor."
    t += " The count of Poor months for each year is given in Annexure C."
    W.text(t)
    W.figure(ch.ratings(counts, wb.n_wq, figno[0] + 1), 5.83,
             fig_caption(f"Number of months in each rating class, {wb.span}"))

    # ----- 7. Area and quality together
    W.h1("7. Water Area and Water Quality Together")
    if rho:
        neg = [b for b in BANDS if b != "secchi" and rho[b] <= -0.4]
        t = (f"The quality of the water in {N} {'is closely tied to' if neg else 'is only loosely tied to'} how much "
             f"water the {L} holds. Figure {figno[0] + 1} plots each of the {wb.n_wq} monthly values of an indicator "
             f"against the open water area of the same month. ")
        if neg:
            t += (f"For {lst([LOWER[b].replace('the ', '') for b in neg])}, the values are high when the {L} is small "
                  f"and low when it is full. The relationship is not a straight line, but it is clear, and the ")
        else:
            t += "None of the indicators rises or falls strongly with the water area. The "
        t += ("Spearman rank correlation (shown as ρ on each panel) measures how closely two series move together "
              "regardless of the exact shape of the relationship.")
        W.text(t)
        W.figure(ch.scatter(rho, figno[0] + 1), 5.83, fig_caption("Open water area and water quality in the same month"))
        hb_b = [b for b in BANDS if b != "secchi" and isnum(rho[b])]
        srt = sorted(hb_b, key=lambda b: rho[b])
        strong = [b for b in srt if rho[b] <= -0.6]
        mid = [b for b in srt if -0.6 < rho[b] <= -0.3]
        weak = [b for b in srt if -0.3 < rho[b] < 0.3]
        pos = [b for b in srt if rho[b] >= 0.3]
        t = []
        if strong:
            t.append(f"The correlations are strongest for {lst([f'{LOWER[b].replace(chr(116)+chr(104)+chr(101)+chr(32), '')} ({rho[b]:.2f})' for b in strong])}.")
        if mid:
            t.append(f"{'Weaker' if strong else 'Moderate'} relationships are seen for "
                     f"{lst([f'{LOWER[b].replace(chr(116)+chr(104)+chr(101)+chr(32), '')} ({rho[b]:.2f})' for b in mid])}.")
        if weak:
            t.append(f"{cap(lst([LOWER[b] for b in weak]))} {'show' if len(weak) > 1 else 'shows'} little relation to "
                     f"the water area ({lst([f'{rho[b]:.2f}' for b in weak])}).")
        if pos:
            t.append(f"{cap(lst([LOWER[b] for b in pos]))} {'are' if len(pos) > 1 else 'is'} higher when there is more "
                     f"water ({lst([f'{rho[b]:.2f}' for b in pos])}).")
        if isnum(rho["secchi"]):
            t.append(f"Secchi depth has a correlation of {rho['secchi']:.2f}"
                     + (", which only means that the water is clearer when there is more of it." if rho["secchi"] > 0.2
                        else "."))
        t.append(f"A negative sign means that the indicator gets worse when the {L} gets smaller. These numbers describe "
                 "how the two series move together over the months. They do not show what causes what, and the seasons "
                 f"affect both of them at the same time: the hot, dry months make the {L} smaller and also warm the "
                 "water and favour algae.")
        W.text(" ".join(t))
    else:
        W.text(f"There are only {wb.n_wq} months with water quality values for {N}, which is too few to measure how "
               f"closely the water quality follows the water area. The monthly values of both are given in Annexure A.")
    yq = [y for y in yrs_q if y in yrs_data]
    if len(yq) >= 3:
        Yq = Y.loc[yq]
        lowy = Yq.open_mean.nsmallest(2).index.tolist()
        highy = Yq.open_mean.nlargest(min(3, len(yq) - 2)).index.tolist()
        def rank_hi(b, y):
            return int((Yq[b] > Yq.loc[y, b]).sum()) + 1
        worse = [b for b in ("chla", "tsi", "cyano", "turbidity") if all(rank_hi(b, y) <= 3 for y in lowy)]
        t = (f"The practical meaning is that a dry season can bring two problems at once: the {L} loses area and the "
             f"water that is left can be of poorer quality. The years in which the {L} held the least water on average "
             f"were {lst(sorted(lowy))}")
        if worse:
            t += (f", and these are also among the years with the highest yearly mean of "
                  f"{lst([LOWER[b].replace('the ', '') for b in worse])}.")
        else:
            t += (", but these were not clearly the years with the poorest water quality, so in this water body other "
                  "factors also matter.")
        better = [b for b in ("chla", "tsi", "cyano", "turbidity")
                  if np.mean([Yq.loc[y, b] for y in highy]) < Yq[b].mean()]
        if highy and better:
            t += (f" The years in which the {L} stayed fullest, {lst(sorted(highy))}, had below-average values of "
                  f"{lst([LOWER[b].replace('the ', '') for b in better])}.")
        W.text(t)

    # ----- 8. Summary
    W.h1("8. Summary and Conclusions")
    win = wb.u[wb.u.month.isin([12, 1, 2])]
    wmean = win.open_ha.mean() if len(win) else wb.u.open_ha.max()
    losses = []
    for y in yrs_data:
        u = wb.u[wb.u.year == y]
        a = u[u.month.isin([1, 2])]
        b_ = u[u.month.isin([3, 4, 5, 6])]
        if len(a) and len(b_):
            losses.append(a.open_ha.max() - b_.open_ha.min())
    t = (f"{N} normally holds about {f.ha(wmean)} ha of open water in winter (December to February), which is "
         f"{wmean / wb.ext * 100:.0f} per cent of its maximum extent of {wb.ext:.1f} ha. ")
    if losses and max(losses) > 0.05 * wb.ext:
        t += (f"During the dry season, from March to June, it loses between about {f.ha(max(min(losses), 0))} and "
              f"{f.ha(max(losses))} ha of that. ")
    else:
        t += "It loses little water during the dry season, from March to June. "
    if mx - mn >= 0.1 * wb.ext:
        t += (f"The yearly cycle is repeated through the record, with the {L} fullest in {month_list(fullest)} and "
              f"smallest in {month_list(smallest)}. ")
    if len(monsoon_missing) >= 3:
        t += (f"The monsoon months are the least well covered by the satellite images, but the months on either side "
              f"show how quickly the {L} refills.")
    W.text(t.strip())
    t = (f"Between the years there are clear differences. {ylo} was the weakest year, with an average of about "
         f"{f.ha(Yd.loc[ylo, 'open_mean'])} ha of open water")
    if Yd.loc[ylo, "open_min"] < 0.05 * wb.ext:
        t += f" and an almost empty {L} in {MONF[int(Yd.loc[ylo, 'open_min_m']) - 1]}"
    t += f". The best {'years were' if len(ties) > 1 else 'year was'} {lst(ties)}, with about {f.ha(Yd.loc[yhi, 'open_mean'])} ha. "
    if len(cmyears) >= 3:
        t += (f"The {CM} water was {lst([f'{f.ha(cmr[y].open_ha)} ha in {y}' for y in cmyears[-3:]])}. ")
    lr = wb.u.iloc[-1]
    same = wb.u[(wb.u.month == lr.month) & (wb.u.year < lr.year)]
    if len(same):
        t += (f"In {wb.mlabel(lr)}, the last month with data, the {L} had about {f.ha(lr.open_ha)} ha of open water, "
              f"against {f.ha(same.open_ha.min())} to {f.ha(same.open_ha.max())} ha in the same month of earlier years.")
    W.text(t.strip())
    if wb.n_wq:
        share = {b: counts[b]["Poor"] / wb.n_wq for b in BANDS}
        many = [b for b in BANDS if share[b] >= 0.4]
        cal_poor = q.assign(np=sum((q[b + "_r"] == "Poor").astype(int) for b in BANDS)).groupby("month").np.mean()
        worst_m = sorted(cal_poor.nlargest(3).index.tolist())
        best_m = sorted(cal_poor.nsmallest(3).index.tolist())
        t = ""
        if many:
            t += (f"The water quality is poor for much of the time. "
                  f"{cap(lst([f'{LOWER[b].replace(chr(116)+chr(104)+chr(101)+chr(32), '')} ({counts[b]['Poor']} of {wb.n_wq} months)' for b in many]))} "
                  f"{'were' if len(many) > 1 or many == ['cyano'] else 'was'} rated Poor in 40 per cent of the months or more. ")
        else:
            t += "No indicator was rated Poor in more than 40 per cent of the months. "
        t += (f"The quality is worst in {month_list(worst_m)} and best in {month_list(best_m)}, judged by the number of "
              f"indicators rated Poor. ")
        yc = Y.loc[yrs_q, "chla"]
        if len(yc) >= 2:
            t += (f"Chlorophyll-a was at its lowest in {yc.idxmin()}, with a yearly mean of {ft('chla', yc.min())} mg/m³, "
                  f"and at its highest in {yc.idxmax()}, with {ft('chla', yc.max())} mg/m³; the highest monthly value of "
                  f"the record, {ft('chla', q.chla.max())} mg/m³, was in {wb.mlabel(q.loc[q.chla.idxmax()])}. ")
        t += (f"The Trophic State Index ranged from {q.tsi.min():.1f} to {q.tsi.max():.1f}"
              + (", which indicates a nutrient-rich water body." if q.tsi.median() > 50 else "."))
        W.text(t.strip())
    worst_txt = month_list(worst_m) if wb.n_wq else "the dry months"
    W.text(f"The monthly values come from satellite images and should be checked with some field sampling, "
           f"particularly for cyanobacteria and for temperature, which describes only the surface"
           + (f" and, for a {L} of this size, is also affected by the land around it" if wb.ext < 100 else "")
           + f". To understand the changes in water from year to year, rainfall, inflow and withdrawal records for the "
           f"{L} should be looked at together with this record. People who use the {L} for fishing, grazing or "
           f"recreation should be careful in {worst_txt}, when the water quality is at its worst.")

    # ----- Annexure A (landscape section)
    W.section_break(landscape_before=False)
    W.h1("Annexure A: Month-wise Water Area and Water Quality")
    W.para(f"Table A1 lists every month from {wb.span} ({wb.n} months). Water area is in hectares. Each water quality "
           f"value is followed by the platform rating: G for Good, M for Moderate and P for Poor, and is also coloured "
           f"green, amber or red. Units: chlorophyll-a mg/m³, turbidity NTU, total suspended matter (TSM) g/m³, CDOM "
           f"mg/L, cyanobacteria 10³ cells/mL, Secchi depth m, temperature °C. Obs. % is the share of the {L} that was "
           f"observed, Images is the number of satellite images used, and Water % is the water share (open and green "
           f"water) of the maximum extent as given by the platform. A month with no usable satellite image is shown "
           f"as No image; a dash in the quality columns of a month with an image means that there was too little "
           f"open water to measure the quality.", jc="both", after=80, line=300)
    a1_name = {"turbidity": "Turbidity", "wtemp": "Temp"}
    rows = [["Month", "Observation", "Imgs", "Obs. %", HU("Open"), HU("Green / algae"), HU("Weed"), HU("Dry bed"),
             "Water %"] + [SU(b, name=a1_name.get(b)) for b in BANDS]]
    for _, r in wb.d.iterrows():
        lab = f"{MON[int(r.month) - 1]} {int(r.year)}"
        if not r.usable:
            rows.append([lab, "No image"] + ["–"] * 15)
            continue
        obs = "No clouds" if r.qc_flag == "ok" else "Partly cloudy"
        rows.append([lab, obs, str(int(r.n_images)), f"{r.observed_frac * 100:.0f}", fAarea(r.open_ha),
                     fAarea(r.green_ha), fAarea(r.weed_ha), fAarea(r.dry_ha), f"{r.water_pct:.0f}"]
                    + [rated(b, r[b]) if r.wq else "–" for b in BANDS])
    W.table([1050, 1250, 520, 560, 760, 700, 700, 760, 660, 980, 980, 980, 980, 1060, 980, 980, 980], rows, annex=True)
    W.para(f"Table A1: Month-wise water area and water quality of {N}, {wb.span}", jc="center", before=40, after=200)
    W.section_break(landscape_before=True)

    # ----- Annexure B
    W.h1("Annexure B: Month-by-Year Tables for Every Parameter")
    W.text("The tables in this annexure show, for every parameter, the value of each calendar month in each year. This "
           "makes it easy to read down a column for the course of a year, or along a row to compare the same month in "
           "different years. A dash means that there was no usable image for that month (or, for the water quality "
           "tables, too little open water to measure the quality), and an asterisk means a partly cloudy month. Units "
           "are given in each table title.")
    ny = len(wb.years)
    first_w = 1100
    yw = (9026 - first_w) // ny
    widths = [first_w] + [yw] * (ny - 1) + [9026 - first_w - yw * (ny - 1)]
    btabs = [("Open water area (ha)", "open_ha", f.ha, False),
             ("Green or algae-covered water (ha)", "green_ha", f.ha_small, False),
             ("Weed-covered water (ha)", "weed_ha", f.ha_small, False),
             ("Dry bed (ha)", "dry_ha", f.ha, False),
             ("Water as a percentage of the maximum extent (open and green water)", "water_pct",
              lambda v: f"{v:.0f}" if isnum(v) else "–", False)]
    btabs += [(f"{LABEL[b] if b != 'cdom' else 'CDOM'} ({UNIT[b]})" if b != "tsi" else LABEL[b], b,
               (lambda bb: (lambda v: fq(bb, v)))(b), True) for b in BANDS]
    for k, (title, col, fmt, is_q) in enumerate(btabs, 1):
        W.table_title(f"Table B{k}: {title}")
        rows = [["Month"] + [str(y) for y in wb.years]]
        for m in range(1, 13):
            row = [MON[m - 1]]
            for y in wb.years:
                r = wb.row(y, m)
                if r is None or not r.usable or (is_q and not r.wq):
                    row.append("–")
                else:
                    row.append(fmt(r[col]) + ("*" if r.qc_flag == "low_coverage" else ""))
            rows.append(row)
        W.table(widths, rows)
        if k == 5:
            W.note("* partly cloudy month. – no usable image.")
        else:
            W.blank()
    W.note("* partly cloudy month. – no usable image or no water quality value.")
    W.page_break()

    # ----- Annexure C
    W.h1("Annexure C: Quality Ratings, Counted by Year")
    W.text("Table C1 gives the number of months in each year in which each indicator was rated Poor. Table C2 gives the "
           "number of months in each rating class over the whole record. The number of months with water quality data "
           "in each year is given in the first column.")
    W.table_title("Table C1: Number of months rated Poor, by year")
    rows = [["Year", "Months"] + [SHORT[b] for b in BANDS]]  # counts of months: no units
    for y in wb.years:
        rows.append([str(y), str(int(Y.loc[y, "nq"]))] + [str(int(Y.loc[y, b + "_poor"])) for b in BANDS])
    W.table([1100, 1000, 900, 900, 900, 900, 1000, 900, 900, 1126], rows)
    W.blank()
    W.table_title(f"Table C2: Number of months in each rating class, {wb.span}")
    rows = [["Indicator", "Good", "Moderate", "Poor", "Months"]]
    for b in BANDS:
        c = counts[b]
        rows.append([LABEL[b] if b != "cdom" else "CDOM", str(c["Good"]), str(c["Moderate"]), str(c["Poor"]),
                     str(sum(c.values()))])
    W.table([3000, 1500, 1500, 1500, 1526], rows)
    W.blank()
    W.table_title("Table C3: Calendar-month averages of open water and key indicators (all years)")
    rows = [["Month", "Years", "Open (ha)", "Dry (ha)"] + [SU(b) for b in ("chla", "turbidity", "cyano", "secchi")]
            + ["°C"]]
    for m in range(1, 13):
        um = wb.u[wb.u.month == m]
        qm = wb.q[wb.q.month == m]
        rows.append([MON[m - 1], str(len(um)), f.ha(um.open_ha.mean()) if len(um) else "–",
                     f.ha(um.dry_ha.mean()) if len(um) else "–"]
                    + [fq(b, qm[b].mean()) if len(qm) else "–" for b in ("chla", "turbidity", "cyano", "secchi", "wtemp")])
    W.table([1000, 700, 1100, 1100, 1100, 1200, 1200, 1100, 526], rows)
    W.page_break()

    # ----- Annexure D
    W.h1("Annexure D: Calendar-month Charts")
    W.text("Figure A1 puts the same month of each year side by side, so that, for example, all the Mays can be "
           "compared. The values behind it are in Table B1 to Table B4.")
    W.figure(ch.calendar_area(), 4.9, f"Figure A1: Water area by calendar month, {wb.years[0]} to {wb.years[-1]}")
    if wb.n_wq:
        cnt = wb.q.groupby("month").size()
        fullness = wb.q.groupby("month").open_ha.mean()
        # share of the possible years (the last year may end before this month) with values
        possible = {m: sum(1 for y in wb.years if wb.row(y, m) is not None) for m in cnt.index}
        best_m = max(cnt.index, key=lambda m: (cnt[m] / possible[m], m == 12, cnt[m], fullness[m]))
        qm = wb.q[wb.q.month == best_m]
        ys = qm.year.tolist()
        BM = MONF[best_m - 1]
        t = (f"As an example of a single calendar month, Figure A2 shows the eight quality indicators for {BM} of each "
             f"year {('from ' + str(ys[0]) + ' to ' + str(ys[-1])) if len(ys) > 1 else 'with data'}. ")
        if len(ys) == len(wb.years) or len(ys) >= len(wb.years) - 1:
            t += f"{BM} has water quality values in {len(ys)} of the {len(wb.years)} years, so it gives a fair comparison between years. "
        else:
            t += f"{BM} is the calendar month with water quality values in the most years ({len(ys)} of {len(wb.years)}). "
        if len(qm) >= 2:
            hi = {b: int(qm.loc[qm[b].idxmax()].year) for b in ("chla", "cyano", "tsi")}
            groups = {}
            for b, y in hi.items():
                groups.setdefault(y, []).append(LABEL[b])
            parts = [f"{lst(v)} {'were' if len(v) > 1 or v == ['Cyanobacteria'] else 'was'} highest in {BM} {y}"
                     for y, v in groups.items()]
            t += cap("; ".join(parts)) + ", while Secchi depth was lowest in " + f"{BM} {int(qm.loc[qm.secchi.idxmin()].year)}."
        W.text(t)
        W.figure(ch.month_quality(best_m), 4.6, f"Figure A2: Water quality in {BM} of each year")
    W.save(out_path)


# ---------------------------------------------------------------- main
def safe(s):
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")


def build_wbs(city="indore"):
    """All water bodies of a city as WB objects, with their report names."""
    feats, stats, cprops = load_city(city)
    city_name = cprops["name"]
    cfg = CITY_SETTINGS.get(city, {})
    curated = curated_names()
    names = osm_names(feats, city)
    for f in feats:  # a real name given by the platform comes before OSM
        p = f["properties"]
        nm = (p.get("name") or "").strip()
        if nm and not re.fullmatch(r"WB-?\d+", nm):
            names[p["wb_no"]] = nm.title() if nm == nm.lower() else nm
    names = split_same_names(names, feats)
    names.update(cfg.get("names", {}))
    for f in feats:
        if f["properties"]["wb_uid"] in curated:
            names[f["properties"]["wb_no"]] = curated[f["properties"]["wb_uid"]]
    locs = localities(feats, city, city_name)
    centre = cfg.get("centre") or (cprops["centroid_lat"], cprops["centroid_lon"], None)
    feats = sorted(feats, key=lambda f: f["properties"]["wb_no"])
    wbs = []
    for feat in feats:
        no = feat["properties"]["wb_no"]
        loc = cfg.get("localities", {}).get(no) or locs.get(feat["properties"]["wb_uid"])
        name = names.get(no)
        if name is None and loc:
            # no name in OSM: identify it by the place it lies in, plus its platform number
            name = f"Water Body near {loc} (WB-{no})"
        wb = WB(feat, stats, name, loc, len(feats), city_name)
        wb.centre = centre
        wb.region = cfg.get("region", "India")
        wb.location_text = cfg.get("locations", {}).get(no)
        wbs.append(wb)
    return wbs, city_name, cprops


def report_file(wb):
    return f"WB-{wb.no:02d}_{safe(wb.name)}_Report.docx"


def out_folder(out_root, city_name):
    d = os.path.join(out_root or os.path.join(ROOT, "reports"), safe(city_name).replace("_", " ").strip() or "city")
    os.makedirs(d, exist_ok=True)
    return d


def build_one(wb, out_dir):
    fname = report_file(wb)
    work = tempfile.mkdtemp(prefix=f"wb{wb.no}_")
    try:
        build(wb, os.path.join(out_dir, fname), work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        plt.close("all")
    return fname


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="indore")
    ap.add_argument("--only", nargs="*", type=int, help="water body numbers (WB-n) to build")
    ap.add_argument("--out", help="output root folder (default reports/); the reports go to <out>/<City>/")
    a = ap.parse_args()
    wbs, city_name, _ = build_wbs(a.city)
    out_dir = out_folder(a.out, city_name)
    for wb in wbs:
        if a.only and wb.no not in a.only:
            continue
        t0 = time.time()
        fname = build_one(wb, out_dir)
        print(f"WB-{wb.no:<3} {wb.name:<35} {wb.ext:7.1f} ha  -> {fname}  ({time.time() - t0:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
