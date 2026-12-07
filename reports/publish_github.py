"""Upload the reports built by build_all.py to GitHub Releases and write reports/published/manifest.json.

    reports/.venv/Scripts/python.exe reports/publish_github.py            # every built city
    reports/.venv/Scripts/python.exe reports/publish_github.py agra pune  # some cities

Each city gets its own release, tagged reports-<city_id>, holding its .docx files and its ZIP. A file
already there with the same size is not sent again; a changed one is replaced. Release files are public:
anyone with a link can download them.

The GitHub token comes from GITHUB_TOKEN, or else from the GitHub login git already uses on this computer
(git credential fill). It is never printed or written anywhere. Commit and push
reports/published/manifest.json afterwards: the backend on Render reads it.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import quote

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BUILT = os.path.join(HERE, "built")
MANIFEST = os.path.join(HERE, "published", "manifest.json")
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
API = "https://api.github.com"


def repo_slug() -> str:
    url = subprocess.run(["git", "-C", ROOT, "remote", "get-url", "origin"], capture_output=True, text=True,
                         check=True).stdout.strip()
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?$", url)
    if not m:
        sys.exit(f"origin is not a GitHub repository: {url}")
    return m.group(1)


def token() -> str:
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    # the login git uses to push this repository (git may keep one per repository: credential.usehttppath)
    out = subprocess.run(["git", "-C", ROOT, "credential", "fill"],
                         input=f"protocol=https\nhost=github.com\npath={repo_slug()}.git\n\n",
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.startswith("password="):
            return line[len("password="):]
    sys.exit("No GitHub login found: set GITHUB_TOKEN")


class GitHub:
    def __init__(self, repo: str, tok: str):
        self.repo = repo
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "uwba-report-publisher"})

    def call(self, method, url, **kw):
        timeout = kw.pop("timeout", 120)
        for attempt in range(5):
            r = self.s.request(method, url, timeout=timeout, **kw)
            if r.status_code in (502, 503, 504) or (r.status_code == 403 and "rate limit" in r.text.lower()):
                time.sleep(10 * (attempt + 1))
                continue
            return r
        return r

    def release(self, city: str, title: str) -> dict:
        tag = f"reports-{city}"
        r = self.call("GET", f"{API}/repos/{self.repo}/releases/tags/{tag}")
        if r.status_code == 200:
            return r.json()
        r = self.call("POST", f"{API}/repos/{self.repo}/releases",
                      json={"tag_name": tag, "target_commitish": "main", "name": title, "make_latest": "false",
                            "body": "City reports built with reports/build_all.py. Served through the "
                                    "Urban Water Body Analyzer reports page."})
        r.raise_for_status()
        return r.json()

    def assets(self, rel: dict) -> dict:
        out, page = {}, 1
        while True:
            r = self.call("GET", f"{API}/repos/{self.repo}/releases/{rel['id']}/assets",
                          params={"per_page": 100, "page": page})
            r.raise_for_status()
            items = r.json()
            out.update({a["name"]: a for a in items})
            if len(items) < 100:
                return out
            page += 1

    def upload(self, rel: dict, existing: dict, path: str, name: str, ctype: str,
               force: bool = False) -> tuple[str, bool]:
        size = os.path.getsize(path)
        a = existing.get(name)
        if a and not force and a["size"] == size and a["state"] == "uploaded":
            return a["browser_download_url"], False
        if a:
            self.call("DELETE", f"{API}/repos/{self.repo}/releases/assets/{a['id']}")
        url = f"https://uploads.github.com/repos/{self.repo}/releases/{rel['id']}/assets?name={quote(name)}"
        for attempt in range(4):
            with open(path, "rb") as fh:
                r = self.s.post(url, data=fh, headers={"Content-Type": ctype, "Content-Length": str(size)},
                                timeout=1800)
            if r.status_code == 201:
                return r.json()["browser_download_url"], True
            if r.status_code == 422:  # a half-finished earlier upload holds the name: remove it and retry
                for b in self.assets(rel).values():
                    if b["name"] == name:
                        self.call("DELETE", f"{API}/repos/{self.repo}/releases/assets/{b['id']}")
            time.sleep(10 * (attempt + 1))
        r.raise_for_status()
        raise RuntimeError(f"upload of {name} failed: {r.status_code}")


def main():
    gh = GitHub(repo_slug(), token())
    manifest = {"cities": {}}
    if os.path.exists(MANIFEST):
        with open(MANIFEST, encoding="utf-8") as fh:
            manifest = json.load(fh)
    wanted = sys.argv[1:] or sorted(d for d in os.listdir(BUILT) if os.path.isdir(os.path.join(BUILT, d)))
    sent = 0
    for city in wanted:
        res_path = os.path.join(BUILT, city, "result.json")
        if not os.path.exists(res_path):
            print(f"{city}: not built, skipped", flush=True)
            continue
        with open(res_path, encoding="utf-8") as fh:
            res = json.load(fh)
        rel = gh.release(city, f"Reports: {res.get('city_name') or city}")
        existing = gh.assets(rel)
        folder, zpath = res["folder"], res["zip"]
        files, keep = [], set()
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".docx") or name.startswith("~$"):
                continue
            url, up = gh.upload(rel, existing, os.path.join(folder, name), name, DOCX)
            size = os.path.getsize(os.path.join(folder, name))
            sent += size if up else 0
            keep.add(name)
            files.append({"name": name, "url": url, "size_bytes": size,
                          "kind": "comparison" if name.startswith("00_") else "waterbody"})
        zname = os.path.basename(zpath)
        zurl, up = gh.upload(rel, existing, zpath, zname, "application/zip")
        sent += os.path.getsize(zpath) if up else 0
        keep.add(zname)
        entry = {
            "city_name": res.get("city_name"), "built_at": res["built_at"], "seconds": res["seconds"],
            "total": res.get("total"), "failed": res.get("failed", []), "files": files,
            "zip": {"name": zname, "url": zurl, "size_bytes": os.path.getsize(zpath)},
        }
        # the release's own manifest: the backend reads it to see a new build without a redeploy
        mpath = os.path.join(BUILT, city, "manifest.json")
        with open(mpath, "w", encoding="utf-8") as fh:
            json.dump(entry, fh, indent=1, ensure_ascii=False)
        gh.upload(rel, existing, mpath, "manifest.json", "application/json", force=True)
        keep.add("manifest.json")
        for name, a in existing.items():  # reports of an earlier build that no longer exist
            if name not in keep:
                gh.call("DELETE", f"{API}/repos/{gh.repo}/releases/assets/{a['id']}")
        manifest["cities"][city] = entry
        manifest["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
        with open(MANIFEST, "w", encoding="utf-8") as fh:  # saved after every city, so a stop loses nothing
            json.dump(manifest, fh, indent=1, ensure_ascii=False)
        print(f"{city}: {len(files)} reports + ZIP published", flush=True)
    print(f"Uploaded {sent / 1e9:.2f} GB. {len(manifest['cities'])} cities in {MANIFEST}", flush=True)


if __name__ == "__main__":
    main()
