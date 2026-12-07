"""Build every report of one city: one report per water body and the comparison report.

    python reports/generate_city.py --city bhopal --out D:/reports_out

Writes <out>/<City>/*.docx and <out>/<City>_reports.zip. Progress is printed as one JSON object
per line, prefixed with "PROGRESS ", so the web app (backend/app/reports.py) can follow it:

    PROGRESS {"stage": "names", "done": 0, "total": 28, "message": "Finding water body names"}
    PROGRESS {"stage": "waterbody", "done": 3, "total": 28, "message": "WB-3 Limbodi Pond"}
    PROGRESS {"stage": "done", "done": 28, "total": 28, "message": "...", "zip": "...", "folder": "..."}

The exit code is 0 when every report was built. A water body whose report fails is reported and
skipped, so one bad record does not stop the rest of the city.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_reports as mr  # noqa: E402
import make_city_report as mc  # noqa: E402


def progress(stage, done, total, message, **extra):
    print("PROGRESS " + json.dumps({"stage": stage, "done": done, "total": total, "message": message, **extra}),
          flush=True)


_WBS = None  # the water bodies, loaded once in each worker process


def _init_worker(city):
    global _WBS
    _WBS = {wb.no: wb for wb in mr.build_wbs(city)[0]}


def _build_no(no, out_dir):
    wb = _WBS[no]
    try:
        mr.build_one(wb, out_dir)
        return no, None
    except Exception as e:
        traceback.print_exc()
        return no, f"WB-{wb.no}: {e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", required=True)
    ap.add_argument("--out", required=True, help="output root folder")
    ap.add_argument("--jobs", type=int, default=1, help="reports built at the same time")
    a = ap.parse_args()

    t0 = time.time()
    progress("names", 0, 0, "Reading the data and finding water body names")
    wbs, city_name, cprops = mr.build_wbs(a.city)
    if not wbs:
        progress("failed", 0, 0, f"{city_name} has no mapped water bodies, so there is nothing to report.")
        sys.exit(2)
    total = len(wbs) + (1 if len(wbs) >= 2 else 0)
    out_dir = mr.out_folder(a.out, city_name)
    for f in os.listdir(out_dir):          # a fresh set: remove reports of an earlier run
        if f.endswith(".docx"):
            os.remove(os.path.join(out_dir, f))

    failed = []
    done = 0
    if a.jobs > 1 and len(wbs) > 1:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        names = {wb.no: wb.name for wb in wbs}
        progress("waterbody", done, total, f"Building {len(wbs)} water body reports, {a.jobs} at a time")
        with ProcessPoolExecutor(a.jobs, initializer=_init_worker, initargs=(a.city,)) as ex:
            futs = [ex.submit(_build_no, wb.no, out_dir) for wb in wbs]
            for f in as_completed(futs):
                no, err = f.result()
                if err:  # keep going with the other water bodies
                    failed.append(err)
                done += 1
                progress("waterbody", done, total, f"WB-{no} {names[no]}")
    else:
        for wb in wbs:
            progress("waterbody", done, total, f"WB-{wb.no} {wb.name}")
            try:
                mr.build_one(wb, out_dir)
            except Exception as e:  # keep going with the other water bodies
                failed.append(f"WB-{wb.no}: {e}")
                traceback.print_exc()
            done += 1
    if len(wbs) >= 2:
        progress("comparison", done, total, f"Comparison report of all {len(wbs)} water bodies")
        try:
            mc.build_city(a.city, a.out, wbs=wbs)
        except Exception as e:
            failed.append(f"comparison report: {e}")
            traceback.print_exc()
        done += 1

    progress("zip", done, total, "Packing the reports into one ZIP file")
    folder = os.path.basename(out_dir)
    zpath = os.path.join(a.out, f"{mr.safe(city_name)}_reports.zip")
    tmp = zpath + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(os.listdir(out_dir)):
            if f.endswith(".docx"):
                z.write(os.path.join(out_dir, f), f"{folder}/{f}")
    os.replace(tmp, zpath)

    msg = f"{done - len(failed)} of {total} reports built in {time.time() - t0:.0f} s"
    if failed:
        progress("done", done, total, msg + "; failed: " + "; ".join(failed), zip=zpath, folder=out_dir,
                 failed=failed, city_name=city_name)
        sys.exit(1)
    progress("done", done, total, msg, zip=zpath, folder=out_dir, failed=[], city_name=city_name)


if __name__ == "__main__":
    main()
