"""Build the reports of every city on this computer, for publishing to Cloudflare R2.

    reports/.venv/Scripts/python.exe reports/build_all.py                # every city, skip finished ones
    reports/.venv/Scripts/python.exe reports/build_all.py --city agra    # one or more cities
    reports/.venv/Scripts/python.exe reports/build_all.py --force        # rebuild finished ones too

Each city is built by generate_city.py into reports/built/<city_id>/ and its result is written to
reports/built/<city_id>/result.json. A city with a result.json is skipped next time, so the run can be
stopped and started again. Upload the results with publish_r2.py.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(HERE, "built")
DATA = os.path.join(ROOT, "data", "processed")


def all_cities() -> list[str]:
    with open(os.path.join(DATA, "cities.geojson"), encoding="utf-8") as fh:
        feats = json.load(fh)["features"]
    ids = [f["properties"]["city_id"] for f in feats]
    return [c for c in ids if os.path.exists(os.path.join(DATA, "cities", c, "water_bodies.geojson"))]


def build(city: str) -> dict:
    env = {**os.environ, "REPORT_DPI": os.environ.get("REPORT_DPI", "150")}
    out = os.path.join(OUT, city)
    os.makedirs(out, exist_ok=True)
    t0 = time.time()
    last, log = {}, []
    proc = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "generate_city.py"), "--city", city, "--out", out],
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
    a = ap.parse_args()
    cities = a.city or all_cities()
    t_all = time.time()
    for i, city in enumerate(cities, 1):
        res_path = os.path.join(OUT, city, "result.json")
        if os.path.exists(res_path) and not a.force:
            print(f"{i}/{len(cities)} {city}: already built, skipped", flush=True)
            continue
        print(f"{i}/{len(cities)} {city}: building", flush=True)
        res = build(city)
        if res["zip"]:  # a city with no water bodies gives no zip: not recorded, so it is tried again
            with open(res_path, "w", encoding="utf-8") as fh:
                json.dump(res, fh, indent=1)
        print(f"{i}/{len(cities)} {city}: exit {res['exit_code']} in {res['seconds']} s - {res['message']}", flush=True)
    print(f"All done in {(time.time() - t_all) / 60:.0f} min", flush=True)


if __name__ == "__main__":
    main()
