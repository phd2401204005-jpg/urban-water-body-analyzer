"""Follow a running build_all.py: publish each city to GitHub Releases as soon as it is built, and push
reports/published/manifest.json every few cities and at the end, so Render serves them.

    reports/.venv/Scripts/python.exe reports/publish_follow.py [--push-every 15]

Stops after build_all.py has written "All done" to reports/built/build_all.log and the last city is published.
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
BUILT = os.path.join(HERE, "built")
LOG = os.path.join(BUILT, "build_all.log")
MANIFEST = os.path.join(HERE, "published", "manifest.json")


def published() -> dict:
    if not os.path.exists(MANIFEST):
        return {}
    with open(MANIFEST, encoding="utf-8") as fh:
        return json.load(fh).get("cities", {})


def pending() -> list[str]:
    pub = published()
    out = []
    for c in sorted(os.listdir(BUILT)):
        rp = os.path.join(BUILT, c, "result.json")
        if os.path.exists(rp):
            with open(rp, encoding="utf-8") as fh:
                built_at = json.load(fh)["built_at"]
            if c not in pub or pub[c].get("built_at") != built_at:
                out.append(c)
    return out


def push(n: int) -> None:
    git = ["git", "-C", ROOT]
    subprocess.run(git + ["add", "reports/published/manifest.json"], check=True)
    if subprocess.run(git + ["diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(git + ["commit", "-q", "-m", f"Publish city reports ({n} cities on GitHub Releases)",
                          "-m", "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"], check=True)
    for attempt in range(3):
        if subprocess.run(git + ["push", "-q", "origin", "main"]).returncode == 0:
            print(f"pushed manifest with {n} cities", flush=True)
            return
        time.sleep(60)
    print("push failed; will try again with the next batch", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push-every", type=int, default=15)
    ap.add_argument("--no-push", action="store_true",
                    help="do not commit the manifest: the backend reads each release's manifest.json itself, "
                         "and every push restarts the server")
    a = ap.parse_args()
    since_push = 0
    while True:
        finished = os.path.exists(LOG) and "All done" in open(LOG, encoding="utf-8", errors="replace").read()
        todo = pending()
        for c in todo:
            r = subprocess.run([sys.executable, os.path.join(HERE, "publish_github.py"), c])
            if r.returncode == 0:
                since_push += 1
            else:
                print(f"{c}: publishing failed, will retry", flush=True)
        if not a.no_push and (since_push >= a.push_every or (finished and since_push)):
            push(len(published()))
            since_push = 0
        if finished and not pending():
            print("All cities published.", flush=True)
            return
        time.sleep(120)


if __name__ == "__main__":
    main()
