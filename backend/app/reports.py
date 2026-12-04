"""Word reports for a whole city, built in the background.

For a city the app builds one report per water body plus one report that compares all of them, with
reports/generate_city.py (the same code that made the Indore reports). Building takes about 5 to 10 s
per water body, so it runs in a separate process, one city at a time, and the web page follows the
progress.

Files (no database):
  REPORTS_DIR/<city_id>/status.json        state, progress and who asked for it
  REPORTS_DIR/<city_id>/log.txt            output of the last run
  REPORTS_DIR/<city_id>/files/<City>/      the .docx files
  REPORTS_DIR/<city_id>/files/<City>_reports.zip
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from app.storage import now_iso

ACTIVE = ("queued", "running")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


class ReportJobs:
    def __init__(self, root: Path, script: Path, python: str, data_dir: Path, cache_dir: Path | None,
                 timeout_s: int):
        self.root = root
        self.script = script
        self.python = python
        self.data_dir = data_dir
        self.cache_dir = cache_dir
        self.timeout_s = timeout_s
        self._lock = threading.Lock()
        self._queue: deque[str] = deque()
        self._running: str | None = None
        self._worker: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None

    # ---------------- files
    def city_dir(self, city_id: str) -> Path:
        return self.root / city_id

    def files_dir(self, city_id: str) -> Path:
        return self.city_dir(city_id) / "files"

    def _status_path(self, city_id: str) -> Path:
        return self.city_dir(city_id) / "status.json"

    def _read(self, city_id: str) -> dict | None:
        p = self._status_path(city_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _update(self, city_id: str, **kw) -> dict:
        st = self._read(city_id) or {"city_id": city_id}
        st.update(kw)
        _write_json(self._status_path(city_id), st)
        return st

    # ---------------- state
    def status(self, city_id: str) -> dict:
        st = self._read(city_id)
        if st is None:
            return {"city_id": city_id, "state": "none"}
        with self._lock:
            known = city_id == self._running or city_id in self._queue
            if st.get("state") in ACTIVE and not known:
                # the server was restarted while this city was waiting or being built
                st = self._update(city_id, state="interrupted", message="The server was restarted during the run. "
                                  "Start it again.", finished_at=now_iso())
            if st.get("state") == "queued" and city_id in self._queue:
                st["queue_position"] = list(self._queue).index(city_id) + 1
        return st

    def files(self, city_id: str) -> tuple[list[dict], Path | None]:
        """The .docx files of the last finished run and the ZIP of all of them."""
        d = self.files_dir(city_id)
        if not d.exists():
            return [], None
        out, zp = [], None
        for p in sorted(d.iterdir()):
            if p.is_dir():
                for f in sorted(p.iterdir()):
                    if f.suffix == ".docx" and not f.name.startswith("~$"):
                        out.append({"name": f.name, "size_bytes": f.stat().st_size,
                                    "kind": "comparison" if f.name.startswith("00_") else "waterbody"})
            elif p.suffix == ".zip":
                zp = p
        return out, zp

    def find_file(self, city_id: str, name: str) -> Path | None:
        d = self.files_dir(city_id)
        if not d.exists():
            return None
        for sub in d.iterdir():
            f = (sub / name) if sub.is_dir() else None
            if f is not None and f.is_file() and f.resolve().parent == sub.resolve():
                return f
        return None

    # ---------------- running
    def start(self, city_id: str, requested_by: str | None, data_version: float) -> dict:
        with self._lock:
            if city_id == self._running or city_id in self._queue:
                raise RuntimeError("The reports of this city are already being built.")
            self._queue.append(city_id)
            pos = len(self._queue) + (1 if self._running else 0)
        self._update(city_id, state="queued", stage="queued", done=0, total=0,
                     message="Waiting for the reports of another city to finish." if pos > 1 else "Starting",
                     requested_by=requested_by, requested_at=now_iso(), started_at=None, finished_at=None,
                     data_version=data_version, failed=[])
        self._ensure_worker()
        return self.status(city_id)

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._loop, name="report-jobs", daemon=True)
                self._worker.start()

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    self._running = None
                    return
                city_id = self._queue.popleft()
                self._running = city_id
            try:
                self._run(city_id)
            except Exception as e:  # never let one city stop the queue
                self._update(city_id, state="failed", message=f"Could not run the report builder: {e}",
                             finished_at=now_iso())

    def _run(self, city_id: str) -> None:
        out = self.files_dir(city_id)
        out.mkdir(parents=True, exist_ok=True)
        for old in out.glob("*.zip"):
            old.unlink(missing_ok=True)
        env = dict(os.environ, UWBA_DATA_DIR=str(self.data_dir), MPLBACKEND="Agg", PYTHONIOENCODING="utf-8",
                   PYTHONUNBUFFERED="1")
        if self.cache_dir:
            env["UWBA_REPORT_CACHE"] = str(self.cache_dir)
        self._update(city_id, state="running", stage="starting", message="Starting", started_at=now_iso())
        log_path = self.city_dir(city_id) / "log.txt"
        t0 = time.time()
        last = {}
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.Popen([self.python, "-u", str(self.script), "--city", city_id, "--out", str(out)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                    cwd=str(self.script.parent), text=True, encoding="utf-8", errors="replace")
            self._proc = proc
            killer = threading.Timer(self.timeout_s, proc.kill)
            killer.start()
            try:
                for line in proc.stdout:
                    log.write(line)
                    if not line.startswith("PROGRESS "):
                        continue
                    try:
                        last = json.loads(line[len("PROGRESS "):])
                    except ValueError:
                        continue
                    if last.get("stage") not in ("done", "failed"):
                        self._update(city_id, state="running", stage=last.get("stage"), done=last.get("done", 0),
                                     total=last.get("total", 0), message=last.get("message", ""))
                code = proc.wait()
            finally:
                killer.cancel()
                self._proc = None
        took = round(time.time() - t0)
        if time.time() - t0 >= self.timeout_s:
            self._update(city_id, state="failed", message=f"Stopped after {took} s (time limit).",
                         finished_at=now_iso(), seconds=took)
        elif last.get("stage") == "done":
            self._update(city_id, state="done", stage="done", done=last.get("done"), total=last.get("total"),
                         message=last.get("message", ""), failed=last.get("failed", []), finished_at=now_iso(),
                         seconds=took, city_name=last.get("city_name"))
        else:
            msg = last.get("message") if last.get("stage") == "failed" else None
            if not msg:
                tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:] or [""]
                msg = f"The report builder stopped with code {code}. {tail[0][:300]}"
            self._update(city_id, state="failed", message=msg, finished_at=now_iso(), seconds=took)
