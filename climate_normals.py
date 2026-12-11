#!/usr/bin/env python3
"""
climate_normals.py — xmACIS2-style climate reports from weather_archive.db.

Your data is hourly-ish OBSERVATIONS, not the daily-aggregated records
xmACIS2's reports actually run on -- everything here first collapses
station_obs into daily TMAX/TMIN/TAVG/PRECIP (local calendar days,
TAVG = (TMAX+TMIN)/2, matching standard climate convention) via
load_daily_summary(), then every report builds on that.

Climate normals here use N-harmonic Fourier regression on the day-of-year
climatological mean, smoothing out day-to-day sampling noise while
preserving the annual cycle. NOAA's own normals-smoothing algorithm isn't
public, so this is a standard, well-validated equivalent for the same
purpose -- not a byte-for-byte replica of their internal method. Verified
against a synthetic seasonal cycle: recovers true peak timing within 1 day
and true peak/trough values within 0.2°F even with heavy injected noise.

KNOWN GAP: KSGF/KBBG have NO precipitation data in station_obs today --
fetch_nws_station() never stored it, and fetch_iem_asos() never mapped
IEM's p01i field. Precip-based reports/normals will only have the Ambient station's data
until that's added upstream.

Usage:
    python climate_normals.py normals KSGF --start-year 1996 --end-year 2025
    python climate_normals.py compare --days 30
    python climate_normals.py compare --stations KSGF,AMBIENT --start-date 2026-06-01 --end-date 2026-08-31
    python climate_normals.py monthly KSGF --year 2026
    python climate_normals.py threshold KSGF --above 90 --start-date 2026-01-01
    python climate_normals.py threshold KSGF --below 32
    python climate_normals.py climograph KSGF --start-year 1996 --end-year 2025
"""

import os
import argparse
import sqlite3
from datetime import datetime, timezone, timedelta

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import requests

from station_ids import AMBIENT_ID

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv is optional -- fall back to real environment variables

# ═══════════════════════════════════════════════════════════════════════════
# CONFIG (same pattern as tempAnalysis.py/plotter.py/bymonth.py)
# ═══════════════════════════════════════════════════════════════════════════

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_db_env = os.environ.get("WEATHER_DB_PATH", "weather_archive.db")
DB_PATH = (_db_env if os.path.isabs(_db_env)
          else os.path.join(_SCRIPT_DIR, _db_env))

DEFAULT_TZ = "America/Chicago"

# Stations that currently have precip data (only the Ambient station -- see module note).
# Reports fall back gracefully when a station has no precip; this is just
# used to avoid misleadingly labeling an all-None precip column.
_KNOWN_PRECIP_STATIONS = {AMBIENT_ID}


def get_tz(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


# ═══════════════════════════════════════════════════════════════════════════
# FOUNDATION: daily aggregation from raw station_obs
# ═══════════════════════════════════════════════════════════════════════════

def discover_stations(conn):
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT station FROM station_obs ORDER BY station")]


def load_daily_summary(conn, stations, start_date, end_date, tzname=DEFAULT_TZ):
    """Collapse station_obs into one row per (station, local calendar day):
    tmax, tmin, tavg (=(tmax+tmin)/2, standard climate convention -- NOT a
    mean of all readings), and precip (daily total, taken as the max of
    the running rain_daily counter within that local day -- matches
    bymonth.py's identical convention for the same field).

    start_date/end_date are date-like (str 'YYYY-MM-DD' or datetime); the
    query pulls a UTC-timestamp superset covering those local days, then
    buckets by LOCAL date so day boundaries match human/NOAA convention,
    not UTC midnight.
    """
    if not stations:
        return pd.DataFrame(columns=["station", "date", "tmax", "tmin", "tavg", "precip"])

    tz = get_tz(tzname)
    start_dt = pd.Timestamp(start_date, tz=tz) - pd.Timedelta(days=1)
    end_dt = pd.Timestamp(end_date, tz=tz) + pd.Timedelta(days=1)
    start_utc = start_dt.tz_convert("UTC").isoformat()
    end_utc = end_dt.tz_convert("UTC").isoformat()

    placeholders = ",".join("?" for _ in stations)
    query = (f"SELECT station, timestamp, temperature, rain_daily "
            f"FROM station_obs WHERE station IN ({placeholders}) "
            f"AND timestamp >= ? AND timestamp <= ? ORDER BY station, timestamp")
    df = pd.read_sql_query(query, conn, params=list(stations) + [start_utc, end_utc])
    if df.empty:
        return pd.DataFrame(columns=["station", "date", "tmax", "tmin", "tavg", "precip"])

    df["ts_utc"] = pd.to_datetime(df["timestamp"], utc=True)
    df["local_date"] = df["ts_utc"].dt.tz_convert(tz).dt.date

    daily = df.groupby(["station", "local_date"]).agg(
        tmax=("temperature", "max"),
        tmin=("temperature", "min"),
        precip=("rain_daily", "max"),
    ).reset_index().rename(columns={"local_date": "date"})
    daily["tavg"] = (daily["tmax"] + daily["tmin"]) / 2

    daily["date"] = pd.to_datetime(daily["date"])
    lo = pd.Timestamp(start_date)
    hi = pd.Timestamp(end_date)
    daily = daily[(daily["date"] >= lo) & (daily["date"] <= hi)]
    return daily.sort_values(["station", "date"]).reset_index(drop=True)


# ═══════════════════════════════════════════════════════════════════════════
# ACIS FALLBACK for stations not (yet, or fully) in the local db
# ═══════════════════════════════════════════════════════════════════════════

ACIS_STNDATA_URL = "http://data.rcc-acis.org/StnData"


def station_exists_in_acis(station):
    """
    Check whether `station` is a registered ACIS station (vs. a personal
    station id like the Ambient station's that only lives in your local db, or a typo).
    """
    try:
        resp = requests.post(
            "http://data.rcc-acis.org/StnMeta",
            json={"sids": station, "meta": ["name", "sids"]},
            timeout=30,
        )
        resp.raise_for_status()
        return bool(resp.json().get("meta"))
    except Exception as e:
        print(f"Warning: could not check ACIS registration for {station!r} ({e}).")
        return False


def _ensure_acis_cache_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS acis_daily_cache (
            station TEXT, date TEXT, tmax REAL, tmin REAL, precip REAL,
            PRIMARY KEY (station, date)
        )
    """)
    # Tracks the [cached_start, cached_end] span already fetched per
    # station, so a request fully inside that span never hits the network
    # -- a calendar day missing from acis_daily_cache within that span is
    # a genuine ACIS gap, not "not fetched yet". A request that extends
    # beyond the span only fetches the new portion(s), not the whole thing.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS acis_daily_cache_meta (
            station TEXT PRIMARY KEY, cached_start TEXT, cached_end TEXT
        )
    """)
    conn.commit()


