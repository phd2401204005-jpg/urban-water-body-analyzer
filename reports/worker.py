"""Report worker for GitHub Actions (.github/workflows/city-reports.yml).

Asks the website every 15 seconds for the cities whose reports were requested, builds them
(build_all.py) and uploads them (publish_github.py). Stops after --minutes, or earlier when new code
is pushed to main, so that the workflow can start a fresh worker.

    python reports/worker.py --minutes 340 [city ...]   # cities given are built first
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
BUILT = os.path.join(HERE, "built")
BACKEND = os.environ.get("BACKEND", "https://urban-water-body-analyzer.onrender.com")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
SHA = os.environ.get("GITHUB_SHA", "")


def get(url: str, timeout: float, auth: bool = False):
    h = {"User-Agent": "uwba-report-worker"}
    if auth and TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read())


def ts(s) -> float:
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def wanted(tries: dict) -> list[str]:
    """Requested cities not yet built since their request (and not failed twice)."""
    try:
        reqs = get(BACKEND + "/api/reports/requests", 120)["cities"]
    except Exception as e:
        print(f"could not read the requests: {e}", flush=True)
        return []
    out = []
    for r in reqs:
        c, at = r["city_id"], r["requested_at"]
        if not c.replace("-", "").replace("_", "").isalnum() or tries.get((c, at), 0) >= 2:
            continue
        try:
            m = get(f"https://github.com/{REPO}/releases/download/reports-{c}/manifest.json", 30)
            if ts(m.get("built_at")) >= ts(at):
                continue
        except Exception:
            pass
        tries[(c, at)] = tries.get((c, at), 0) + 1
        out.append(c)
    return out


def build(cities: list[str]) -> None:
    print(f"building {' '.join(cities)}", flush=True)
    subprocess.run([sys.executable, "-u", os.path.join(HERE, "build_all.py"), "--force", "--workers", "4",
                    "--city", *cities])
    built = [c for c in cities if os.path.exists(os.path.join(BUILT, c, "result.json"))]
    if built:
        subprocess.run([sys.executable, "-u", os.path.join(HERE, "publish_github.py"), *built])


def code_changed() -> bool:
    try:
        return bool(SHA) and get(f"https://api.github.com/repos/{REPO}/commits/main", 30, auth=True)["sha"] != SHA
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=340)
    ap.add_argument("cities", nargs="*")
    a = ap.parse_args()
    end = time.time() + a.minutes * 60
    if a.cities:
        build(a.cities)
    tries: dict = {}
    last_code_check = time.time()
    while time.time() < end:
        todo = wanted(tries)
        if todo:
            build(todo)
            continue
        if time.time() - last_code_check > 300:
            last_code_check = time.time()
            if code_changed():
                print("new code on main: stopping so a fresh worker starts", flush=True)
                return
        time.sleep(15)
    print("time is up: a fresh worker takes over", flush=True)


if __name__ == "__main__":
    main()
