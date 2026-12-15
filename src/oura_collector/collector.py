#!/usr/bin/env python3
"""Sync Oura Ring API v2 into PostgreSQL. Set BACKFILL=1 + START_DATE for history."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg import Connection
from psycopg.types.json import Jsonb

from oura_collector.symptom_radar import ALGO, Night, score_night

log = logging.getLogger("oura")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

API = "https://api.ouraring.com/v2/usercollection"
TOKEN_PATH = Path(os.environ.get("OURA_TOKEN_PATH", "/token/oauth_token.json"))
SCHEMA_PATH = Path(__file__).resolve().with_name("schema.sql")
RECENT_DAYS = int(os.environ.get("OURA_RECENT_DAYS", "14"))
HR_CHUNK_DAYS = int(os.environ.get("OURA_HR_CHUNK_DAYS", "7"))
PAGE_SLEEP = float(os.environ.get("OURA_PAGE_SLEEP", "0.25"))
BACKFILL = os.environ.get("BACKFILL", "0") == "1"
START_DATE = os.environ.get("START_DATE", "2015-01-01")
STAGE = {"1": "deep", "2": "light", "3": "rem", "4": "awake"}

Token = dict[str, Any]
RowValues = Callable[[dict[str, Any]], tuple[Any, ...]]


def load_schema() -> str:
    return SCHEMA_PATH.read_text()


SLEEP_COLS = (
    "day, bedtime_start, bedtime_end, average_breath, average_heart_rate, average_hrv, "
    "awake_time, deep_sleep_duration, light_sleep_duration, rem_sleep_duration, "
    "total_sleep_duration, efficiency, latency, lowest_heart_rate, restless_periods, type, raw"
)


def db() -> Connection:
    return psycopg.connect(
        host=os.environ.get("PGHOST", "postgres"),
        port=int(os.environ.get("PGPORT", "5432")),
        dbname=os.environ.get("PGDATABASE", "oura"),
        user=os.environ.get("PGUSER", "oura"),
        password=os.environ["PGPASSWORD"],
    )


def load_token() -> Token:
    if not TOKEN_PATH.exists():
        raise RuntimeError(f"no OAuth token at {TOKEN_PATH}. Authorize the Oura app first (see README)")
    return json.loads(TOKEN_PATH.read_text())


def save_token(tok: Token) -> None:
    # Write then rename, so a job killed mid-write can't leave a truncated token behind.
    tmp = TOKEN_PATH.with_name(TOKEN_PATH.name + ".tmp")
    tmp.write_text(json.dumps(tok, indent=2))
    os.replace(tmp, TOKEN_PATH)


def refresh_token(tok: Token) -> Token:
    # Oura refresh tokens are single-use. Lock so a backfill Job and the CronJob can't both spend
    # the same one, and reuse the other job's token if it refreshed while we waited.
    with open(TOKEN_PATH.with_name(TOKEN_PATH.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = load_token()
        if current.get("refresh_token") != tok.get("refresh_token"):
            log.info("using oauth token refreshed by another job")
            return current
        return _refresh(tok)


def _refresh(tok: Token) -> Token:
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": os.environ["OURA_CLIENT_ID"],
            "client_secret": os.environ["OURA_CLIENT_SECRET"],
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.ouraring.com/oauth/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode())
    tok = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", tok.get("refresh_token")),
        "expires_at": (datetime.now(UTC) + timedelta(seconds=int(data["expires_in"]))).isoformat(),
    }
    save_token(tok)
    log.info("refreshed oauth token")
    return tok


def api_get(tok: dict, path: str, params: dict) -> tuple[dict | None, dict, int]:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{API}/{path}?{qs}" if qs else f"{API}/{path}"

    def do(access: str):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode()), 200
        except urllib.error.HTTPError as e:
            return {"error": e.read().decode()[:500]}, e.code

    data, code = do(tok["access_token"])
    if code == 401:
        tok = refresh_token(tok)
        data, code = do(tok["access_token"])
    if code == 429:
        time.sleep(5)
        data, code = do(tok["access_token"])
    return (None, tok, code) if code >= 400 else (data, tok, code)


def fetch_all(tok: dict, path: str, params: dict) -> tuple[list, dict, int]:
    items, next_token, code = [], None, 200
    while True:
        p = dict(params)
        if next_token:
            p["next_token"] = next_token
        data, tok, code = api_get(tok, path, p)
        if data is None:
            return items, tok, code
        items.extend(data.get("data") or [])
        next_token = data.get("next_token")
        if not next_token:
            return items, tok, code
        time.sleep(PAGE_SLEEP)


def parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def watermark(conn, resource: str) -> datetime | None:
    with conn.cursor() as cur:
        cur.execute("SELECT high_watermark FROM sync_state WHERE resource = %s", (resource,))
        row = cur.fetchone()
        return row[0] if row else None


def set_watermark(conn, resource: str, ts: datetime) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO sync_state (resource, high_watermark, updated_at) VALUES (%s,%s,now())
               ON CONFLICT (resource) DO UPDATE
               SET high_watermark=EXCLUDED.high_watermark, updated_at=now()""",
            (resource, ts),
        )
    conn.commit()