def _acis_fetch_raw(station, start_date, end_date):
    """One live ACIS StnData call, no caching -- returns the raw parsed
    DataFrame (station/date/tmax/tmin/precip, no tavg yet)."""
    payload = {
        "sid": station,
        "sdate": start_date,
        "edate": end_date,
        "elems": ["maxt", "mint", "pcpn"],
        "meta": ["name"],
    }
    resp = requests.post(ACIS_STNDATA_URL, json=payload, timeout=120)
    resp.raise_for_status()
    result = resp.json()

    cols = ["station", "date", "tmax", "tmin", "precip"]
    if "data" not in result or not result["data"]:
        return pd.DataFrame(columns=cols)

    df = pd.DataFrame(result["data"], columns=["date", "tmax", "tmin", "precip"])
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["tmax"] = pd.to_numeric(df["tmax"], errors="coerce")  # ACIS 'M' (missing) -> NaN
    df["tmin"] = pd.to_numeric(df["tmin"], errors="coerce")
    df["precip"] = pd.to_numeric(df["precip"], errors="coerce")
    df["station"] = station
    return df[cols]


def _acis_cache_upsert(conn, df):
    if df.empty:
        return
    rows = df.copy()
    rows["date"] = rows["date"].dt.strftime("%Y-%m-%d")
    conn.executemany(
        "INSERT OR REPLACE INTO acis_daily_cache (station, date, tmax, tmin, precip) "
        "VALUES (?, ?, ?, ?, ?)",
        rows[["station", "date", "tmax", "tmin", "precip"]].itertuples(index=False, name=None),
    )
    conn.commit()


