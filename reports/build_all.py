"""Build the reports of every city on this computer, for publishing (publish_github.py or publish_r2.py).

    reports/.venv/Scripts/python.exe reports/build_all.py                # every city, skip finished ones
    reports/.venv/Scripts/python.exe reports/build_all.py --city agra    # one or more cities
    reports/.venv/Scripts/python.exe reports/build_all.py --force        # rebuild finished ones too
    reports/.venv/Scripts/python.exe reports/build_all.py --workers 8    # cities built at the same time

Each city is built by generate_city.py into reports/built/<city_id>/ and its result is written to
reports/built/<city_id>/result.json. A city with a result.json is skipped next time, so the run can be
stopped and started again. Several cities are built at the same time (largest first), and Windows is kept
from sleeping while the run lasts.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(HERE, "built")
DATA = os.path.join(ROOT, "data", "processed")


def all_cities() -> list[str]:
    with open(os.path.join(DATA, "cities.geojson"), encoding="utf-8") as fh:
        feats = json.load(fh)["features"]
    out = []
    for f in feats:
        c = f["properties"]["city_id"]
        base = os.path.join(DATA, "cities", c)
        if not os.path.exists(os.path.join(base, "water_bodies.geojson")):
            continue
        if not any(os.path.exists(os.path.join(base, n)) for n in ("wb_period_stats.csv", "wb_period_stats.parquet")):
            print(f"{c}: no monthly data (wb_period_stats), nothing to report", flush=True)
            continue
        with open(os.path.join(base, "water_bodies.geojson"), encoding="utf-8") as fh:
            out.append((len(json.load(fh)["features"]), c))
    return [c for _, c in sorted(out, reverse=True)]  # largest first, so the run does not end on one big city


def keep_awake() -> None:
    """Stop Windows from sleeping while this process runs (a sleeping computer paused a city for hours)."""
    if os.name == "nt":
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def build(city: str, jobs: int = 1) -> dict:
    env = {**os.environ, "REPORT_DPI": os.environ.get("REPORT_DPI", "150"),
           # one thread per build: several builds share the processor
           "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    out = os.path.join(OUT, city)
    os.makedirs(out, exist_ok=True)
    t0 = time.time()
    last, log = {}, []
    proc = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "generate_city.py"), "--city", city, "--out", out,
                             "--jobs", str(jobs)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", env=env,
                            errors="replace")
    for line in proc.stdout:
        line = line.rstrip()
        if line.startswith("PROGRESS "):
            last = json.loads(line[len("PROGRESS "):])
            print(f"  [{city}] {last.get('done')}/{last.get('total')} {last.get('message')}", flush=True)
        else:
            log.append(line)
    proc.wait()
    with open(os.path.join(out, "build.log"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(log))
    return {"city_id": city, "exit_code": proc.returncode, "seconds": round(time.time() - t0),
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "done": last.get("done"), "total": last.get("total"),
            "failed": last.get("failed", []), "message": last.get("message"), "city_name": last.get("city_name"),
            "zip": last.get("zip"), "folder": last.get("folder")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", nargs="*", help="city ids (default: every city)")
    ap.add_argument("--force", action="store_true", help="rebuild cities that are already built")
    ap.add_argument("--workers", type=int, default=min(6, max(1, (os.cpu_count() or 2) // 2)),
                    help="cities built at the same time")
    ap.add_argument("--jobs", type=int, default=1, help="reports of one city built at the same time")
    a = ap.parse_args()
    keep_awake()
    cities = a.city or all_cities()
    todo = [c for c in cities if a.force or not os.path.exists(os.path.join(OUT, c, "result.json"))]
    print(f"{len(cities)} cities, {len(cities) - len(todo)} already built, {len(todo)} to build "
          f"with {a.workers} at a time", flush=True)
    t_all = time.time()
    lock, n_done = threading.Lock(), [0]

    def one(city):
        print(f"{city}: building", flush=True)
        res = build(city, a.jobs)
        if res["zip"]:  # a city with no water bodies gives no zip: not recorded, so it is tried again
            with open(os.path.join(OUT, city, "result.json"), "w", encoding="utf-8") as fh:
                json.dump(res, fh, indent=1)
        with lock:
            n_done[0] += 1
            print(f"{n_done[0]}/{len(todo)} {city}: exit {res['exit_code']} in {res['seconds']} s - {res['message']}",
                  flush=True)

    with ThreadPoolExecutor(a.workers) as ex:
        list(ex.map(one, todo))
    print(f"All done in {(time.time() - t_all) / 60:.0f} min", flush=True)


if __name__ == "__main__":
    main()
