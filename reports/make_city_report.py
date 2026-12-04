"""One report that compares all the water bodies of a city, in the same format as the
single water body reports (make_reports.py).

    python reports/make_city_report.py                  # Indore
    python reports/make_city_report.py --city bhopal    # any city with at least two water bodies
    python reports/make_city_report.py --out D:/x       # write to D:/x/<City>/

Output: reports/<City>/00_<City>_All_Water_Bodies_Comparison_Report.docx
"""
from __future__ import annotations

import argparse
import math
import os
import shutil
import sys
import tempfile
import time

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from matplotlib.patches import Polygon as MplPolygon, Patch
from PIL import Image
from shapely.geometry import shape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_reports as mr  # noqa: E402
from make_reports import (BANDS, LABEL, LOWER, SHORT, UNIT, MON, MONF, PARAMS, rating, high_bad, ft, fq,  # noqa: E402
                          lst, cap, plural, isnum, Writer, save, C_OPEN, C_GREEN, C_WEED, C_DRY, C_GOOD, C_MOD,
                          C_POOR, YEAR_COLORS, stack, thresholds, area_legend, compass)

MIN_WQ = 24          # water bodies with fewer water quality months are left out of the quality rankings
Q_BANDS = [b for b in BANDS if b != "wtemp"]   # MODIS temperature (1 km) is not comparable between sizes
CHUNK = 30           # rows per chart; cities with more water bodies get charts in several parts


def chunks(seq, size=CHUNK):
    """Split into nearly equal parts of at most `size`."""
    seq = list(seq)
    k = max(1, math.ceil(len(seq) / size))
    step = math.ceil(len(seq) / k)
    return [seq[i:i + step] for i in range(0, len(seq), step)]


def comparison_file(city_name):
    return f"00_{mr.safe(city_name)}_All_Water_Bodies_Comparison_Report.docx"


def short(wb):
    if wb.name.startswith("Water Body near "):
        return "near " + wb.name[len("Water Body near "):].split(" (WB-")[0]
    return wb.name



def h1_new_page(W, s):
    """Heading 1 that starts a new page without a separate break paragraph (avoids blank pages after full tables)."""
    el = W.h1(s)
    ppr = el.find(mr.qn("w:pPr"))
    ppr.insert(1, mr.parse_xml(f'<w:pageBreakBefore {mr.nsdecls("w")}/>'))
    return el

def are(items):
    return "are" if len(items) != 1 else "is"


def nwb(k):
    """'none of them', '1 water body', '5 water bodies'."""
    return plural(k, "water body", "water bodies") if k else "none"


def lab(wb):
    return f"WB-{wb.no} {short(wb)}"


def pct(v, d=0):
    return "–" if not isnum(v) else f"{v:.{d}f}"


# ---------------------------------------------------------------- metrics
def metrics(wbs):
    rows = []
    for wb in wbs:
        u, q = wb.u, wb.q
        yr = u.groupby("year").water_pct.mean()
        early = yr[yr.index <= wb.years[0] + 2].mean()
        late = yr[yr.index >= wb.years[-1] - 2].mean()
        r = dict(no=wb.no, wb=wb, ext=wb.ext, n_use=wb.n_use, n_ok=wb.n_ok, n_low=wb.n_low, n_wq=wb.n_wq,
                 open_mean=u.open_ha.mean(), water_mean=u.water_pct.mean(),
                 open_pct=(u.open_ha / wb.ext * 100).mean(),
                 winter=u[u.month.isin([12, 1, 2])].water_pct.mean(),
                 dry=u[u.month.isin([4, 5, 6])].water_pct.mean(),
                 water_max=u.water_pct.max(), water_min=u.water_pct.min(),
                 n_empty=int((u.water_pct < 10).sum()),
                 cover=((u.green_ha + u.weed_ha) / wb.ext * 100).mean(),
                 drybed=(u.dry_ha / wb.ext * 100).mean(),
                 early=early, late=late, change=late - early,
                 trend=pd.Series(yr.index, dtype=float).corr(pd.Series(yr.values), method="spearman")
                 if len(yr) >= 4 else np.nan,
                 eligible=wb.n_wq >= MIN_WQ)
        for b in BANDS:
            r[b] = q[b].mean() if len(q) else np.nan
            r[b + "_med"] = q[b].median() if len(q) else np.nan
            vc = q[b + "_r"].value_counts()
            for c in ("Good", "Moderate", "Poor"):
                r[f"{b}_{c}"] = int(vc.get(c, 0))
            r[b + "_poorpct"] = vc.get("Poor", 0) / len(q) * 100 if len(q) else np.nan
        r["poor_index"] = np.mean([r[b + "_poorpct"] for b in Q_BANDS]) if len(q) else np.nan
        if len(q) >= 8:
            r["rho_turb"] = q.open_ha.corr(q.turbidity, method="spearman")
            r["rho_cyano"] = q.open_ha.corr(q.cyano, method="spearman")
            r["rho_chla"] = q.open_ha.corr(q.chla, method="spearman")
        else:
            r["rho_turb"] = r["rho_cyano"] = r["rho_chla"] = np.nan
        rows.append(r)
    return pd.DataFrame(rows).set_index("no")


def city_totals(wbs):
    """Sum of the water bodies, month by month (same as city_period_stats)."""
    d = pd.concat([wb.d.assign(no=wb.no) for wb in wbs])
    u = d[d.usable]
    g = u.groupby(["period", "year", "month"])[["open_ha", "green_ha", "weed_ha", "dry_ha", "water_ha"]].sum()
    g = g.reset_index()
    allp = wbs[0].d[["period", "year", "month", "qc_flag"]]
    return allp.merge(g, on=["period", "year", "month"], how="left")