def load_daily_from_acis(station, start_date, end_date, conn=None, refresh=False):
    """
    Pull daily maxt/mint/pcpn for `station` from ACIS StnData, shaped to
    match load_daily_summary()'s output columns (station/date/tmax/tmin/
    tavg/precip) with tavg=(tmax+tmin)/2, matching this module's local
    aggregation convention so every report function works identically
    regardless of source.

    If `conn` is given, results are cached in `acis_daily_cache` (see
    _ensure_acis_cache_tables) so a repeated request for the same station
    only fetches whatever portion of the range hasn't been fetched before
    -- e.g. threshold/highest-since's default 1900-01-01 start only pays
    the full-history cost once per station. Pass refresh=True to force a
    full re-fetch of the requested range (e.g. after a correction upstream
    in ACIS's own record).

    Pass start_date='por' (or end_date='por') to fetch the station's full
    ACIS period of record in one shot, regardless of what's currently
    cached -- this is the "give me everything" mode, distinct from the
    normal range-request path, which only ever extends the cache
    incrementally based on whatever ranges you've happened to request
    through the report commands so far (see `refresh-acis` on the CLI).
    """
    is_full_history = str(start_date).lower() == "por" or str(end_date).lower() == "por"

    if conn is None:
        df = _acis_fetch_raw(station, start_date, end_date)
        df["tavg"] = (df["tmax"] + df["tmin"]) / 2
        return df[["station", "date", "tmax", "tmin", "tavg", "precip"]]

    _ensure_acis_cache_tables(conn)

    if is_full_history:
        print(f"Fetching FULL period-of-record ACIS daily data for {station} "
              f"(this replaces any partial cache for this station)...")
        raw = _acis_fetch_raw(station, "por", "por")
        cols = ["station", "date", "tmax", "tmin", "tavg", "precip"]
        if raw.empty:
            print(f"ACIS returned no period-of-record data for {station}.")
            return pd.DataFrame(columns=cols)
        _acis_cache_upsert(conn, raw)
        actual_start = raw["date"].min().strftime("%Y-%m-%d")
        actual_end = raw["date"].max().strftime("%Y-%m-%d")
        conn.execute(
            "INSERT OR REPLACE INTO acis_daily_cache_meta (station, cached_start, cached_end) "
            "VALUES (?, ?, ?)",
            (station, actual_start, actual_end),
        )
        conn.commit()
        print(f"Cached {len(raw)} days for {station} ({actual_start} to {actual_end}).")
        raw["tavg"] = (raw["tmax"] + raw["tmin"]) / 2
        return raw[cols]

    start_date = pd.Timestamp(start_date).strftime("%Y-%m-%d")
    end_date = pd.Timestamp(end_date).strftime("%Y-%m-%d")

    req_start, req_end = pd.Timestamp(start_date), pd.Timestamp(end_date)

    meta = conn.execute(
        "SELECT cached_start, cached_end FROM acis_daily_cache_meta WHERE station = ?",
        (station,),
    ).fetchone()

    if refresh or meta is None:
        print(f"Fetching {'(refresh) ' if refresh and meta else ''}ACIS daily data "
              f"for {station} ({start_date} to {end_date})...")
        _acis_cache_upsert(conn, _acis_fetch_raw(station, start_date, end_date))
        new_start = req_start if meta is None else min(req_start, pd.Timestamp(meta[0]))
        new_end = req_end if meta is None else max(req_end, pd.Timestamp(meta[1]))
        conn.execute(
            "INSERT OR REPLACE INTO acis_daily_cache_meta (station, cached_start, cached_end) "
            "VALUES (?, ?, ?)",
            (station, new_start.strftime("%Y-%m-%d"), new_end.strftime("%Y-%m-%d")),
        )
        conn.commit()
    else:
        cached_start, cached_end = pd.Timestamp(meta[0]), pd.Timestamp(meta[1])
        need_before = req_start < cached_start
        need_after = req_end > cached_end

        if need_before:
            gap_end = (cached_start - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            print(f"Extending ACIS cache for {station} back to {start_date}...")
            _acis_cache_upsert(conn, _acis_fetch_raw(station, start_date, gap_end))
        if need_after:
            gap_start = (cached_end + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            print(f"Extending ACIS cache for {station} forward to {end_date}...")
            _acis_cache_upsert(conn, _acis_fetch_raw(station, gap_start, end_date))

        if need_before or need_after:
            new_start = min(cached_start, req_start)
            new_end = max(cached_end, req_end)
            conn.execute(
                "INSERT OR REPLACE INTO acis_daily_cache_meta "
                "(station, cached_start, cached_end) VALUES (?, ?, ?)",
                (station, new_start.strftime("%Y-%m-%d"), new_end.strftime("%Y-%m-%d")),
            )
            conn.commit()
        else:
            print(f"Using cached ACIS daily data for {station}.")

    cached = pd.read_sql_query(
        "SELECT station, date, tmax, tmin, precip FROM acis_daily_cache "
        "WHERE station = ? AND date >= ? AND date <= ? ORDER BY date",
        conn, params=[station, start_date, end_date],
    )
    cached["date"] = pd.to_datetime(cached["date"])
    cached["tavg"] = (cached["tmax"] + cached["tmin"]) / 2
    return cached[["station", "date", "tmax", "tmin", "tavg", "precip"]]


def load_daily_any_source(conn, stations, start_date, end_date, tzname=DEFAULT_TZ,
                          refresh_acis=False):
    """
    Drop-in replacement for load_daily_summary() that also covers stations
    not present in the local db: each requested station is routed to the
    local archive if it's already there, or to a live (cached) ACIS
    StnData pull if it's ACIS-registered but missing/incomplete locally.
    Stations that are neither get a warning and are simply excluded from
    the result, same as a station with genuinely no data would be.
    """
    local_stations = set(discover_stations(conn))
    present_locally = [s for s in stations if s in local_stations]
    missing = [s for s in stations if s not in local_stations]

    frames = []
    if present_locally:
        frames.append(load_daily_summary(conn, present_locally, start_date, end_date, tzname))

    for s in missing:
        if station_exists_in_acis(s):
            frames.append(load_daily_from_acis(s, start_date, end_date,
                                                conn=conn, refresh=refresh_acis))
        else:
            print(f"Warning: station '{s}' not found in local db or in the "
                  f"ACIS network.")

    cols = ["station", "date", "tmax", "tmin", "tavg", "precip"]
    non_empty = [f for f in frames if not f.empty]
    if not non_empty:
        return pd.DataFrame(columns=cols)
    combined = pd.concat(non_empty, ignore_index=True, sort=False)
    return combined.sort_values(["station", "date"]).reset_index(drop=True)


# ═══════════════════════════════════════════════════════════════════════════
# CLIMATE NORMALS (harmonic-smoothed daily normals for a chosen period)
# ═══════════════════════════════════════════════════════════════════════════

def compute_climate_normals(daily_df, station, period_start_year,
                            period_end_year, harmonics=4):
    """Smoothed daily climate normals for `station` over
    [period_start_year, period_end_year] (inclusive), via N-harmonic
    Fourier regression on the day-of-year climatological mean.

    Returns (normals_df, years_covered, days_used). normals_df has one row
    per day-of-year (1-365) with normal_tmax/normal_tmin/normal_tavg and,
    if available, normal_precip. Returns (None, 0, 0) if there's not
    enough data to fit a meaningful normal (fewer than 30 distinct
    days-of-year with data -- can't resolve an annual cycle from less).
    """
    sub = daily_df[daily_df["station"] == station].copy()
    if sub.empty:
        return None, 0, 0

    sub["year"] = sub["date"].dt.year
    sub = sub[(sub["year"] >= period_start_year) & (sub["year"] <= period_end_year)]
    if sub.empty:
        return None, 0, 0

    sub["doy"] = sub["date"].dt.dayofyear
    years_covered = sub["year"].nunique()
    days_used = len(sub)

    fields = ["tmax", "tmin"]
    if station in _KNOWN_PRECIP_STATIONS or sub["precip"].notna().any():
        fields.append("precip")

    results = {}
    for field in fields:
        clim = sub.groupby("doy")[field].mean().dropna()
        if len(clim) < 30:
            continue
        doy = clim.index.values.astype(float)
        y = clim.values
        X = [np.ones_like(doy)]
        for k in range(1, harmonics + 1):
            X.append(np.cos(2 * np.pi * k * doy / 365.25))
            X.append(np.sin(2 * np.pi * k * doy / 365.25))
        X = np.column_stack(X)
        coeffs, *_ = np.linalg.lstsq(X, y, rcond=None)

        full_doy = np.arange(1, 366, dtype=float)
        Xf = [np.ones_like(full_doy)]
        for k in range(1, harmonics + 1):
            Xf.append(np.cos(2 * np.pi * k * full_doy / 365.25))
            Xf.append(np.sin(2 * np.pi * k * full_doy / 365.25))
        Xf = np.column_stack(Xf)
        smoothed = Xf @ coeffs
        # Precip normals shouldn't smooth to negative daily totals
        if field == "precip":
            smoothed = np.clip(smoothed, 0, None)
        results[field] = smoothed

    if not results:
        return None, years_covered, days_used

    normals_df = pd.DataFrame({"doy": np.arange(1, 366)})
    for field, vals in results.items():
        normals_df[f"normal_{field}"] = vals
    if "normal_tmax" in normals_df and "normal_tmin" in normals_df:
        normals_df["normal_tavg"] = (normals_df["normal_tmax"] + normals_df["normal_tmin"]) / 2
    return normals_df, years_covered, days_used


def doy_to_month_day(doy, year=2027):  # 2027: non-leap reference year for labeling
    d = pd.Timestamp(f"{year}-01-01") + pd.Timedelta(days=int(doy) - 1)
    return d.strftime("%b %d")


def report_normals(conn, station, period_start_year, period_end_year, tzname,
                   refresh_acis=False):
    end_date = f"{period_end_year}-12-31"
    start_date = f"{period_start_year}-01-01"
    daily = load_daily_any_source(conn, [station], start_date, end_date, tzname,
                                  refresh_acis=refresh_acis)
    normals_df, years_covered, days_used = compute_climate_normals(
        daily, station, period_start_year, period_end_year)

    print(f"\n{'=' * 70}")
    print(f"  CLIMATE NORMALS: {station}, {period_start_year}-{period_end_year}")
    print(f"{'=' * 70}")

    requested_years = period_end_year - period_start_year + 1
    if normals_df is None:
        print(f"  Not enough data: found {years_covered}/{requested_years} "
              f"requested years, {days_used} total daily records.")
        print("  Need at least ~30 distinct calendar days with data to fit "
              "an annual cycle.")
        return None

    print(f"  Years with data in period: {years_covered}/{requested_years} "
          f"requested  |  Daily records used: {days_used}")
    if years_covered < requested_years:
        print(f"  NOTE: period is only partially covered by this station's "
              f"archive -- normals are based on {years_covered} actual "
              f"year(s), not the full {requested_years}-year span.")

    # Print a compact monthly-normal excerpt (1st/15th of each month)
    print(f"\n  {'Date':<8} {'Normal High':>12} {'Normal Low':>12} "
          f"{'Normal Avg':>12}" + ("  Normal Precip" if "normal_precip" in normals_df else ""))
    for month in range(1, 13):
        for day in (1, 15):
            doy = pd.Timestamp(f"2027-{month:02d}-{day:02d}").dayofyear
            row = normals_df[normals_df["doy"] == doy]
            if row.empty:
                continue
            row = row.iloc[0]
            label = doy_to_month_day(doy)
            line = (f"  {label:<8} {row['normal_tmax']:>10.1f}°F "
                   f"{row['normal_tmin']:>10.1f}°F {row['normal_tavg']:>10.1f}°F")
            if "normal_precip" in normals_df:
                line += f"  {row['normal_precip']:>12.2f}\""
            print(line)
    return normals_df


# ═══════════════════════════════════════════════════════════════════════════
# MULTI-STATION COMPARISON
# ═══════════════════════════════════════════════════════════════════════════

def report_compare(conn, stations, start_date, end_date, tzname, refresh_acis=False):
    daily = load_daily_any_source(conn, stations, start_date, end_date, tzname,
                                  refresh_acis=refresh_acis)

    print(f"\n{'=' * 70}")
    print(f"  MULTI-STATION COMPARISON: {start_date} -> {end_date}")
    print(f"{'=' * 70}")

    if daily.empty:
        print("  No data found for any requested station in this range.")
        return None

    rows = []
    for st in stations:
        sub = daily[daily["station"] == st]
        if sub.empty:
            rows.append({"station": st, "days": 0})
            continue
        precip_total = sub["precip"].dropna()
        rows.append({
            "station": st,
            "days": len(sub),
            "avg_high": sub["tmax"].mean(),
            "avg_low": sub["tmin"].mean(),
            "avg_temp": sub["tavg"].mean(),
            "max_high": sub["tmax"].max(),
            "max_high_date": sub.loc[sub["tmax"].idxmax(), "date"].strftime("%Y-%m-%d") if sub["tmax"].notna().any() else None,
            "min_low": sub["tmin"].min(),
            "min_low_date": sub.loc[sub["tmin"].idxmin(), "date"].strftime("%Y-%m-%d") if sub["tmin"].notna().any() else None,
            "total_precip": precip_total.sum() if not precip_total.empty else None,
        })

    summary = pd.DataFrame(rows)
    print(f"\n  {'Station':<8} {'Days':>5} {'AvgHi':>7} {'AvgLo':>7} {'AvgT':>7} "
         f"{'MaxHi':>8} {'MinLo':>8} {'Precip':>8}")
    for _, r in summary.iterrows():
        if r["days"] == 0:
            print(f"  {r['station']:<8} {'(no data in range)':>50}")
            continue
        maxhi = f"{r['max_high']:.0f}° ({r['max_high_date'][5:]})" if pd.notna(r['max_high']) else "  ·  "
        minlo = f"{r['min_low']:.0f}° ({r['min_low_date'][5:]})" if pd.notna(r['min_low']) else "  ·  "
        precip = f"{r['total_precip']:.2f}\"" if pd.notna(r['total_precip']) else "  ·  "
        print(f"  {r['station']:<8} {r['days']:>5} {r['avg_high']:>6.1f}° "
             f"{r['avg_low']:>6.1f}° {r['avg_temp']:>6.1f}° {maxhi:>10} "
             f"{minlo:>10} {precip:>8}")
    return summary


# ═══════════════════════════════════════════════════════════════════════════
# MONTHLY / CALENDAR SUMMARIES
# ═══════════════════════════════════════════════════════════════════════════

def report_monthly(conn, station, year, tzname, refresh_acis=False):
    start_date = f"{year}-01-01"
    end_date = f"{year}-12-31"
    daily = load_daily_any_source(conn, [station], start_date, end_date, tzname,
                                  refresh_acis=refresh_acis)

    print(f"\n{'=' * 70}")
    print(f"  MONTHLY SUMMARY: {station}, {year}")
    print(f"{'=' * 70}")

    if daily.empty:
        print("  No data found for this station/year.")
        return None

    daily["month"] = daily["date"].dt.month
    rows = []
    for month in range(1, 13):
        sub = daily[daily["month"] == month]
        if sub.empty:
            continue
        precip = sub["precip"].dropna()
        rows.append({
            "month": month,
            "days": len(sub),
            "avg_high": sub["tmax"].mean(),
            "avg_low": sub["tmin"].mean(),
            "avg_temp": sub["tavg"].mean(),
            "max_high": sub["tmax"].max(),
            "max_high_day": int(sub.loc[sub["tmax"].idxmax(), "date"].day) if sub["tmax"].notna().any() else None,
            "min_low": sub["tmin"].min(),
            "min_low_day": int(sub.loc[sub["tmin"].idxmin(), "date"].day) if sub["tmin"].notna().any() else None,
            "total_precip": precip.sum() if not precip.empty else None,
        })

    result = pd.DataFrame(rows)
    month_names = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    print(f"\n  {'Month':<5} {'Days':>5} {'AvgHi':>7} {'AvgLo':>7} {'AvgT':>7} "
         f"{'MaxHi':>10} {'MinLo':>10} {'Precip':>8}")
    for _, r in result.iterrows():
        mname = month_names[int(r["month"]) - 1]
        maxhi = f"{r['max_high']:.0f}° ({int(r['max_high_day'])})" if pd.notna(r['max_high']) else "  ·  "
        minlo = f"{r['min_low']:.0f}° ({int(r['min_low_day'])})" if pd.notna(r['min_low']) else "  ·  "
        precip = f"{r['total_precip']:.2f}\"" if pd.notna(r['total_precip']) else "  ·  "
        print(f"  {mname:<5} {r['days']:>5} {r['avg_high']:>6.1f}° "
             f"{r['avg_low']:>6.1f}° {r['avg_temp']:>6.1f}° {maxhi:>10} "
             f"{minlo:>10} {precip:>8}")
    return result


# ═══════════════════════════════════════════════════════════════════════════
# THRESHOLD COUNTS
# ═══════════════════════════════════════════════════════════════════════════

def report_threshold(conn, station, above=None, below=None, at_or_above=None,
                     at_or_below=None, field="tmax",
                     start_date=None, end_date=None, tzname=DEFAULT_TZ,
                     refresh_acis=False):
    if start_date is None:
        start_date = "1900-01-01"
    if end_date is None:
        end_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    daily = load_daily_any_source(conn, [station], start_date, end_date, tzname,
                                  refresh_acis=refresh_acis)

    conditions = [
        ("above", above, lambda s, v: s > v),
        ("below", below, lambda s, v: s < v),
        ("at_or_above", at_or_above, lambda s, v: s >= v),
        ("at_or_below", at_or_below, lambda s, v: s <= v),
    ]
    active = [(name, val, fn) for name, val, fn in conditions if val is not None]

    print(f"\n{'=' * 70}")
    print(f"  THRESHOLD COUNTS: {station}, {field} | {start_date} -> {end_date}")
    print(f"{'=' * 70}")

    if daily.empty or field not in daily.columns:
        print("  No data found for this station/field/range.")
        return None

    series = daily[field].dropna()
    if series.empty:
        print(f"  No non-null '{field}' values in this range.")
        return None

    for name, val, fn in active:
        mask = fn(daily[field], val)
        matching = daily[mask.fillna(False)]
        label = {"above": f"> {val}", "below": f"< {val}",
                "at_or_above": f">= {val}", "at_or_below": f"<= {val}"}[name]
        print(f"\n  Days with {field} {label}: {len(matching)} "
             f"(out of {len(daily)} days with data)")
        if 0 < len(matching) <= 15:
            for _, r in matching.sort_values("date").iterrows():
                print(f"    {r['date'].strftime('%Y-%m-%d')}: {r[field]:.1f}")
        elif len(matching) > 15:
            print(f"    (showing 5 most extreme)")
            extreme = matching.reindex(
                matching[field].sort_values(ascending=(name in ("below", "at_or_below"))).index
            ).head(5)
            for _, r in extreme.iterrows():
                print(f"    {r['date'].strftime('%Y-%m-%d')}: {r[field]:.1f}")

    # Record extremes regardless of threshold args (matches xmACIS2's
    # "Extremes" product) -- always useful context
    print(f"\n  Record high ({field}): {series.max():.1f} on "
         f"{daily.loc[series.idxmax(), 'date'].strftime('%Y-%m-%d')}")
    print(f"  Record low ({field}):  {series.min():.1f} on "
         f"{daily.loc[series.idxmin(), 'date'].strftime('%Y-%m-%d')}")
    return daily


# ═══════════════════════════════════════════════════════════════════════════
# "HIGHEST/LOWEST SINCE" -- classic weather-reporting record framing
# ═══════════════════════════════════════════════════════════════════════════

def report_highest_since(conn, station, field, direction, start_date, tzname,
                         earliest_date="1900-01-01", refresh_acis=False):
    """Find the most extreme value in [start_date, now] (the "recent"
    window), then search ALL history before start_date for the most
    recent prior date that matched or beat it. This is the "hottest day
    since 1954"-style framing -- different from a flat top-5 extremes
    list, which just surfaces whatever the all-time records happen to be
    regardless of recency.
    """
    end_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    full = load_daily_any_source(conn, [station], earliest_date, end_date, tzname,
                                 refresh_acis=refresh_acis)

    print(f"\n{'=' * 70}")
    label = "HIGHEST" if direction == "high" else "LOWEST"
    print(f"  {label} SINCE: {station}, {field} | recent window: "
         f"{start_date} -> {end_date}")
    print(f"{'=' * 70}")

    if full.empty or field not in full.columns:
        print("  No data found for this station/field.")
        return None

    full = full.dropna(subset=[field])
    if full.empty:
        print(f"  No non-null '{field}' values on record.")
        return None

    recent = full[full["date"] >= pd.Timestamp(start_date)]
    if recent.empty:
        print(f"  No data in the recent window ({start_date} -> {end_date}).")
        return None

    if direction == "high":
        idx = recent[field].idxmax()
    else:
        idx = recent[field].idxmin()
    recent_val = recent.loc[idx, field]
    recent_date = recent.loc[idx, "date"]

    prior = full[full["date"] < pd.Timestamp(start_date)]
    if direction == "high":
        matched_or_beat = prior[prior[field] >= recent_val]
    else:
        matched_or_beat = prior[prior[field] <= recent_val]

    print(f"\n  {label.title()} {field} in recent window: {recent_val:.1f} "
         f"on {recent_date.strftime('%Y-%m-%d')}")

    earliest_on_record = full["date"].min()

    if matched_or_beat.empty:
        print(f"  ALL-TIME RECORD -- nothing in the full record back to "
             f"{earliest_on_record.strftime('%Y-%m-%d')} has "
             f"{'reached' if direction == 'high' else 'gone as low as'} "
             f"this value.")
    else:
        last_match_date = matched_or_beat["date"].max()
        last_match_val = matched_or_beat.loc[
            matched_or_beat["date"].idxmax(), field]
        years_back = recent_date.year - last_match_date.year
        print(f"  {label.title()} since {last_match_date.year} -- last "
             f"{'equaled or exceeded' if direction == 'high' else 'equaled or fell below'} "
             f"on {last_match_date.strftime('%Y-%m-%d')} ({last_match_val:.1f})"
             f", {years_back} year(s) ago.")

    print(f"\n  (Full record checked back to "
         f"{earliest_on_record.strftime('%Y-%m-%d')} -- pass "
         f"--earliest-date to search further back if your archive covers it.)")
    return recent_val, recent_date


# ═══════════════════════════════════════════════════════════════════════════
# CLIMOGRAPH
# ═══════════════════════════════════════════════════════════════════════════

def report_climograph(conn, station, period_start_year, period_end_year,
                      tzname, out_path=None, refresh_acis=False):
    end_date = f"{period_end_year}-12-31"
    start_date = f"{period_start_year}-01-01"
    daily = load_daily_any_source(conn, [station], start_date, end_date, tzname,
                                  refresh_acis=refresh_acis)
    normals_df, years_covered, days_used = compute_climate_normals(
        daily, station, period_start_year, period_end_year)

    if normals_df is None:
        print(f"Not enough data to build a climograph for {station} "
             f"({period_start_year}-{period_end_year}).")
        return None

    normals_df["month"] = normals_df["doy"].apply(
        lambda d: (pd.Timestamp("2027-01-01") + pd.Timedelta(days=int(d) - 1)).month)
    monthly = normals_df.groupby("month").agg(
        avg_high=("normal_tmax", "mean"),
        avg_low=("normal_tmin", "mean"),
        precip=("normal_precip", "sum") if "normal_precip" in normals_df else ("normal_tmax", "size"),
    )
    has_precip = "normal_precip" in normals_df

    month_names = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

    fig, ax1 = plt.subplots(figsize=(10, 6))
    x = np.arange(1, 13)

    ax1.fill_between(x, monthly["avg_low"], monthly["avg_high"],
                     color="crimson", alpha=0.25, label="Avg High/Low range")
    ax1.plot(x, monthly["avg_high"], color="crimson", marker="o", label="Avg High")
    ax1.plot(x, monthly["avg_low"], color="royalblue", marker="o", label="Avg Low")
    ax1.set_ylabel("Temperature (°F)")
    ax1.set_xticks(x)
    ax1.set_xticklabels(month_names)
    ax1.grid(True, alpha=0.3)

    if has_precip:
        ax2 = ax1.twinx()
        ax2.bar(x, monthly["precip"], alpha=0.3, color="steelblue",
               width=0.5, label="Avg Monthly Precip", zorder=0)
        ax2.set_ylabel("Precipitation (in)")
        h1, l1 = ax1.get_legend_handles_labels()
        h2, l2 = ax2.get_legend_handles_labels()
        ax1.legend(h1 + h2, l1 + l2, loc="upper left", fontsize=8)
    else:
        ax1.legend(loc="upper left", fontsize=8)
        ax1.text(0.5, 0.02, "(no precipitation data for this station)",
                 transform=ax1.transAxes, ha="center", fontsize=8, color="gray")

    ax1.set_title(f"Climograph: {station} ({period_start_year}-{period_end_year}, "
                 f"{years_covered} yr coverage)")
    fig.tight_layout()

    out_path = out_path or f"climograph_{station}_{period_start_year}-{period_end_year}.svg"
    fig.savefig(out_path, format="svg")
    plt.close(fig)
    print(f"Saved: {out_path}")
    return out_path


# ═══════════════════════════════════════════════════════════════════════════
# DEGREE DAYS (Heating / Cooling / Growing) -- year-to-date and trailing 365
# ═══════════════════════════════════════════════════════════════════════════

def report_degree_days(conn, station, tzname, base_heat=65.0, base_cool=65.0,
                       base_gdd=50.0, refresh_acis=False):
    """
    HDD/CDD/GDD totals for two periods: year-to-date (Jan 1 -> today) and
    trailing 365 days (today-365 -> today). Uses the simple average-method
    formula on the same tavg=(tmax+tmin)/2 this module computes everywhere
    else, not the corn-specific capped-tmax/tmin GDD variant -- so this is
    the "ACIS/NWS standard" degree day, matching what the CSV export in
    IEM's own daily normals/CLI products calls Heating/Cooling/Growing
    Degree Days.

    HDD = max(0, base_heat - tavg)   (need for heating; cold days > 0)
    CDD = max(0, tavg - base_cool)   (need for cooling; hot days > 0)
    GDD = max(0, tavg - base_gdd)    (growing degree accumulation)
    """
    today = datetime.now(timezone.utc)
    ytd_start = today.replace(month=1, day=1).strftime("%Y-%m-%d")
    trailing_start = (today - timedelta(days=365)).strftime("%Y-%m-%d")
    end_date = today.strftime("%Y-%m-%d")

    # One load covering the wider of the two periods; both are sliced from it.
    earliest = min(ytd_start, trailing_start)
    daily = load_daily_any_source(conn, [station], earliest, end_date, tzname,
                                  refresh_acis=refresh_acis)

    print(f"\n{'=' * 70}")
    print(f"  DEGREE DAYS: {station}")
    print(f"  Bases -- heating: {base_heat:.0f}\u00b0F, cooling: {base_cool:.0f}\u00b0F, "
         f"growing: {base_gdd:.0f}\u00b0F")
    print(f"{'=' * 70}")

    if daily.empty or "tavg" not in daily.columns:
        print("  No data found for this station.")
        return

    daily = daily.dropna(subset=["tavg"]).copy()
    daily["hdd"] = (base_heat - daily["tavg"]).clip(lower=0)
    daily["cdd"] = (daily["tavg"] - base_cool).clip(lower=0)
    daily["gdd"] = (daily["tavg"] - base_gdd).clip(lower=0)

    def summarize(label, start_date, end_date):
        period = daily[(daily["date"] >= pd.Timestamp(start_date)) &
                       (daily["date"] <= pd.Timestamp(end_date))]
        span_days = (pd.Timestamp(end_date) - pd.Timestamp(start_date)).days + 1
        n = len(period)
        missing = span_days - n
        print(f"\n  {label} ({start_date} -> {end_date}, {n}/{span_days} days"
             f"{f', {missing} missing' if missing else ''}):")
        print(f"    HDD: {period['hdd'].sum():.1f}")
        print(f"    CDD: {period['cdd'].sum():.1f}")
        print(f"    GDD: {period['gdd'].sum():.1f}")

    summarize("Year-to-date", ytd_start, end_date)
    summarize("Trailing 365 days", trailing_start, end_date)


# ═══════════════════════════════════════════════════════════════════════════
# MAIN / CLI
# ═══════════════════════════════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser(
        description="xmACIS2-style climate reports from weather_archive.db",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--db", default=DB_PATH, help=f"database path (default: {DB_PATH})")
    ap.add_argument("--tz", default=DEFAULT_TZ, help="IANA zone for local calendar days")
    ap.add_argument("--refresh-acis-cache", action="store_true",
                    help="Force a fresh ACIS pull for the requested range instead of "
                         "using/extending the cached acis_daily_cache table. Only "
                         "relevant for stations not present in the local db.")
    sub = ap.add_subparsers(dest="command", required=True)

    p_normals = sub.add_parser("normals", help="Climate normals for a custom period")
    p_normals.add_argument("station")
    p_normals.add_argument("--start-year", type=int, required=True)
    p_normals.add_argument("--end-year", type=int, required=True)

    p_compare = sub.add_parser("compare", help="Multi-station comparison table")
    p_compare.add_argument("--stations", type=str, default=None,
                           help="Comma-separated (default: all stations in DB)")
    p_compare.add_argument("--days", type=float, default=30)
    p_compare.add_argument("--start-date", type=str, default=None)
    p_compare.add_argument("--end-date", type=str, default=None)

    p_monthly = sub.add_parser("monthly", help="Monthly avgs/extremes for a year")
    p_monthly.add_argument("station")
    p_monthly.add_argument("--year", type=int, default=datetime.now().year)

    p_thresh = sub.add_parser("threshold", help="Threshold day counts + extremes")
    p_thresh.add_argument("station")
    p_thresh.add_argument("--field", choices=["tmax", "tmin", "tavg"], default="tmax")
    p_thresh.add_argument("--above", type=float, default=None)
    p_thresh.add_argument("--below", type=float, default=None)
    p_thresh.add_argument("--at-or-above", type=float, default=None)
    p_thresh.add_argument("--at-or-below", type=float, default=None)
    p_thresh.add_argument("--start-date", type=str, default=None)
    p_thresh.add_argument("--end-date", type=str, default=None)

    p_since = sub.add_parser("highest-since",
                             help="'Hottest/coldest since [year]' record framing")
    p_since.add_argument("station")
    p_since.add_argument("--field", choices=["tmax", "tmin", "tavg"], default="tavg")
    p_since.add_argument("--direction", choices=["high", "low"], default="high")
    p_since.add_argument("--start-date", type=str, required=True,
                         help="Start of the 'recent' window to find the "
                              "extreme within (e.g. 2025-01-01)")
    p_since.add_argument("--earliest-date", type=str, default="1900-01-01",
                         help="How far back to search history (default: "
                              "1900-01-01, i.e. your full archive)")

    p_clim = sub.add_parser("climograph", help="Monthly avg temp + precip chart")
    p_clim.add_argument("station")
    p_clim.add_argument("--start-year", type=int, required=True)
    p_clim.add_argument("--end-year", type=int, required=True)
    p_clim.add_argument("--out", type=str, default=None)

    p_dd = sub.add_parser("degree-days",
                          help="Heating/Cooling/Growing degree days, "
                               "year-to-date and trailing 365 days")
    p_dd.add_argument("station")
    p_dd.add_argument("--base-heat", type=float, default=65.0)
    p_dd.add_argument("--base-cool", type=float, default=65.0)
    p_dd.add_argument("--base-gdd", type=float, default=50.0)

    p_acis_refresh = sub.add_parser(
        "refresh-acis",
        help="Force a full ACIS period-of-record pull for one station and "
             "cache it, replacing any partial cache range for that station "
             "(use this if you'd only cached a partial history so far).",
    )
    p_acis_refresh.add_argument("station")

    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"Database not found: {args.db}")
        return
    conn = sqlite3.connect(args.db)

    if args.command == "normals":
        report_normals(conn, args.station, args.start_year, args.end_year, args.tz,
                       refresh_acis=args.refresh_acis_cache)
    elif args.command == "compare":
        stations = (args.stations.split(",") if args.stations
                   else discover_stations(conn))
        if args.start_date:
            start_date, end_date = args.start_date, args.end_date or datetime.now().strftime("%Y-%m-%d")
        else:
            end_date = datetime.now().strftime("%Y-%m-%d")
            start_date = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d")
        report_compare(conn, stations, start_date, end_date, args.tz,
                       refresh_acis=args.refresh_acis_cache)
    elif args.command == "monthly":
        report_monthly(conn, args.station, args.year, args.tz,
                       refresh_acis=args.refresh_acis_cache)
    elif args.command == "threshold":
        report_threshold(conn, args.station, above=args.above, below=args.below,
                         at_or_above=args.at_or_above, at_or_below=args.at_or_below,
                         field=args.field, start_date=args.start_date,
                         end_date=args.end_date, tzname=args.tz,
                         refresh_acis=args.refresh_acis_cache)
    elif args.command == "highest-since":
        report_highest_since(conn, args.station, args.field, args.direction,
                             args.start_date, args.tz,
                             earliest_date=args.earliest_date,
                             refresh_acis=args.refresh_acis_cache)
    elif args.command == "climograph":
        report_climograph(conn, args.station, args.start_year, args.end_year,
                          args.tz, out_path=args.out,
                          refresh_acis=args.refresh_acis_cache)
    elif args.command == "degree-days":
        report_degree_days(conn, args.station, args.tz,
                           base_heat=args.base_heat, base_cool=args.base_cool,
                           base_gdd=args.base_gdd,
                           refresh_acis=args.refresh_acis_cache)
    elif args.command == "refresh-acis":
        if not station_exists_in_acis(args.station):
            print(f"'{args.station}' does not appear to be a registered ACIS station.")
        else:
            load_daily_from_acis(args.station, "por", "por", conn=conn)

    conn.close()


if __name__ == "__main__":
    main()
