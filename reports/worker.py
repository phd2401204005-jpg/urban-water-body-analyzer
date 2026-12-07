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
import re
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


def oidc_token() -> str | None:
    """A token signed by GitHub that proves to the website this is the repository's report workflow."""
    url, tok = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"), os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not tok:
        return None
    req = urllib.request.Request(url + "&audience=uwba-reports", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["value"]


class Progress:
    """Tells the website how each build is going (POST /api/reports/worker/<city>)."""

    def __init__(self):
        self.started: dict[str, str] = {}
        self.sent: dict[str, float] = {}

    def post(self, city: str, state: str, done: int = 0, total: int = 0, message: str = "",
             entry: dict | None = None, force: bool = False) -> None:
        if not force and time.time() - self.sent.get(city, 0) < 8:
            return
        self.sent[city] = time.time()
        body = {"state": state, "done": done, "total": total, "message": message,
                "started_at": self.started.get(city), "entry": entry}
        for attempt in range(3 if force else 1):
            try:
                tok = oidc_token()
                if not tok:
                    return
                req = urllib.request.Request(f"{BACKEND}/api/reports/worker/{city}", data=json.dumps(body).encode(),
                                             method="POST", headers={"Authorization": f"Bearer {tok}",
                                                                     "Content-Type": "application/json",
                                                                     "X-Requested-With": "XMLHttpRequest",
                                                                     "User-Agent": "uwba-report-worker"})
                urllib.request.urlopen(req, timeout=60).read()
                return
            except Exception as e:  # the status is only for the page: never stop a build for it
                print(f"status not sent ({state}): {e}", flush=True)
                time.sleep(5)


def build(cities: list[str], prog: Progress) -> None:
    print(f"building {' '.join(cities)}", flush=True)
    for c in cities:
        prog.started[c] = datetime.now().astimezone().isoformat(timespec="seconds")
        prog.post(c, "running", 0, 0, "Starting", force=True)
    # one city at a time, its reports 4 at a time (a runner has 4 processors)
    for c in cities:
        proc = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "build_all.py"), "--force", "--workers", "1",
                                 "--jobs", "4", "--city", c], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        for line in proc.stdout:
            print(line, end="", flush=True)
            m = re.match(r"\s*\[([\w-]+)\] (\d+)/(\d+) (.*)", line)
            if m and m.group(1) == c:
                prog.post(c, "running", int(m.group(2)), int(m.group(3)), m.group(4).strip())
        proc.wait()
        if not os.path.exists(os.path.join(BUILT, c, "result.json")):
            prog.post(c, "failed", message="The reports could not be built. Please generate them again.", force=True)
            continue
        prog.post(c, "running", 0, 0, "Uploading the reports", force=True)
        subprocess.run([sys.executable, "-u", os.path.join(HERE, "publish_github.py"), c])
        try:  # the city's manifest, written by publish_github.py: the files and their links
            with open(os.path.join(BUILT, c, "manifest.json"), encoding="utf-8") as fh:
                prog.post(c, "done", entry=json.load(fh), force=True)
        except OSError:
            prog.post(c, "failed", message="The reports could not be uploaded. Please generate them again.",
                      force=True)


def get_tiles() -> None:
    """Map tiles saved on the project computer (release reports-tiles), so the maps need no downloads."""
    url = f"https://github.com/{REPO}/releases/download/reports-tiles/tiles.zip"
    dest = os.path.join(HERE, "cache")
    try:
        import zipfile
        path = os.path.join(BUILT, "tiles.zip")
        os.makedirs(BUILT, exist_ok=True)
        urllib.request.urlretrieve(url, path)
        with zipfile.ZipFile(path) as z:
            z.extractall(dest)
        os.remove(path)
        print("map tiles ready", flush=True)
    except Exception as e:
        print(f"no map tiles bundle ({e}); tiles are downloaded as needed", flush=True)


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
    get_tiles()
    prog = Progress()
    if a.cities:
        build(a.cities, prog)
    tries: dict = {}
    last_code_check = time.time()
    while time.time() < end:
        todo = wanted(tries)
        if todo:
            build(todo, prog)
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