# ---------------------------------------------------------------- maps
def area_map(wbs, bounds, W, H, path, boundary=None, label=True, highlight=None, fs=9):
    minx, miny, maxx, maxy = bounds
    clon, clat = (minx + maxx) / 2, (miny + maxy) / 2
    mlat, mlon = 111320.0, 111320.0 * math.cos(math.radians(clat))
    wm = max((maxx - minx) * mlon, (maxy - miny) * mlat * W / H)
    z = int(math.floor(math.log2(156543.03 * math.cos(math.radians(clat)) * W / wm)))
    z = max(9, min(17, z))
    cx, cy = mr.lonlat_px(clon, clat, z)
    mpp = 156543.03 * math.cos(math.radians(clat)) / 2 ** z
    wpx = wm / mpp
    hpx = wpx * H / W
    x0, y0, x1, y1 = cx - wpx / 2, cy - hpx / 2, cx + wpx / 2, cy + hpx / 2
    tx0, ty0, tx1, ty1 = int(x0 // 256), int(y0 // 256), int(x1 // 256), int(y1 // 256)
    mos = {}
    for layer in ("img", "lbl"):
        im = Image.new("RGBA", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256))
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                im.paste(mr.tile(layer, z, tx, ty), ((tx - tx0) * 256, (ty - ty0) * 256))
        box = (int(x0 - tx0 * 256), int(y0 - ty0 * 256), int(x1 - tx0 * 256), int(y1 - ty0 * 256))
        mos[layer] = im.crop(box).resize((W, H), Image.LANCZOS)
    sx = W / (x1 - x0)

    def px(lo, la):
        a, b = mr.lonlat_px(lo, la, z)
        return (a - x0) * sx, (b - y0) * sx

    fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
    ax = fig.add_axes((0, 0, 1, 1))
    ax.imshow(mos["img"], extent=(0, W, H, 0))
    ax.imshow(mos["lbl"], extent=(0, W, H, 0), alpha=0.8)
    if boundary is not None:
        gs = list(boundary.geoms) if boundary.geom_type == "MultiPolygon" else [boundary]
        for g in gs:
            ax.add_patch(MplPolygon([px(lo, la) for lo, la in g.exterior.coords], closed=True, fill=False,
                                    edgecolor="#ffd400", lw=1.6, ls="--"))
    for wb in wbs:
        gs = list(wb.geom.geoms) if wb.geom.geom_type == "MultiPolygon" else [wb.geom]
        for g in gs:
            pts = [px(lo, la) for lo, la in g.exterior.coords]
            ax.add_patch(MplPolygon(pts, closed=True, facecolor=(0.11, 0.30, 0.85, 0.65), edgecolor="#ff1a1a", lw=1.2))
        cxp, cyp = px(wb.p["centroid_lon"], wb.p["centroid_lat"])
        if not (0 <= cxp <= W and 0 <= cyp <= H):
            continue
        ax.plot(cxp, cyp, "o", ms=4, color="#ff1a1a", mec="white", mew=0.6)
        if label:
            ax.text(cxp + 6, cyp - 6, str(wb.no), fontsize=fs, color="white", weight="bold",
                    bbox=dict(boxstyle="round,pad=0.15", fc=(0.7, 0.05, 0.05, 0.85), ec="none"))
    m_per_out_px = mpp / sx
    target = W * 0.15 * m_per_out_px
    nice = min([200, 500, 1000, 2000, 5000, 10000], key=lambda v: abs(v - target))
    blen = nice / m_per_out_px
    ax.add_patch(plt.Rectangle((12, H - 30), blen, 18, facecolor="white", edgecolor="#555", alpha=0.85))
    ax.text(18, H - 21, f"{nice} m" if nice < 1000 else f"{nice // 1000} km", fontsize=8, va="center")
    ax.text(W - 14, H - 18, "Imagery © Esri, Maxar, Earthstar Geographics", ha="right", va="center", fontsize=9,
            bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="none"))
    if highlight is not None:
        hx0, hy0 = px(highlight[0], highlight[3])
        hx1, hy1 = px(highlight[2], highlight[1])
        ax.add_patch(plt.Rectangle((hx0, hy0), hx1 - hx0, hy1 - hy0, fill=False, edgecolor="white", lw=1.5))
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)
    ax.axis("off")
    fig.savefig(path, dpi=100)
    plt.close(fig)
    return path


def densest_cluster(wbs, radius_km=2.5):
    best = None
    for a in wbs:
        near = [b for b in wbs if compass(a.p["centroid_lat"], a.p["centroid_lon"], b.p["centroid_lat"],
                                          b.p["centroid_lon"])[0] <= radius_km]
        if best is None or len(near) > len(best):
            best = near
    return best


# ---------------------------------------------------------------- charts
class CityCharts:
    def __init__(self, wbs, M, out):
        self.wbs, self.M, self.out = wbs, M, out

    def p(self, n):
        return os.path.join(self.out, n + ".png")

    def city_months(self, T):
        fig, ax = plt.subplots(figsize=(7.2, 3.0))
        x = np.arange(len(T))
        ok = T.open_ha.notna().values
        stack(ax, x[ok], T.open_ha[ok], T.green_ha[ok], T.weed_ha[ok], T.dry_ha[ok], width=0.8)
        ticks = [i for i, r in enumerate(T.itertuples()) if r.month in (1, 7)]
        ax.set_xticks(ticks, [f"{MON[T.month[i] - 1]}\n{T.year[i]}" for i in ticks], fontsize=7)
        ax.set_xlim(-1, len(T))
        ax.set_ylabel("Area (ha), all water bodies")
        area_legend(fig, -0.03, long=True)
        fig.tight_layout(rect=(0, 0.07, 1, 1))
        return save(fig, self.p("c_city_months"))

    @staticmethod
    def h(rows, per=0.17, base=1.0, lo=2.6, hi=8.6):
        return min(hi, max(lo, base + per * rows))

    def share_by_wb(self, M=None, tag=""):
        M = self.M if M is None else M
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(7.2, self.h(len(M), 0.135, 1.0, 3.2)),
                                     gridspec_kw={"width_ratios": [1, 1.3]})
        y = np.arange(len(M))[::-1]
        a1.barh(y, M.ext, color="#94a3b8")
        a1.set_xscale("log")
        a1.set_yticks(y, [f"WB-{n}" for n in M.index], fontsize=7)
        a1.set_title("Maximum extent (ha, log scale)", fontsize=9)
        a1.tick_params(axis="x", labelsize=7)
        a2.barh(y, M.winter, color="#93c5fd", label="Winter (Dec–Feb)")
        a2.barh(y, M.water_mean, height=0.45, color=C_OPEN, label="All months")
        a2.scatter(M.dry, y, color=C_DRY, s=14, zorder=3, label="Dry season (Apr–Jun)")
        a2.set_yticks(y, [])
        a2.set_xlim(0, 100)
        a2.set_title("Water as % of maximum extent (mean)", fontsize=9)
        a2.tick_params(axis="x", labelsize=7)
        fig.legend(*a2.get_legend_handles_labels(), loc="lower center", ncol=3, fontsize=7.5, bbox_to_anchor=(0.6, -0.01))
        fig.tight_layout(rect=(0, 0.05, 1, 1))
        return save(fig, self.p("c_share_by_wb" + tag))

    def heat(self, mat, rows, cols, name, cmap, vmax=100, fmt="{:.0f}", xlabel="", figsize=(7.0, 6.6), vmin=0):
        figsize = (figsize[0], self.h(len(rows), figsize[1] / 27, 0.9, 2.4, 8.2))
        fig, ax = plt.subplots(figsize=figsize)
        a = np.array(mat, float)
        im = ax.imshow(np.ma.masked_invalid(a), cmap=cmap, vmin=vmin, vmax=vmax, aspect="auto")
        for i in range(a.shape[0]):
            for j in range(a.shape[1]):
                v = a[i, j]
                if isnum(v):
                    rel = (v - vmin) / (vmax - vmin) if vmax > vmin else 0
                    ax.text(j, i, fmt.format(v), ha="center", va="center", fontsize=6.5,
                            color="white" if rel > 0.6 else "black")
                else:
                    ax.text(j, i, "–", ha="center", va="center", fontsize=6.5, color="#888")
        ax.set_xticks(range(len(cols)), cols, fontsize=7.5)
        ax.set_yticks(range(len(rows)), rows, fontsize=7)
        ax.xaxis.tick_top()
        for s in ax.spines.values():
            s.set_visible(False)
        cb = fig.colorbar(im, ax=ax, fraction=0.03, pad=0.02)
        cb.ax.tick_params(labelsize=7)
        if xlabel:
            ax.set_xlabel(xlabel, fontsize=8)
        fig.tight_layout()
        return save(fig, self.p(name))

    def change(self, M=None, tag=""):
        M = (self.M if M is None else M).sort_values("change")
        fig, ax = plt.subplots(figsize=(6.6, self.h(len(M), 0.14, 0.8, 2.4)))
        y = np.arange(len(M))
        ax.barh(y, M.change, color=[C_GOOD if v >= 0 else C_POOR for v in M.change])
        ax.axvline(0, color="black", lw=0.8)
        ax.set_yticks(y, [lab(w) for w in M.wb], fontsize=7)
        ax.set_xlabel("Change in mean water share (percentage points)", fontsize=8)
        ax.tick_params(axis="x", labelsize=7)
        fig.tight_layout()
        return save(fig, self.p("c_change" + tag))

    def indicator_bars(self, M=None, tag=""):
        M = self.M if M is None else M
        fig, axs = plt.subplots(2, 4, figsize=(7.2, self.h(len(M), 0.26, 0.6, 3.6, 8.6)))
        y = np.arange(len(M))[::-1]
        for ax, b in zip(axs.flat, BANDS):
            v = M[b].values
            cols = [{"Good": C_GOOD, "Moderate": C_MOD, "Poor": C_POOR}.get(rating(b, x), "#ccc") if isnum(x) else "#ccc"
                    for x in v]
            ax.barh(y, np.nan_to_num(v), color=cols, height=0.7)
            ax.axvline(PARAMS[b]["warn"], color=C_POOR, ls="--", lw=0.7)
            ax.axvline(PARAMS[b]["good"], color=C_GOOD, ls="--", lw=0.7)
            for yy, ok in zip(y, M.eligible):
                if not ok:
                    ax.text(0, yy, "†", fontsize=6, va="center")
            ax.set_yticks(y, [str(n) for n in M.index], fontsize=6)
            ax.tick_params(axis="x", labelsize=6.5)
            ax.set_title(mr.SU(b, flat=True).replace(" (", "\n("), fontsize=8)
            if b in ("tsi", "wtemp") and np.isfinite(v).any():
                ax.set_xlim(np.nanmin(v) * 0.9, max(np.nanmax(v), PARAMS[b]["warn"]) * 1.03)
        fig.text(0.5, -0.005, "Bars: mean of all months with values coloured by the rating of that mean. Rows: water "
                              f"body number. † fewer than {MIN_WQ} months with values.", ha="center", fontsize=7)
        fig.tight_layout()
        return save(fig, self.p("c_indicator_bars" + tag))

    def city_yearly(self, CY):
        fig, axs = plt.subplots(2, 4, figsize=(6.6, 3.7))
        for ax, b in zip(axs.flat, BANDS):
            ax.bar(np.arange(len(CY)), CY[b], 0.68, color=C_OPEN)
            ax.set_xticks(np.arange(len(CY)), [str(y)[2:] for y in CY.index], fontsize=7)
            ax.tick_params(axis="y", labelsize=7)
            if b in ("tsi", "wtemp"):
                lo, hi = CY[b].min(), CY[b].max()
                pad = max((hi - lo) * 0.25, 0.5)
                ax.set_ylim(lo - pad, hi + pad)
            ax.set_title(mr.LU(b, "\n"), fontsize=8.5)
        fig.text(0.5, -0.01, "Yearly mean of the pooled monthly values of all water bodies (x-axis: year, 20xx).",
                 ha="center", fontsize=7.5)
        fig.tight_layout()
        return save(fig, self.p("c_city_yearly"))

    def scatter_area_quality(self):
        M = self.M[self.M.eligible]
        fig, ax = plt.subplots(figsize=(6.4, 3.9))
        s = 20 + 220 * np.sqrt(M.ext / M.ext.max())
        ax.scatter(M.water_mean, M.poor_index, s=s, color=C_OPEN, alpha=0.6, edgecolor="white")
        for n, r in M.iterrows():
            ax.text(r.water_mean + 0.8, r.poor_index + 0.6, str(n), fontsize=7 if len(M) <= 60 else 5)
        ax.set_xlabel("Mean water share of the maximum extent (%)", fontsize=8)
        ax.set_ylabel("Share of indicator-months rated Poor (%)", fontsize=8)
        ax.tick_params(labelsize=7)
        rho = M.water_mean.corr(M.poor_index, method="spearman")
        ax.text(0.98, 0.95, f"ρ={rho:.2f}", transform=ax.transAxes, ha="right", fontsize=8)
        fig.text(0.5, -0.01, "Each circle is one water body (number shown); circle size grows with the maximum extent.",
                 ha="center", fontsize=7.5)
        fig.tight_layout()
        return save(fig, self.p("c_scatter")), rho

    def ranking(self, M=None, tag=""):
        M = (self.M[self.M.eligible] if M is None else M).sort_values("poor_index")
        fig, ax = plt.subplots(figsize=(6.6, self.h(len(M), 0.14, 1.2, 2.8)))
        y = np.arange(len(M))[::-1]
        left = np.zeros(len(M))
        for b, col in zip(Q_BANDS, ["#1d4ed8", "#d97706", "#16a34a", "#b91c1c", "#7c3aed", "#0891b2", "#be185d"]):
            v = M[b + "_poorpct"].values / len(Q_BANDS)
            ax.barh(y, v, left=left, color=col, label=LABEL[b], height=0.7)
            left += v
        ax.set_yticks(y, [lab(w) for w in M.wb], fontsize=7)
        ax.set_xlabel("Poor-rating index (%): mean share of months rated Poor over seven indicators", fontsize=8)
        ax.tick_params(axis="x", labelsize=7)
        fig.legend(*ax.get_legend_handles_labels(), loc="lower center", ncol=4, fontsize=7, bbox_to_anchor=(0.55, -0.02))
        fig.tight_layout(rect=(0, min(0.25, 0.35 / self.h(len(M), 0.14, 1.2, 2.8)), 1, 1))
        return save(fig, self.p("c_ranking" + tag))


