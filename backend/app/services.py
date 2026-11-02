"""Shared helpers: parameters, status, geohash, run log."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from flask import current_app

_BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"

AREA_METRICS = [
    {"key": "wet_frac", "label": "Water fraction", "unit": "0-1", "high_bad": False},
    {"key": "water_ha", "label": "Water area (open + green)", "unit": "ha", "high_bad": False},
    {"key": "open_ha", "label": "Open water area", "unit": "ha", "high_bad": False},
    {"key": "green_ha", "label": "Green / algae water area", "unit": "ha", "high_bad": True},
    {"key": "weed_ha", "label": "Weed-covered area", "unit": "ha", "high_bad": True},
    {"key": "dry_ha", "label": "Dry tank bed area", "unit": "ha", "high_bad": True},
]


@lru_cache(maxsize=4)
def _load_params(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)["parameters"]


def parameters() -> list[dict]:
    return _load_params(str(current_app.config["PARAMETERS_FILE"]))


def param_by_band(band: str) -> dict | None:
    return next((p for p in parameters() if p["band"] == band), None)


def wq_bands() -> list[str]:
    return [p["band"] for p in parameters()]


def status_of(band: str, value) -> str:
    p = param_by_band(band)
    if p is None or value is None:
        return "n/a"
    if p["high_bad"]:
        return "Good" if value <= p["good"] else ("Moderate" if value <= p["warn"] else "Poor")
    return "Good" if value >= p["good"] else ("Moderate" if value >= p["warn"] else "Poor")


def geohash(lat: float, lon: float, precision: int = 9) -> str:
    lat_r, lon_r = [-90.0, 90.0], [-180.0, 180.0]
    bits = [16, 8, 4, 2, 1]
    bit = ch = 0
    even = True
    out = []
    while len(out) < precision:
        rng, val = (lon_r, lon) if even else (lat_r, lat)
        mid = (rng[0] + rng[1]) / 2
        if val > mid:
            ch |= bits[bit]
            rng[0] = mid
        else:
            rng[1] = mid
        even = not even
        if bit < 4:
            bit += 1
        else:
            out.append(_BASE32[ch])
            bit = ch = 0
    return "".join(out)


def read_json_file(path: Path):
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def read_runs(limit: int = 50) -> list[dict]:
    p = current_app.config["DATA_DIR"] / "runs.jsonl"
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8").strip().splitlines()
    out = []
    for ln in reversed(lines[-limit:]):
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out