def range_start(conn, resource: str) -> date:
    if BACKFILL:
        hist = date.fromisoformat(START_DATE)
    else:
        wm = watermark(conn, resource)
        hist = (wm.date() - timedelta(days=1)) if wm else date.fromisoformat(START_DATE)
    return min(hist, date.today() - timedelta(days=RECENT_DAYS))


def jdump(v):
    if v is None or isinstance(v, str):
        return v
    return json.dumps(v)


def upsert_personal(conn, tok: dict) -> dict:
    data, tok, code = api_get(tok, "personal_info", {})
    if not data or code >= 400:
        log.warning("personal_info skipped code=%s", code)
        return tok
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO personal_info (id, email, age, weight, height, biological_sex, raw, updated_at)
               VALUES (1,%s,%s,%s,%s,%s,%s,now())
               ON CONFLICT (id) DO UPDATE SET
                 email=EXCLUDED.email, age=EXCLUDED.age, weight=EXCLUDED.weight,
                 height=EXCLUDED.height, biological_sex=EXCLUDED.biological_sex,
                 raw=EXCLUDED.raw, updated_at=now()""",
            (
                data.get("email"),
                data.get("age"),
                data.get("weight"),
                data.get("height"),
                data.get("biological_sex"),
                Jsonb(data),
            ),
        )
    conn.commit()
    return tok


def upsert_daily(conn, table: str, rows: list, cols: list[str], values, key: str = "day") -> int:
    col_sql = ", ".join(["id", "day", *cols, "raw", "updated_at"])
    ph = ", ".join(["%s"] * (3 + len(cols))) + ", now()"
    upd = ", ".join([f"{c}=EXCLUDED.{c}" for c in ("id", *cols, "raw")]) + ", updated_at=now()"
    sql = f"INSERT INTO {table} ({col_sql}) VALUES ({ph}) ON CONFLICT ({key}) DO UPDATE SET {upd}"
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(sql, values(r))
    conn.commit()
    return len(rows)


def sync_daily(conn, tok, name: str, cols: list[str], values, table: str | None = None, key: str = "day") -> dict:
    table = table or name
    start, today = range_start(conn, name), date.today()
    rows, tok, code = fetch_all(tok, name, {"start_date": start.isoformat(), "end_date": today.isoformat()})
    if code in (401, 403):
        log.warning("%s unavailable code=%s", name, code)
        return tok
    if code >= 400:
        log.error("%s failed code=%s", name, code)
        return tok
    n = upsert_daily(conn, table, rows, cols, values, key)
    set_watermark(conn, name, datetime.now(UTC))
    log.info("%s upserted=%s range=%s..%s", name, n, start, today)
    return tok


def expand_stages(sleep_id: str, start: datetime | None, phase: str | None) -> list[tuple]:
    if not start or not phase:
        return []
    out, i = [], 0
    while i < len(phase):
        j = i + 1
        while j < len(phase) and phase[j] == phase[i]:
            j += 1
        out.append(
            (
                sleep_id,
                start + timedelta(minutes=5 * i),
                start + timedelta(minutes=5 * j),
                STAGE.get(phase[i], phase[i]),
            )
        )
        i = j
    return out


def sync_sleep(conn, tok) -> dict:
    start, today = range_start(conn, "sleep"), date.today()
    rows, tok, code = fetch_all(tok, "sleep", {"start_date": start.isoformat(), "end_date": today.isoformat()})
    if code >= 400:
        log.warning("sleep skipped code=%s", code)
        return tok
    sets = ", ".join(f"{c}=EXCLUDED.{c}" for c in SLEEP_COLS.split(", "))
    sql = f"""INSERT INTO sleep_period (id, {SLEEP_COLS}, updated_at)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
              ON CONFLICT (id) DO UPDATE SET {sets}, updated_at=now()"""
    with conn.cursor() as cur:
        for r in rows:
            sid, bs, be = r["id"], parse_ts(r.get("bedtime_start")), parse_ts(r.get("bedtime_end"))
            cur.execute(
                sql,
                (
                    sid,
                    r.get("day"),
                    bs,
                    be,
                    r.get("average_breath"),
                    r.get("average_heart_rate"),
                    r.get("average_hrv"),
                    r.get("awake_time"),
                    r.get("deep_sleep_duration"),
                    r.get("light_sleep_duration"),
                    r.get("rem_sleep_duration"),
                    r.get("total_sleep_duration"),
                    r.get("efficiency"),
                    r.get("latency"),
                    r.get("lowest_heart_rate"),
                    r.get("restless_periods"),
                    r.get("type"),
                    Jsonb(r),
                ),
            )
            cur.execute("DELETE FROM sleep_stage WHERE sleep_id = %s", (sid,))
            for st in expand_stages(sid, bs, r.get("sleep_phase_5_min")):
                cur.execute("INSERT INTO sleep_stage (sleep_id, start_ts, end_ts, stage) VALUES (%s,%s,%s,%s)", st)
    conn.commit()
    set_watermark(conn, "sleep", datetime.now(UTC))
    log.info("sleep upserted=%s range=%s..%s", len(rows), start, today)
    return tok


def sync_workout(conn, tok) -> dict:
    start, today = range_start(conn, "workout"), date.today()
    rows, tok, code = fetch_all(tok, "workout", {"start_date": start.isoformat(), "end_date": today.isoformat()})
    if code in (401, 403):
        log.warning("workout unavailable code=%s", code)
        return tok
    if code >= 400:
        log.error("workout failed code=%s", code)
        return tok
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(
                """INSERT INTO workout (
                     id, day, activity, calories, distance, intensity, label,
                     start_datetime, end_datetime, raw, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                   ON CONFLICT (id) DO UPDATE SET
                     day=EXCLUDED.day, activity=EXCLUDED.activity, calories=EXCLUDED.calories,
                     distance=EXCLUDED.distance, intensity=EXCLUDED.intensity, label=EXCLUDED.label,
                     start_datetime=EXCLUDED.start_datetime, end_datetime=EXCLUDED.end_datetime,
                     raw=EXCLUDED.raw, updated_at=now()""",
                (
                    r["id"],
                    r.get("day"),
                    r.get("activity"),
                    r.get("calories"),
                    r.get("distance"),
                    r.get("intensity"),
                    r.get("label"),
                    parse_ts(r.get("start_datetime")),
                    parse_ts(r.get("end_datetime")),
                    Jsonb(r),
                ),
            )
    conn.commit()
    set_watermark(conn, "workout", datetime.now(UTC))
    log.info("workout upserted=%s range=%s..%s", len(rows), start, today)
    return tok


def sync_heartrate(conn, tok) -> dict:
    end = datetime.now(UTC)
    if BACKFILL:
        cur = datetime.fromisoformat(START_DATE).replace(tzinfo=UTC)
    else:
        wm = watermark(conn, "heartrate")
        recent = end - timedelta(days=RECENT_DAYS)
        cur = min(wm - timedelta(days=1), recent) if wm else datetime.fromisoformat(START_DATE).replace(tzinfo=UTC)
    total = 0
    while cur < end:
        chunk_end = min(cur + timedelta(days=HR_CHUNK_DAYS), end)
        rows, tok, code = fetch_all(
            tok,
            "heartrate",
            {"start_datetime": cur.isoformat(), "end_datetime": chunk_end.isoformat()},
        )
        if code in (401, 403):
            log.warning("heartrate unavailable code=%s", code)
            return tok
        if code < 400:
            with conn.cursor() as c:
                for r in rows:
                    ts = parse_ts(r.get("timestamp"))
                    if not ts or r.get("bpm") is None:
                        continue
                    c.execute(
                        """INSERT INTO heartrate (ts, bpm, source) VALUES (%s,%s,%s)
                           ON CONFLICT (ts) DO UPDATE SET bpm=EXCLUDED.bpm, source=EXCLUDED.source""",
                        (ts, int(r["bpm"]), r.get("source")),
                    )
                    total += 1
            conn.commit()
            log.info("heartrate chunk %s..%s rows=%s", cur.date(), chunk_end.date(), len(rows))
        else:
            log.error("heartrate chunk failed %s..%s code=%s", cur, chunk_end, code)
        cur = chunk_end
        time.sleep(PAGE_SLEEP)
    set_watermark(conn, "heartrate", end)
    log.info("heartrate total upserted=%s", total)
    return tok


def _pick_sleep(rows: list) -> tuple | None:
    pool = [r for r in rows if r[1] == "long_sleep"] or rows
    return max(pool, key=lambda r: r[5] or 0) if pool else None


def _as_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except TypeError, ValueError:
        return None


def compute_symptom_radar(conn, from_day: date | None = None) -> int:
    """Score one row per night from the main sleep's vitals and readiness temperature."""
    start = from_day or (date.today() - timedelta(days=RECENT_DAYS))
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM symptom_radar_daily WHERE algorithm_version <> %s LIMIT 1", (ALGO,))
        if cur.fetchone():
            start = date.min  # rows from an older model: rescore the whole history
        cur.execute(
            """SELECT day, type, lowest_heart_rate, average_hrv, average_breath,
                      total_sleep_duration
               FROM sleep_period WHERE day IS NOT NULL ORDER BY day"""
        )
        by_day: dict[date, list] = {}
        for row in cur.fetchall():
            by_day.setdefault(row[0], []).append(row)
        cur.execute("SELECT day, temperature_deviation FROM daily_readiness")
        temps: dict[date, Any] = dict(cur.fetchall())

    nights = []
    for d in sorted(set(temps) | set(by_day)):
        pick = _pick_sleep(by_day.get(d, []))
        if temps.get(d) is None and pick is None:
            continue
        nights.append(
            Night(
                day=d,
                temp=_as_float(temps.get(d)),
                rr=_as_float(pick[4]) if pick else None,
                rhr=_as_float(pick[2]) if pick else None,
                hrv=_as_float(pick[3]) if pick else None,
            )
        )

    n = 0
    with conn.cursor() as cur:
        for i, night in enumerate(nights):
            if night.day < start:
                continue
            r = score_night(night, nights[:i])
            cur.execute(
                """INSERT INTO symptom_radar_daily (
                     day, level, score, n_baseline_nights, n_signals, contributors,
                     summary_text, algorithm_version, computed_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now())
                   ON CONFLICT (day) DO UPDATE SET
                     level=EXCLUDED.level, score=EXCLUDED.score,
                     n_baseline_nights=EXCLUDED.n_baseline_nights, n_signals=EXCLUDED.n_signals,
                     contributors=EXCLUDED.contributors, summary_text=EXCLUDED.summary_text,
                     algorithm_version=EXCLUDED.algorithm_version, computed_at=now()""",
                (
                    r["day"],
                    r["level"],
                    r["score"],
                    r["n_baseline_nights"],
                    r["n_signals"],
                    Jsonb(r["contributors"]),
                    r["summary_text"],
                    r["algorithm_version"],
                ),
            )
            n += 1
    conn.commit()
    log.info("symptom_radar upserted=%s from=%s", n, start)
    return n


def activity_row(r: dict) -> tuple:
    return (
        r["id"],
        r.get("day"),
        r.get("score"),
        r.get("steps"),
        r.get("active_calories"),
        r.get("total_calories"),
        r.get("sedentary_time"),
        r.get("low_activity_time"),
        r.get("medium_activity_time"),
        r.get("high_activity_time"),
        r.get("target_calories"),
        r.get("target_meters"),
        r.get("meters_to_target"),
        Jsonb(r),
    )


def main() -> None:
    log.info("start BACKFILL=%s START_DATE=%s", BACKFILL, START_DATE)
    tok = load_token()
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(load_schema())
        conn.commit()
        tok = upsert_personal(conn, tok)
        tok = sync_daily(
            conn,
            tok,
            "daily_activity",
            [
                "score",
                "steps",
                "active_calories",
                "total_calories",
                "sedentary_time",
                "low_activity_time",
                "medium_activity_time",
                "high_activity_time",
                "target_calories",
                "target_meters",
                "meters_to_target",
            ],
            activity_row,
        )
        tok = sync_daily(
            conn,
            tok,
            "daily_readiness",
            ["score", "temperature_deviation", "temperature_trend_deviation", "contributors"],
            lambda r: (
                r["id"],
                r.get("day"),
                r.get("score"),
                r.get("temperature_deviation"),
                r.get("temperature_trend_deviation"),
                Jsonb(r.get("contributors") or {}),
                Jsonb(r),
            ),
        )
        tok = sync_daily(
            conn,
            tok,
            "daily_sleep",
            ["score", "contributors"],
            lambda r: (r["id"], r.get("day"), r.get("score"), Jsonb(r.get("contributors") or {}), Jsonb(r)),
        )
        tok = sync_daily(
            conn,
            tok,
            "daily_spo2",
            ["spo2_percentage_average", "breathing_disturbance_index"],
            lambda r: (
                r["id"],
                r.get("day"),
                (r.get("spo2_percentage") or {}).get("average"),
                r.get("breathing_disturbance_index"),
                Jsonb(r),
            ),
        )
        tok = sync_daily(
            conn,
            tok,
            "daily_stress",
            ["stress_high", "recovery_high", "day_summary"],
            lambda r: (
                r["id"],
                r.get("day"),
                r.get("stress_high"),
                r.get("recovery_high"),
                r.get("day_summary"),
                Jsonb(r),
            ),
        )
        tok = sync_daily(
            conn,
            tok,
            "daily_resilience",
            ["level", "contributors"],
            lambda r: (r["id"], r.get("day"), r.get("level"), Jsonb(r.get("contributors") or {}), Jsonb(r)),
        )
        tok = sync_daily(
            conn,
            tok,
            "daily_cardiovascular_age",
            ["vascular_age"],
            lambda r: (r.get("id") or r.get("day"), r.get("day"), r.get("vascular_age"), Jsonb(r)),
        )
        tok = sync_daily(
            conn,
            tok,
            "vO2_max",
            ["vo2_max"],
            lambda r: (r["id"], r.get("day"), r.get("vo2_max"), Jsonb(r)),
            table="vo2_max",
        )
        tok = sync_daily(
            conn,
            tok,
            "sleep_time",
            ["recommendation", "status", "optimal_bedtime"],
            lambda r: (
                r["id"],
                r.get("day"),
                jdump(r.get("recommendation")),
                r.get("status"),
                jdump(r.get("optimal_bedtime")),
                Jsonb(r),
            ),
        )
        # Illness tags and rest mode: the labels Oura trained Symptom Radar on.
        tok = sync_daily(
            conn,
            tok,
            "enhanced_tag",
            ["tag_type_code", "end_day", "start_time", "end_time", "comment", "custom_name"],
            lambda r: (
                r["id"],
                r.get("start_day"),
                r.get("tag_type_code"),
                r.get("end_day"),
                r.get("start_time"),
                r.get("end_time"),
                r.get("comment"),
                r.get("custom_name"),
                Jsonb(r),
            ),
            key="id",
        )
        tok = sync_daily(
            conn,
            tok,
            "rest_mode_period",
            ["end_day", "start_time", "end_time"],
            lambda r: (r["id"], r.get("start_day"), r.get("end_day"), r.get("start_time"), r.get("end_time"), Jsonb(r)),
            key="id",
        )
        tok = sync_sleep(conn, tok)
        tok = sync_workout(conn, tok)
        sync_heartrate(conn, tok)
        radar_from = date.fromisoformat(START_DATE) if BACKFILL else date.today() - timedelta(days=120)
        compute_symptom_radar(conn, radar_from)
    log.info("done")


if __name__ == "__main__":
    main()