# ---------------------------------------------------------------- report
def build(wbs, city_name, cprops, out_path, work):
    M = metrics(wbs)
    ch = CityCharts(wbs, M, work)
    W = Writer(f"Water area and water quality of the water bodies of {city_name}: a comparison")
    wb0 = wbs[0]
    years = wb0.years
    span = wb0.span
    n = len(wbs)
    figno = [0]
    tabno = [0]

    def fc(s):
        figno[0] += 1
        return f"Figure {figno[0]}: {s}"

    def tt(s):
        tabno[0] += 1
        W.table_title(f"Table {tabno[0]}: {s}")
        return tabno[0]

    def figs(paths, width, caption):
        """One figure number for a chart that may come in several parts."""
        figno[0] += 1
        for k, path in enumerate(paths, 1):
            part = f" (part {k} of {len(paths)})" if len(paths) > 1 else ""
            W.figure(path, width, f"Figure {figno[0]}{part}: {caption}")

    def heat_parts(mat, labels, cols, name, cmap, **kw):
        out, i = [], 0
        for k, part in enumerate(chunks(range(len(labels)))):
            out.append(ch.heat([mat[j] for j in part], [labels[j] for j in part], cols, f"{name}_{k}", cmap, **kw))
        return out

    clat, clon, cname = wb0.centre
    nyr = len(years)
    k3 = min(3, max(1, nyr // 2))           # years at each end compared for the change
    e0, e1, l0, l1 = years[0], years[k3 - 1], years[-k3], years[-1]
    K3 = {1: "year", 2: "two years", 3: "three years"}[k3]
    kt = min(3, max(1, n // 2))             # how many water bodies are named as best / worst

    E = M[M.eligible]
    excluded = M[~M.eligible]
    tot_ext = M.ext.sum()
    big = M.ext.idxmax()
    big_share = M.ext.max() / tot_ext * 100
    has_q = int(M.n_wq.sum()) > 0
    A = mr.Fmt(tot_ext).ha                  # hectares: 0 decimals for large totals, 1 or 2 for small ones

    # ----- title + contents
    W.para([(f"WATER AREA AND WATER QUALITY OF THE {n} WATER BODIES OF {city_name.upper()}: A COMPARISON",
             {"b": True})], jc="center", before=2200, after=200)
    W.para(f"A month-by-month satellite assessment, {span}", jc="center", after=120)
    W.para("Data source: Urban Water Body Analyzer", jc="center", after=120)
    W.para("Water, Climate and Sustainability Lab, Indian Institute of Technology Indore", jc="center", after=120)
    W.para(mr.REPORT_MONTH, jc="center", after=120)
    W.page_break()
    W.h1("Contents")
    toc = ["1. Introduction", f"2. The Water Bodies of {city_name}", "3. Data and Methods",
           "4. Water Area Compared", "5. Water Quality Compared", "6. Water Area and Water Quality Together",
           "7. Overall Comparison", "8. Summary and Conclusions",
           "Annexure A: Yearly Water Share of Every Water Body",
           "Annexure B: Yearly Mean of Every Indicator for Every Water Body",
           "Annexure C: Rating Counts for Every Water Body", "Annexure D: The Individual Reports"]
    for t in toc:
        W.para(t, after=60, line=300)
    W.page_break()

    # ----- 1
    W.h1("1. Introduction")
    W.text(f"This report compares the water area and the water quality of the {n} water bodies of {city_name} that are "
           f"mapped on the Urban Water Body Analyzer, from {span}. Each of them also has a separate report of its own, "
           f"in which its record is described month by month and year by year. This report puts the {n} records side "
           f"by side, so that it can be seen which water bodies hold their water well and which dry out, which have the "
           f"poorest water quality, and how the water bodies of the city as a whole have changed over the years. All "
           f"the numbers come from the Urban Water Body Analyzer of the Water, Climate and Sustainability Lab at IIT "
           f"Indore, which works from satellite images and gives a separate set of values for each water body and "
           f"each month.")
    W.text("Chapter 2 introduces the water bodies and Chapter 3 the data. Chapter 4 compares the water area: how much "
           "of each water body is under water in an average month, how much it shrinks in the dry season, and how this "
           "has changed from the first years of the record to the last. Chapter 5 compares the eight water quality "
           "indicators, Chapter 6 puts area and quality together, and Chapter 7 brings the comparison together in one "
           "table. The yearly values of every water body are given in Annexure A and Annexure B.")

    # ----- 2
    W.h1(toc[1])
    nb = (M.ext >= 20).sum()
    ns = (M.ext < 2).sum()
    W.text(f"The {n} water bodies together have a maximum extent of {tot_ext:.1f} ha. "
           + (f"They are very unequal in size. {M.loc[big, 'wb'].name} alone covers {M.ext.max():.1f} ha, which is "
              f"{big_share:.0f} per cent of the total" if big_share >= 30 else
              f"The largest, {M.loc[big, 'wb'].name}, covers {M.ext.max():.1f} ha, which is {big_share:.0f} per cent "
              f"of the total")
           + f", and {nb} water bodies are larger than 20 ha. At the other end, {ns} of them are smaller "
           f"than 2 ha, and the smallest covers only {M.ext.min():.2f} ha. Table {tabno[0] + 1} lists them all, in the "
           f"order of the platform numbers, which run from the largest to the smallest. Figure 1 shows where they lie. "
           f"Names are taken from OpenStreetMap where one is available; the others are named after the locality in "
           f"which they lie, with their platform number in brackets.")
    tt(f"The {n} water bodies of {city_name}")
    rows = [["WB", "Name", mr.HU("Extent"), mr.HU("Perimeter", "km"), "Shape index", "Location", "Distance from centre"]]
    for wb in wbs:
        d, dr = compass(clat, clon, wb.p["centroid_lat"], wb.p["centroid_lon"])
        rows.append([str(wb.no), short(wb), f"{wb.ext:.1f}" if wb.ext >= 1 else f"{wb.ext:.2f}",
                     f"{wb.p['perimeter_m'] / 1000:.2f}", f"{wb.p['shape_index']:.2f}",
                     f"{wb.p['centroid_lat']:.4f} N, {wb.p['centroid_lon']:.4f} E", f"{d:.1f} km {dr}"])
    W.table([500, 2300, 900, 1000, 900, 1926, 1500], rows)
    W.blank()
    allb = [g.bounds for g in (wb.geom for wb in wbs)]
    bx = (min(b[0] for b in allb), min(b[1] for b in allb), max(b[2] for b in allb), max(b[3] for b in allb))
    padx, pady = (bx[2] - bx[0]) * 0.06, (bx[3] - bx[1]) * 0.06
    bx = (bx[0] - padx, bx[1] - pady, bx[2] + padx, bx[3] + pady)
    cl = densest_cluster(wbs)
    zoom = 3 <= len(cl) < n
    cb = [wb.geom.bounds for wb in cl]
    cbx = (min(b[0] for b in cb), min(b[1] for b in cb), max(b[2] for b in cb), max(b[3] for b in cb))
    cpx, cpy = (cbx[2] - cbx[0]) * 0.12 + 0.002, (cbx[3] - cbx[1]) * 0.12 + 0.002
    cbx = (cbx[0] - cpx, cbx[1] - cpy, cbx[2] + cpx, cbx[3] + cpy)
    import json
    with open(os.path.join(mr.DATA_DIR, "cities.geojson"), encoding="utf-8") as fh:
        cg = json.load(fh)
    boundary = shape(next(f["geometry"] for f in cg["features"] if f["properties"]["city_id"] == wb0.p["city_id"]))
    aspect = (bx[3] - bx[1]) * 111.32 / ((bx[2] - bx[0]) * 111.32 * math.cos(math.radians((bx[1] + bx[3]) / 2)))
    Wd = 1000
    Hd = int(min(1400, max(600, Wd * aspect)))
    area_map(wbs, bx, Wd, Hd, ch.p("c_map"), boundary=boundary, highlight=cbx if zoom else None,
             fs=9 if n <= 60 else 7)
    W.figure(ch.p("c_map"), 5.4, fc(f"The {n} water bodies of {city_name} (numbered as on the platform; the yellow dashed "
                                    f"line is the Smart City boundary"
                                    + (f" and the white box is enlarged in Figure {figno[0] + 2})" if zoom else ")")))
    if zoom:
        area_map(cl, cbx, 1000, 640, ch.p("c_map_zoom"), label=True, fs=10)
        W.figure(ch.p("c_map_zoom"), 5.4, fc(f"Enlarged view of the area with the most water bodies "
                                             f"(water bodies {lst(sorted(w.no for w in cl))})"))

    # ----- 3
    W.h1("3. Data and Methods")
    W.h2("3.1 What is compared")
    W.text(f"For every water body and every month the platform divides the mapped area into open water, green or "
           f"algae-covered water, weed-covered water and dry bed, and gives the average of eight water quality "
           f"indicators over the open and green water. The water bodies differ so much in size that their areas "
           f"cannot be compared directly. In this report the water area of each water body is therefore expressed as "
           f"a share of its own maximum extent: the water share is the open and green water of a month as a "
           f"percentage of the maximum extent, as given by the platform. A water body with a share of 100 per cent "
           f"is full, and one with a share close to zero has almost no water that the satellite can see.")
    W.text(f"For the water quality, the mean of all the months with values is used for each indicator, together with "
           f"the share of these months that the platform rated Poor. The levels used for the ratings are those of the "
           f"platform and are given in Table {tabno[0] + 1}. To have one number for the overall water quality, the "
           f"shares of Poor months of seven indicators are averaged into a poor-rating index; a higher index means "
           f"poorer water. Water temperature is left out of the index, because it comes from a 1 km MODIS pixel that "
           f"is larger than most of the water bodies, so for the small ones it mostly reflects the land around them.")
    tt("Indicators, units and the levels used by the platform for rating")
    rows = [["Indicator", "Unit", "Good", "Moderate", "Poor"]]
    for b in BANDS:
        p = PARAMS[b]
        g, wv = mr.trim(f"{p['good']:.1f}"), mr.trim(f"{p['warn']:.1f}")
        if p["high_bad"]:
            rows.append([LABEL[b], UNIT[b], f"{g} or below", f"above {g} to {wv}", f"above {wv}"])
        else:
            rows.append([LABEL[b], UNIT[b], f"{float(g):.1f} and above", f"{float(wv):.1f} to {float(g):.1f}",
                         f"below {float(wv):.1f}"])
    W.table([2300, 1300, 1700, 1850, 1876], rows)
    W.blank()
    W.h2("3.2 Coverage")
    W.text(f"The record runs from {span}, {wb0.n} months. The satellite images are the same for all the water bodies, "
           f"so every water body has {wb0.n_none} months with no usable image, most of them in the monsoon. The "
           f"number of months with water quality values differs much more, because in a month in which a water body "
           f"has little or no open water the quality cannot be measured. Table {tabno[0] + 1} gives the numbers. "
           + (f"{lst([f'Water body {k}' for k in excluded.index]) if len(excluded) <= 8 else f'{len(excluded)} of the water bodies'} "
              f"{'have' if len(excluded) > 1 else 'has'} fewer "
              f"than {MIN_WQ} months with water quality values, so {'they are' if len(excluded) > 1 else 'it is'} "
              f"shown in the water quality tables but left out of the rankings, and marked with † in the tables."
              if len(excluded) else "Every water body has enough months with water quality values to be compared."))
    tt("Months with data and with water quality values")
    rows = [["WB", "Name", "Months in record", "No Cloudy", "Partly cloudy", "Months with No data", "With water quality"]]
    for wb in wbs:
        rows.append([str(wb.no), short(wb), str(wb.n), str(wb.n_ok), str(wb.n_low), str(wb.n_none),
                     f"{wb.n_wq}{'' if wb.n_wq >= MIN_WQ else ' †'}"])
    W.table([500, 2700, 1200, 1000, 1200, 1000, 1426], rows)
    W.note(f"† fewer than {MIN_WQ} months with water quality values; left out of the water quality rankings.")

    # ----- 4
    W.h1("4. Water Area Compared")
    W.h2("4.1 All the water bodies together")
    T = city_totals(wbs)
    T["year"] = T.year.astype(int)
    T["month"] = T.month.astype(int)
    TY = T.dropna(subset=["open_ha"]).groupby("year").agg(n=("open_ha", "size"), open=("open_ha", "mean"),
                                                        green=("green_ha", "mean"), weed=("weed_ha", "mean"),
                                                        dry=("dry_ha", "mean"), water=("water_ha", "mean"),
                                                        mx=("open_ha", "max"), mn=("open_ha", "min"))
    wet_m = int(T.dropna(subset=["open_ha"]).groupby("month").open_ha.mean().idxmax())
    jan = T[(T.month == wet_m) & T.open_ha.notna()].set_index("year").open_ha
    bigwb = M.loc[big, "wb"]
    share1 = bigwb.u.open_ha.mean() / TY.open.mean() * 100
    ylo, yhi = TY.open.idxmin(), TY.open.idxmax()
    W.text(f"Figure {figno[0] + 1} adds up the water of all {n} water bodies for every month with data. "
           + (f"Because {bigwb.name} is so much larger than the others, it makes up about {share1:.0f} per cent of the "
              f"total open water, so the city total follows its pattern closely. " if share1 >= 50 and big_share >= 40 else
              f"The largest, {bigwb.name}, makes up about {share1:.0f} per cent of the total open water. ")
           + f"The total open water averaged "
           f"{A(TY.open.mean())} ha over the record, against a combined maximum extent of {A(tot_ext)} ha. It was "
           f"lowest in {ylo}, with a yearly mean of {A(TY.open.min())} ha, and highest in {yhi}, with "
           f"{A(TY.open.max())} ha. In {MONF[wet_m - 1]}, on average the month with the most water, the total open "
           f"water was {lst([f'{A(v)} ha in {y}' for y, v in jan.items()])}.")
    W.figure(ch.city_months(T), 6.25, fc(f"Water area of all {n} water bodies together, by class, for every month with data"))
    tt("Water area of all the water bodies together, by year (ha, mean of the months with data)")
    rows = [["Year", "Months", mr.HU("Open water"), mr.HU("Green / algae"), mr.HU("Weed"), mr.HU("Dry bed"),
             mr.HU("Highest month"), mr.HU("Lowest month")]]
    for y, r in TY.iterrows():
        rows.append([str(y), str(int(r.n)), A(r.open), mr.Fmt(tot_ext / 10).ha(r.green), mr.Fmt(tot_ext / 10).ha(r.weed),
                     A(r.dry), A(r.mx), A(r.mn)])
    W.table([900, 900, 1200, 1200, 1100, 1100, 1300, 1326], rows)
    W.blank()

    W.h2("4.2 How full each water body is")
    Ms = M.sort_values("water_mean", ascending=False)
    top = Ms.head(kt)
    bot = Ms.tail(kt)
    W.text(f"Table {tabno[0] + 1} and Figure {figno[0] + 1} compare the water bodies by their water share. On average "
           f"over all the months with data, the fullest {are(top)} {lst([f'{lab(r.wb)} ({r.water_mean:.0f} per cent)' for _, r in top.iterrows()])}. "
           f"The emptiest {are(bot)} {lst([f'{lab(r.wb)} ({r.water_mean:.0f} per cent)' for _, r in bot.iterrows()])}. "
           f"In winter, from December to February, {int((M.winter >= 75).sum())} of the {n} water bodies are at least "
           f"three-quarters full on average, while in the dry season, from April to June, "
           + (f"only {int((M.dry >= 75).sum())} {'is' if int((M.dry >= 75).sum()) == 1 else 'are'}. "
              if (M.dry >= 75).sum() else "none is. ")
           + (f"{cap(nwb(int((M.n_empty >= M.n_use / 2).sum())))} had less than 10 per cent of "
              f"{'its' if int((M.n_empty >= M.n_use / 2).sum()) == 1 else 'their'} extent under water in at least half "
              f"of the months with data." if (M.n_empty >= M.n_use / 2).sum() else
              "No water body had less than 10 per cent of its extent under water in half of the months or more."))
    figs([ch.share_by_wb(M.loc[c], f"_{k}") for k, c in enumerate(chunks(M.index))], 6.25,
         "Size of each water body and its mean water share in winter, in the dry season and over all months")
    tt("Water area of each water body")
    rows = [["WB", "Name", mr.HU("Extent"), mr.HU("Mean open water"), mr.HU("Water share, all months", "%"), mr.HU("Winter", "%"),
             mr.HU("Dry season", "%"), "Months below 10%", mr.HU("Algae + weeds", "%")]]
    for k, r in M.iterrows():
        rows.append([str(k), short(r.wb), f"{r.ext:.1f}" if r.ext >= 1 else f"{r.ext:.2f}",
                     r.wb.f.ha(r.open_mean), pct(r.water_mean), pct(r.winter), pct(r.dry), str(r.n_empty),
                     pct(r.cover, 1)])
    W.table([450, 2050, 850, 1000, 1100, 850, 900, 900, 926], rows)
    W.note("Water share: open and green water as a percentage of the maximum extent. Winter: December to February. Dry "
           "season: April to June. Algae + weeds: green and weed-covered water as a percentage of the maximum extent.")
    hi_cover = M.sort_values("cover", ascending=False).head(kt)
    W.text(f"Green, algae-covered water and weeds take up the largest share of {lst([f'{lab(r.wb)} ({r.cover:.1f} per cent)' for _, r in hi_cover.iterrows()])}. "
           f"In these water bodies a good part of the surface is covered for much of the year, which reduces the "
           f"open water that is counted and is itself a sign of nutrient-rich water.")

    W.h2("4.3 The seasons")
    cal = np.array([[wb.u[wb.u.month == m].water_pct.mean() if (wb.u.month == m).any() else np.nan
                     for m in range(1, 13)] for wb in wbs])
    figs(heat_parts(cal, [lab(w) for w in wbs], MON, "c_heat_season", "Blues",
                    xlabel="Mean water share (%) by calendar month"),
         6.3, "Mean water share (%) of each water body in each calendar month")
    okr = [i for i, r in enumerate(cal) if np.isfinite(r).any()]
    peak = [MON[int(np.nanargmax(cal[i]))] for i in okr]
    low = [MON[int(np.nanargmin(cal[i]))] for i in okr]
    rng = np.array([np.nanmax(cal[i]) - np.nanmin(cal[i]) for i in okr])
    miss = wb0.d.groupby("month").qc_flag.apply(lambda x: (x == "no_images").mean())
    miss_m = [MONF[m - 1] for m in miss.index if miss[m] > 0.5]
    from collections import Counter
    pk, lw = Counter(peak).most_common(2), Counter(low).most_common(2)
    W.text(f"Figure {figno[0]} shows the seasonal cycle of each water body. Most of them are fullest in "
           f"{lst([f'{MONF[MON.index(m)]} ({nwb(c)})' for m, c in pk])} and emptiest in "
           f"{lst([f'{MONF[MON.index(m)]} ({c})' for m, c in lw])}. The difference between the fullest and the "
           f"emptiest month is largest in {lst([lab(wbs[okr[i]]) for i in np.argsort(-rng)[:kt]])}, "
           f"which {'lose' if kt > 1 else 'loses'} most of {'their' if kt > 1 else 'its'} water every year, and smallest in "
           f"{lst([lab(wbs[okr[i]]) for i in np.argsort(rng)[:kt]])}."
           + (f" {lst(miss_m)} {'are' if len(miss_m) > 1 else 'is'} missing in most years because of cloud."
              if miss_m else ""))

    W.h2("4.4 Change over the years")
    yr = np.array([[wb.u[wb.u.year == y].water_pct.mean() if (wb.u.year == y).any() else np.nan for y in years]
                   for wb in wbs])
    figs(heat_parts(yr, [lab(w) for w in wbs], [str(y) for y in years], "c_heat_year", "Blues",
                    xlabel="Mean water share (%) by year"), 6.0, "Mean water share (%) of each water body in each year")
    up = M[M.change >= 5].sort_values("change", ascending=False)
    down = M[M.change <= -5].sort_values("change")
    W.text(f"Figure {figno[0]} gives the mean water share of every water body in every year, and Figure {figno[0] + 1} "
           f"the change between the first {K3} of the record ({e0} to {e1}) and the last {K3.split()[0]} "
           f"({l0} to {l1}). {plural(len(down), 'water body', 'water bodies')} lost 5 percentage points "
           f"or more"
           + (f", most of all {lst([f'{lab(r.wb)} ({r.change:+.0f})' for _, r in down.head(4).iterrows()])}" if len(down) else "")
           + f", and {plural(len(up), 'water body', 'water bodies')} gained 5 points or more"
           + (f", most of all {lst([f'{lab(r.wb)} ({r.change:+.0f})' for _, r in up.head(4).iterrows()])}" if len(up) else "")
           + f". The other {n - len(up) - len(down)} changed by less than 5 points. The {years[-1]} values cover only "
             f"the months up to {MONF[wb0.last_month - 1]}, so they are not exactly comparable with full years.")
    Mc = M.dropna(subset=["change"]).sort_values("change")
    if len(Mc):
        figs([ch.change(Mc.loc[c], f"_{k}") for k, c in enumerate(chunks(Mc.index))], 5.83,
             f"Change in mean water share from {e0}–{e1} to {l0}–{l1}")

    # ----- 5
    W.h1("5. Water Quality Compared")
    if not has_q:
        W.text("None of the water bodies has months with water quality values, so the water quality cannot be "
               "compared. This happens when the water bodies are too small or too narrow for the satellite pixels "
               "used for the water quality.")
    Q = E if len(E) else M[M.n_wq > 0]       # water bodies used for the quality comparison
    W.h2("5.1 Mean values")
    W.text(f"Table {tabno[0] + 1} gives the mean of each indicator over all the months with values, for every water "
           f"body, and Figure {figno[0] + 1} shows the same values as bars coloured by their rating. The means hide the "
           f"large changes from month to month that are described in the individual reports, but they show clearly "
           f"which water bodies are generally better or worse.")
    tt("Mean of each indicator over all months with values")
    rows = [["WB", "Name", "Months"] + [mr.SU(b) for b in BANDS]]
    for k, r in M.iterrows():
        rows.append([str(k), short(r.wb), f"{r.n_wq}{'' if r.eligible else ' †'}"]
                    + [mr.rated(b, r[b], fmt=fq) if isnum(r[b]) else "–" for b in BANDS])
    W.table([420, 1800, 700, 760, 760, 760, 760, 860, 760, 760, 686], rows)
    W.note("The letter after each value is the platform rating of the mean (G, M or P). † fewer than "
           f"{MIN_WQ} months with values.")
    figs([ch.indicator_bars(M.loc[c], f"_{k}") for k, c in enumerate(chunks(M.index))], 6.3,
         "Mean of each indicator for every water body")

    W.h2("5.2 Best and worst water bodies for each indicator")
    tt(f"Best and worst water body for each indicator (mean of all months; "
       + (f"water bodies with at least {MIN_WQ} months)" if len(E) else "all water bodies with values)"))
    rows = [["Indicator", "Best", "Value", "Worst", "Value", "Median of all"]]
    ind_txt = []
    for b in BANDS:
        col = Q[b].dropna()
        if col.empty:
            rows.append([mr.LU(b), "–", "–", "–", "–", "–"])
            continue
        hb = high_bad(b)
        bi, wi = (col.idxmin(), col.idxmax()) if hb else (col.idxmax(), col.idxmin())
        rows.append([mr.LU(b), lab(Q.loc[bi, "wb"]), ft(b, col[bi]), lab(Q.loc[wi, "wb"]), ft(b, col[wi]),
                     ft(b, col.median())])
        ind_txt.append((b, bi, wi))
    W.table([2000, 2100, 900, 2100, 900, 1026], rows)
    W.blank()
    worst_count = Counter(w for b, _, w in ind_txt if b != "wtemp")
    best_count = Counter(bb for b, bb, _ in ind_txt if b != "wtemp")
    if len(Q) >= 2 and worst_count:
        W.text(f"{lab(Q.loc[worst_count.most_common(1)[0][0], 'wb'])} has the least favourable mean for "
               f"{worst_count.most_common(1)[0][1]} of the seven indicators other than temperature, and "
               f"{lab(Q.loc[best_count.most_common(1)[0][0], 'wb'])} has the most favourable mean for "
               f"{best_count.most_common(1)[0][1]}. Cyanobacteria were above the warning level on average in "
               f"{int((Q.cyano > PARAMS['cyano']['warn']).sum())} of the {len(Q)} water bodies compared, and the mean "
               f"Trophic State Index was above 50, the usual mark of a nutrient-rich lake, in "
               f"{int((Q.tsi > 50).sum())} of them. The mean chlorophyll-a ranged from {mr.ftu('chla', Q.chla.min())} "
               f"to {mr.ftu('chla', Q.chla.max())} and the mean turbidity from {mr.ftu('turbidity', Q.turbidity.min())} "
               f"to {mr.ftu('turbidity', Q.turbidity.max())}.")

    W.h2("5.3 How often each water body is rated Poor")
    pm = np.array([[r[b + "_poorpct"] for b in BANDS] for _, r in M.iterrows()])
    figs(heat_parts(pm, [lab(w) + ("" if w.n_wq >= MIN_WQ else " †") for w in wbs], [SHORT[b] for b in BANDS],
                    "c_heat_poor", "Reds", xlabel="Share of months rated Poor (%)", figsize=(6.4, 6.6)), 5.9,
         "Share of the months with values in which each indicator was rated Poor (%)")
    sp = {b: Q[b + "_poorpct"].median() if len(Q) else 0.0 for b in BANDS}
    sp = {b: (v if isnum(v) else 0.0) for b, v in sp.items()}
    srt = sorted(BANDS, key=lambda b: -sp[b])
    W.text(f"Figure {figno[0]} shows, for every water body, the share of its months with values in which each indicator "
           f"was rated Poor. Taking the median over the water bodies, the indicators most often rated Poor are "
           f"{lst([f'{LOWER[b].replace(chr(116) + chr(104) + chr(101) + chr(32), '')} ({sp[b]:.0f} per cent of the months)' for b in srt[:3]])}, "
           f"and the least often {lst([f'{LOWER[b].replace(chr(116) + chr(104) + chr(101) + chr(32), '')} ({sp[b]:.0f} per cent)' for b in srt[-2:]])}. "
           f"The full counts of Good, Moderate and Poor months are given in Annexure C.")

    W.h2("5.4 All the water bodies together, year by year")
    C = pd.read_csv(os.path.join(mr.DATA_DIR, "cities", wb0.p["city_id"], "city_period_stats.csv"))
    C = C[C.qc_flag.isin(["ok", "low_coverage"])].rename(columns={f"{b}_mean": b for b in BANDS})
    CY = C.groupby("year")[BANDS].mean()
    W.text(f"The platform also gives, for every month, the average of each indicator over the water of all the water "
           f"bodies together. Because this average is weighted by the water area, it is dominated by the largest "
           f"water bodies{f', above all {bigwb.name}' if share1 >= 40 else ''}. "
           f"Table {tabno[0] + 1} and Figure {figno[0] + 1} give the yearly means. "
           + " ".join(f"{cap(LOWER[b].replace('the ', ''))} was least favourable in "
                      f"{(CY[b].idxmax() if high_bad(b) else CY[b].idxmin())} and most favourable in "
                      f"{(CY[b].idxmin() if high_bad(b) else CY[b].idxmax())}." for b in ("chla", "turbidity", "cyano", "tsi")
                      if CY[b].notna().any()))
    tt("Yearly mean of each indicator, all water bodies together")
    rows = [["Year"] + [mr.SU(b) for b in BANDS]]
    for y, r in CY.iterrows():
        rows.append([str(y)] + [ft(b, r[b]).replace(",", "") if b not in ("cyano",) else f"{r[b]:.0f}" for b in BANDS])
    W.table([760, 980, 980, 980, 980, 1100, 980, 1000, 1266], rows)
    W.note("Mean of the monthly values pooled over the water of all the water bodies.")
    if CY[BANDS].notna().any().any():
        W.figure(ch.city_yearly(CY), 5.83, fc("Yearly mean of each indicator, all water bodies together"))

    # ----- 6
    W.h1("6. Water Area and Water Quality Together")
    if len(E) >= 4:
        fig_sc, rho_wq = ch.scatter_area_quality()
        W.text(f"Figure {figno[0] + 1} plots, for the {len(E)} water bodies with enough water quality data, the mean water "
               f"share against the poor-rating index. The Spearman rank correlation between the two is {rho_wq:.2f}. "
               + ("Water bodies that hold more water tend to have better water quality."
                  if rho_wq <= -0.3 else
                  ("Water bodies that hold more water tend to have poorer water quality, so size and fullness alone do "
                   "not protect a water body." if rho_wq >= 0.3 else
                   "There is no clear relation between how full a water body is and how good its water is, so local "
                   "conditions, such as the inflow of sewage or runoff, matter more than the amount of water.")))
        W.figure(fig_sc, 5.6, fc("Mean water share and poor-rating index of each water body"))
    else:
        W.text(f"Only {plural(len(E), 'water body', 'water bodies')} {'has' if len(E) == 1 else 'have'} at least "
               f"{MIN_WQ} months of water quality values, too few to compare water share and water quality across "
               f"the water bodies.")
    R = Q.dropna(subset=["rho_turb"])
    neg_t = int((R.rho_turb <= -0.3).sum())
    neg_c = int((R.rho_cyano <= -0.3).sum())
    if len(R):
        W.text(f"Within each water body, the months with less water tend to be the months with poorer water. Turbidity "
               f"rises when the water area falls (a Spearman correlation of -0.3 or stronger) in {neg_t} of the {len(R)} "
               f"water bodies, and cyanobacteria in {neg_c}. The correlation for each water body is given in Table "
               f"{tabno[0] + 1}. The link is strongest in "
               f"{lst([f'{lab(r.wb)} ({r.rho_turb:.2f})' for _, r in R.sort_values('rho_turb').head(kt).iterrows()])} for "
               f"turbidity. These numbers describe how the series move together; they do not show what causes what, and "
               f"the hot, dry months both shrink the water bodies and favour algae.")
    else:
        W.text(f"Table {tabno[0] + 1} gives, for each water body with enough months, the correlation between the open "
               f"water area and three indicators.")
    tt("Spearman correlation between open water area and three indicators, month by month")
    rows = [["WB", "Name", "Months", "Chlorophyll-a", "Turbidity", "Cyanobacteria"]]
    for k, r in M.iterrows():
        rows.append([str(k), short(r.wb), f"{r.n_wq}{'' if r.eligible else ' †'}", pct(r.rho_chla, 2),
                     pct(r.rho_turb, 2), pct(r.rho_cyano, 2)])
    W.table([600, 2900, 1100, 1500, 1400, 1526], rows)
    W.note("A negative value means that the indicator is higher (worse) when the water body holds less water.")

    # ----- 7
    W.h1("7. Overall Comparison")
    Er = E.sort_values("poor_index")
    ke = min(3, max(1, len(Er) // 2))
    if len(Er) >= 2:
        figs([ch.ranking(Er.loc[c], f"_{k}") for k, c in enumerate(chunks(Er.index))], 5.83,
             "Poor-rating index of each water body, split by indicator")
        W.text(f"Figure {figno[0]} ranks the {len(E)} water bodies with enough data by their poor-rating index. The best "
               f"water quality is found in {lst([f'{lab(r.wb)} ({r.poor_index:.0f})' for _, r in Er.head(ke).iterrows()])}, "
               f"and the poorest in {lst([f'{lab(r.wb)} ({r.poor_index:.0f})' for _, r in Er.tail(ke).iloc[::-1].iterrows()])}. "
               f"Table {tabno[0] + 1} brings the main measures of area and quality together. The remark column picks "
               f"out what stands out for each water body.")
    else:
        W.text(f"Table {tabno[0] + 1} brings the main measures of area and quality together. The remark column picks "
               f"out what stands out for each water body. A quality rank is given only to water bodies with at least "
               f"{MIN_WQ} months of water quality values.")
    rk = {k: i + 1 for i, k in enumerate(Er.index)}

    def remark(k, r):
        out = []
        if r.water_mean >= 70:
            out.append("holds water well")
        elif r.n_empty >= r.n_use / 2:
            out.append("little water most months")
        if r.dry < 25 and r.winter >= 50:
            out.append("dries out in summer")
        if r.change <= -10:
            out.append("water share falling")
        elif r.change >= 10:
            out.append("water share rising")
        if r.cover >= 15:
            out.append("much algae / weeds")
        if r.eligible and len(E) >= 2 and rk[k] <= ke:
            out.append("best quality")
        elif r.eligible and len(E) >= 2 and rk[k] > len(E) - ke:
            out.append("poorest quality")
        if not r.eligible:
            out.append("too few quality months")
        return "; ".join(out) or "–"

    tt("Overall comparison of the water bodies")
    rows = [["WB", "Name", mr.HU("Extent"), mr.HU("Water share", "%"), mr.HU("Change", "points"), mr.HU("Poor index", "%"), "Quality rank", "Remark"]]
    for k, r in M.iterrows():
        rows.append([str(k), short(r.wb), f"{r.ext:.1f}" if r.ext >= 1 else f"{r.ext:.2f}", pct(r.water_mean),
                     f"{r.change:+.0f}" if isnum(r.change) else "–", pct(r.poor_index) if r.eligible else "–",
                     str(rk.get(k, "–")), remark(k, r)])
    W.table([420, 1900, 800, 900, 900, 900, 800, 2406], rows)
    W.note(f"Water share: mean over all months with data. Change: from {e0}–{e1} to {l0}–{l1}. "
           f"Poor index: mean share of months rated Poor over seven indicators (temperature excluded). Quality rank: 1 = "
           f"best, among the {len(E)} water bodies with at least {MIN_WQ} months of water quality values.")

    # ----- 8
    W.h1("8. Summary and Conclusions")
    W.text(f"The {n} water bodies of {city_name} mapped on the platform cover {A(tot_ext)} ha at their largest"
           + (f", but {bigwb.name} alone accounts for {big_share:.0f} per cent of this" if big_share >= 30 else
              f"; the largest, {bigwb.name}, accounts for {big_share:.0f} per cent of this")
           + f". {ns} of them are smaller than 2 ha. Taken together they held an average of {A(TY.open.mean())} ha of "
           f"open water over the record, with the lowest yearly mean in {ylo} ({A(TY.open.min())} ha) and the highest in "
           f"{yhi} ({A(TY.open.max())} ha).")
    W.text(f"The water bodies differ widely in how well they hold their water. {lst([lab(r.wb) for _, r in top.iterrows()])} "
           f"are the fullest, with mean water shares of {lst([f'{r.water_mean:.0f}' for _, r in top.iterrows()])} per "
           f"cent, while {lst([lab(r.wb) for _, r in bot.iterrows()])} "
           f"{'have' if len(bot) > 1 else 'has'} the least, with "
           f"{lst([f'{r.water_mean:.0f}' for _, r in bot.iterrows()])} per cent. Most of them shrink in the dry season, and "
           f"{int((M.dry < 25).sum())} have less than a quarter of their extent under water from April to June. Between "
           f"the first and the last three years of the record, {len(down)} water bodies lost 5 percentage points or "
           f"more of water share and {len(up)} gained as much.")
    if len(Er) >= 2:
        npoor = int((Q.poor_index >= 40).sum())
        W.text(f"{'The water quality is poor in most of the water bodies for much of the year. ' if npoor > len(Q) / 2 else ''}"
               f"Cyanobacteria are above the "
               f"warning level on average in {int((E.cyano > PARAMS['cyano']['warn']).sum())} of the {len(E)} water bodies "
               f"with enough data, and the mean Trophic State Index indicates nutrient-rich water in "
               f"{int((E.tsi > 50).sum())}. The best overall water quality is found in "
               f"{lst([lab(r.wb) for _, r in Er.head(ke).iterrows()])}, and the poorest in "
               f"{lst([lab(r.wb) for _, r in Er.tail(ke).iloc[::-1].iterrows()])}."
               + (" Within each water body the quality is usually worst when the water is lowest."
                  if len(R) and neg_t >= len(R) / 2 else ""))
    elif has_q:
        W.text(f"Too few water bodies have at least {MIN_WQ} months of water quality values to rank them; the means "
               f"of the indicators are given in Table 6 and in Annexure B.")
    W.text("The values come from satellite images and are indicative. For the smallest water bodies, which cover only a "
           "few satellite pixels, they are the least certain, and the temperature in particular reflects the land "
           "around them. Field sampling, above all of cyanobacteria, would show how far the satellite values can be "
           "relied on. The water bodies that are falling in water share, those that dry out every summer and those "
           "with the poorest quality are the first candidates for a closer look at rainfall, inflow, withdrawal and "
           "sources of pollution.")

    # ----- Annexures
    h1_new_page(W, "Annexure A: Yearly Water Share of Every Water Body")
    W.text("Table A1 gives the mean water share (open and green water as a percentage of the maximum extent) of every "
           "water body in every year, and Table A2 the mean open water area in hectares. A dash means that there was no "
           f"month with data in that year. The values for {years[-1]} cover the months up to {MONF[wb0.last_month - 1]}.")
    ny = len(years)
    yw = (9026 - 450 - 2200) // ny
    widths = [450, 2200] + [yw] * (ny - 1) + [9026 - 450 - 2200 - yw * (ny - 1)]
    W.table_title("Table A1: Mean water share by year (%)")
    rows = [["WB", "Name"] + [str(y) for y in years]]
    for i, wb in enumerate(wbs):
        rows.append([str(wb.no), short(wb)] + [pct(v) for v in yr[i]])
    W.table(widths, rows)
    W.blank()
    W.table_title("Table A2: Mean open water area by year (ha)")
    rows = [["WB", "Name"] + [str(y) for y in years]]
    for wb in wbs:
        rows.append([str(wb.no), short(wb)] + [wb.f.ha(wb.u[wb.u.year == y].open_ha.mean()) if (wb.u.year == y).any()
                                               else "–" for y in years])
    W.table(widths, rows)
    h1_new_page(W, "Annexure B: Yearly Mean of Every Indicator for Every Water Body")
    W.text("The tables in this annexure give, for every indicator, the mean of the months with values in each year, for "
           "every water body. A dash means that there were no water quality values in that year. † marks water bodies "
           f"with fewer than {MIN_WQ} months with values over the whole record.")
    for k, b in enumerate(BANDS, 1):
        W.table_title(f"Table B{k}: {LABEL[b]}" + (f" ({UNIT[b]})" if b != "tsi" else ""))
        rows = [["WB", "Name"] + [str(y) for y in years]]
        for wb in wbs:
            vals = []
            for y in years:
                q = wb.q[wb.q.year == y]
                vals.append(fq(b, q[b].mean()) if len(q) else "–")
            rows.append([str(wb.no), short(wb) + ("" if wb.n_wq >= MIN_WQ else " †")] + vals)
        W.table(widths, rows)
        if k < len(BANDS):
            W.blank()
    h1_new_page(W, "Annexure C: Rating Counts for Every Water Body")
    W.text("Table C1 gives, for every water body and indicator, the number of months rated Good, Moderate and Poor, "
           "written as Good / Moderate / Poor.")
    W.table_title(f"Table C1: Number of months rated Good / Moderate / Poor, {span}")
    rows = [["WB", "Months"] + [SHORT[b] for b in BANDS]]
    for k, r in M.iterrows():
        rows.append([str(k), str(r.n_wq)] + [f"{r[b + '_Good']}/{r[b + '_Moderate']}/{r[b + '_Poor']}" for b in BANDS])
    W.table([500, 750] + [972] * 7 + [9026 - 1250 - 972 * 7], rows)
    h1_new_page(W, "Annexure D: The Individual Reports")
    W.text("Each water body has its own report, with the month-by-month values, the year-by-year description and the "
           "charts for every indicator. The reports are in the same folder as this one.")
    W.table_title("Table D1: Individual reports")
    rows = [["WB", "Name", "File"]]
    for wb in wbs:
        rows.append([str(wb.no), wb.name, mr.report_file(wb)])
    W.table([450, 2900, 5676], rows)
    W.save(out_path)


def build_city(city, out_root=None, wbs=None):
    """Build the comparison report of one city. Returns the file path, or None if the city has fewer than two
    water bodies (nothing to compare)."""
    if wbs is None:
        wbs, city_name, cprops = mr.build_wbs(city)
    else:
        city_name, cprops = wbs[0].city, None
    if len(wbs) < 2:
        return None
    out_dir = mr.out_folder(out_root, city_name)
    out = os.path.join(out_dir, comparison_file(city_name))
    work = tempfile.mkdtemp(prefix="city_")
    try:
        build(wbs, city_name, cprops, out, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        plt.close("all")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="indore")
    ap.add_argument("--out", help="output root folder (default reports/); the report goes to <out>/<City>/")
    a = ap.parse_args()
    t0 = time.time()
    out = build_city(a.city, a.out)
    if out is None:
        print("Fewer than two water bodies: no comparison report.")
    else:
        print(f"{out}  ({time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
