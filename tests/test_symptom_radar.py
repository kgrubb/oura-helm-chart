"""Tests for Symptom Radar v5."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from oura_collector.symptom_radar import ALGO, Night, score_night

DAY = date(2026, 3, 20)
# baseline sigma: temp 0.148 degC, rr 0.37/min, rhr 1.48 bpm, hrv 7.4 ms
TEMP, RR, RHR, HRV = (-0.1, 0.0, 0.1), (14.5, 14.75, 15.0), (50, 51, 52), (60, 65, 70)


def _history(day: date = DAY, nights: int = 35) -> list[Night]:
    return [
        Night(day=day - timedelta(days=i + 1), temp=TEMP[i % 3], rr=RR[i % 3], rhr=RHR[i % 3], hrv=HRV[i % 3])
        for i in range(nights)
    ]


def _night(temp: float = 0.0, rr: float = 14.75, rhr: float = 51, hrv: float = 65) -> Night:
    return Night(day=DAY, temp=temp, rr=rr, rhr=rhr, hrv=hrv)


@pytest.mark.parametrize(
    ("night", "expected"),
    [
        (_night(), "none"),
        # training or a late drink: RHR up and HRV down with normal temp and breathing
        (_night(rhr=56, hrv=45), "none"),
        (_night(temp=0.4), "none"),
        (_night(temp=0.4, rr=15.6), "minor"),
        (_night(rr=15.6, rhr=56), "minor"),
        (_night(rr=15.6, rhr=56, hrv=45), "minor"),
        (_night(temp=0.4, rr=15.6, rhr=56), "major"),
        (_night(temp=0.6, rr=15.6), "major"),
    ],
)
def test_levels(night: Night, expected: str) -> None:
    result = score_night(night, _history())
    assert result["level"] == expected, result["contributors"]
    assert result["algorithm_version"] == ALGO


def test_insufficient_data() -> None:
    assert score_night(_night(temp=0.6, rr=15.6), _history(nights=5))["level"] == "insufficient_data"


def test_baseline_skips_recent_nights() -> None:
    # sick for the two nights before: they must not raise the baseline and hide today
    sick = [Night(day=DAY - timedelta(days=i), temp=0.6, rr=15.6) for i in (1, 2)]
    assert score_night(_night(temp=0.6, rr=15.6), sick + _history()[2:])["level"] == "major"


def test_contributors_name_the_signals() -> None:
    result = score_night(_night(temp=0.4, rr=15.6), _history())
    assert {c["signal"] for c in result["contributors"]} == {"temp", "rr"}
    assert result["summary_text"] == "Minor Signs"
