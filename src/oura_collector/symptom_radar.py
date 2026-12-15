"""Symptom Radar v5: raw overnight vitals against a personal baseline.

Oura runs the real model on the phone, so no API returns it. This follows the
published method instead (TemPredict, Mason et al. 2022, doi:10.1038/s41598-022-07314-0):
z-score each vital against the member's own recent nights, then flag nights where
several move the wrong way together. Respiratory illness shows up in temperature or
breathing rate, so an RHR/HRV dip on its own (training, alcohol, a late night) is no signs.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

ALGO = "v5"
BASELINE_NIGHTS = 28
GAP_DAYS = 3
MIN_BASELINE = 10
MIN_NIGHTS_14D = 7
Z_FIRE = 2.0
Z_TEMP_MAJOR = 3.0

# signal -> direction that means strain (HRV drops, the rest rise)
_SIGNALS = {"temp": 1, "rr": 1, "rhr": 1, "hrv": -1}
_RESPIRATORY = ("temp", "rr")

_LEVEL_LABEL = {
    "none": "no signs",
    "minor": "Minor Signs",
    "major": "Major signs",
    "insufficient_data": "n/a",
}


@dataclass(frozen=True)
class Night:
    day: date
    temp: float | None = None  # readiness temperature_deviation, degC
    rr: float | None = None  # sleep average_breath
    rhr: float | None = None  # sleep lowest_heart_rate
    hrv: float | None = None  # sleep average_hrv


def _robust(xs: list[float]) -> tuple[float, float]:
    med = statistics.median(xs)
    mad = statistics.median([abs(x - med) for x in xs])
    return med, (1.4826 * mad) if mad > 0 else statistics.pstdev(xs)


def score_night(night: Night, history: list[Night]) -> dict[str, Any]:
    recent = [h for h in history if night.day - timedelta(days=13) <= h.day < night.day]
    base_end = night.day - timedelta(days=GAP_DAYS)
    base = [h for h in history if base_end - timedelta(days=BASELINE_NIGHTS - 1) <= h.day <= base_end]

    fired: list[dict[str, Any]] = []
    for signal, sign in _SIGNALS.items():
        value = getattr(night, signal)
        xs = [getattr(h, signal) for h in base if getattr(h, signal) is not None]
        if value is None or len(xs) < MIN_BASELINE:
            continue
        med, sig = _robust(xs)
        z = sign * (value - med) / sig if sig > 0 else 0.0
        if z >= Z_FIRE:
            fired.append({"signal": signal, "value": value, "baseline": med, "z": round(z, 2)})

    z_of = {c["signal"]: c["z"] for c in fired}
    if len(recent) < MIN_NIGHTS_14D:
        level = "insufficient_data"
    elif len(fired) < 2 or not any(s in z_of for s in _RESPIRATORY):
        level = "none"
    elif ("temp" in z_of and len(fired) >= 3) or z_of.get("temp", 0) >= Z_TEMP_MAJOR:
        level = "major"
    else:
        level = "minor"

    return {
        "day": night.day,
        "level": level,
        "score": round(sum(z_of.values())) if level != "insufficient_data" else 0,
        "n_baseline_nights": len(base),
        "n_signals": len(fired),
        "contributors": fired,
        "summary_text": _LEVEL_LABEL[level],
        "algorithm_version": ALGO,
    }
