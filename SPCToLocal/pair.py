#!/usr/bin/env python3
"""Pair REFSCT probability at the station with lightning the detector saw.

Writes data/pairs.csv (one row per cycle and window) and prints a summary.
Rules are in BOUNDS.md. Local only. The station location is read from
hyperlocal/.env and is never printed or written out.

For 1-hour and 4-hour stores valid_time is the window END. For full-period
stores it is the window START and the window ends at the next 12Z; only whole
convective days (start 12Z) are paired.

forecast_day: 1 = window ends 4-27 h after the cycle, 2 = 28-51 h (full-period:
the same limits applied to its start). nearby: 1 = no event, but the detector
counted 2+ strikes at any distance. It does not change the result.
"""
import array
import bisect
import csv
import ctypes
import ctypes.util
import json
import math
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import stores

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
ENV = HERE.parent / "hyperlocal" / ".env"
HOURS = {"refsct-1hr": 1, "refsct-4hr": 4, "refsct-full": 24}   # window length by product
PRODUCTION = datetime(2026, 9, 18, 18, tzinfo=timezone.utc)
THRESHOLD = 10.0               # percent: forecast event
MIN_STRIKES = 2                # observed event
RADIUS_MI = 20 / 1.609344      # 20 km; the station reports miles
MIN_COVERAGE = 0.9             # share of 5-minute rows needed to score a window
STEP = 300                     # seconds between station rows

blosc = ctypes.CDLL(ctypes.util.find_library("blosc") or "libblosc.so.1")


def chunk(path, typecode):
    raw = path.read_bytes()
    if len(raw) < 16:   # shorter than a blosc header
        raise ValueError(f"empty or cut off: {path}")
    size, packed, block = ctypes.c_size_t(), ctypes.c_size_t(), ctypes.c_size_t()
    blosc.blosc_cbuffer_sizes(raw, ctypes.byref(size), ctypes.byref(packed), ctypes.byref(block))
    out = ctypes.create_string_buffer(size.value)
    if blosc.blosc_decompress(raw, out, size.value) != size.value:
        raise ValueError(f"cannot decode {path}")
    return array.array(typecode, out.raw)


def value_at(field, cell):
    """One grid point of a chunk, or nan when the chunk is absent or damaged."""
    try:
        return float(chunk(field, "f")[cell])
    except (OSError, ValueError, IndexError):
        return math.nan


def end_times(store):
    """All window end times (s). Older stores hold them in one chunk, newer one per lead."""
    spec = json.loads((store / "valid_time" / ".zarray").read_text())
    leads, size = spec["shape"][0], spec["chunks"][0]
    values = []
    for n in range(math.ceil(leads / size)):
        path = store / "valid_time" / str(n)
        try:
            values += chunk(path, "d")[:size]
        except (OSError, ValueError):   # absent or damaged: those leads are unknown
            values += [math.nan] * size
    return values[:leads]


def station_point():
    cfg = dict(l.strip().removeprefix("export ").split("=", 1)
               for l in ENV.read_text().splitlines() if "=" in l and not l.startswith("#"))
    return tuple(float(cfg[k].strip().strip("\"'")) for k in ("WEATHER_LAT", "WEATHER_LON"))


def nearest_cell(store, lat, lon):
    lats = chunk(store / "latitude" / "0.0", "d")
    lons = chunk(store / "longitude" / "0.0", "d")

    def distance(i):
        dlon = (lons[i] - lon + 180) % 360 - 180   # works for 0-360 or -180-180
        return math.hypot(lats[i] - lat, dlon * math.cos(math.radians(lat)))

    best = min(range(len(lats)), key=distance)
    if distance(best) > 0.3:   # about 33 km; the grid spacing is 40 km
        raise ValueError("station is not inside the forecast grid")
    return best


def strikes():
    """Return sorted 5-minute times (s) and the nearby strikes added at each."""
    return strikes_all()[:2]


def strikes_all():
    """As strikes(), plus the strikes added at any distance."""
    db = sqlite3.connect(f"file:{DATA / 'station.db'}?mode=ro", uri=True)
    records = {}
    for table in ("obs_hyperlocal", "obs"):   # the direct download wins
        for ms, text in db.execute(f"SELECT dateutc, record FROM {table}"):
            records[ms // 1000] = json.loads(text)
    times, near, every, previous, previous_time = [], [], [], None, None
    for t in sorted(records):
        row = records[t]
        count = row.get("lightning_day")
        if count is None:
            previous = None
            continue
        # the counter resets at local midnight; after a gap the change is not placeable
        if previous is None or t - previous_time > 2 * STEP:
            new = 0
        else:
            new = count - previous if count >= previous else count
        miles = row.get("lightning_distance")
        times.append(t)
        near.append(new if miles is not None and miles <= RADIUS_MI + 0.01 else 0)
        every.append(new)
        previous, previous_time = count, t
    return times, near, every


def rainy_strikes():
    """Strike times that the rain rule rescues.

    Only the lone nearby strike of a convective day (12Z-12Z), and only with
    measured rain within an hour either side.
    """
    db = sqlite3.connect(f"file:{DATA / 'station.db'}?mode=ro", uri=True)
    totals = {}
    for table, key in (("obs_hyperlocal", "rain_daily"), ("obs", "dailyrainin")):
        for ms, text in db.execute(f"SELECT dateutc, record FROM {table}"):
            totals[ms // 1000] = json.loads(text).get(key)
    wet, previous = [], None
    for t in sorted(totals):
        value = totals[t]
        if value is None:
            continue
        # the daily gauge total resets at local midnight
        if previous is not None and (value - previous if value >= previous else value) > 0.001:
            wet.append(t)
        previous = value
    times, near = strikes()
    day = lambda t: (t - 1 - 12 * 3600) // 86400
    per_day = {}
    for t, n in zip(times, near):
        per_day[day(t)] = per_day.get(day(t), 0) + n
    return {t for t, n in zip(times, near) if n and per_day[day(t)] == 1
            and bisect.bisect_left(wet, t - 3600) < bisect.bisect_right(wet, t + 3600)}


def is_event(count, has_rainy_strike):
    """2+ strikes, or a one-strike day's strike with rain nearby (BOUNDS.md)."""
    return count >= MIN_STRIKES or (count == 1 and has_rainy_strike)


def window(kind, stamp):
    """(start, end) in seconds for a valid_time stamp, or None if not paired."""
    if kind == "refsct-full":
        return (stamp, stamp + 86400) if stamp % 86400 == 12 * 3600 else None
    return stamp - HOURS[kind] * 3600, stamp


def forecast_day(kind, cycle, start, end):
    lead = ((start if kind == "refsct-full" else end) - cycle) / 3600
    return 1 if 4 <= lead <= 27 else 2 if 28 <= lead <= 51 else ""


def score(probability, observed):
    if probability >= THRESHOLD:
        return "hit" if observed else "false alarm"
    return "miss" if observed else "correct quiet"


def main():
    lat, lon = station_point()
    times, near, every = strikes_all()
    rainy = rainy_strikes()
    cell, rows = None, []
    for store in stores.stores(DATA / "refs"):
        m = re.match(r"(refsct-(?:1hr|4hr|full))_(\d{8}_\d{4})\.zarr$", store.name)
        if not m or not (store / ".complete").exists():
            continue
        kind, cycle = m[1], datetime.strptime(m[2], "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
        if cell is None:
            cell = nearest_cell(store, lat, lon)
        for i, stamp in enumerate(end_times(store)):
            field = store / "thunder_prob" / f"{i}.0.0"
            if math.isnan(stamp) or not field.exists():
                continue
            bounds = window(kind, int(stamp))
            if bounds is None:
                continue
            start, end = bounds
            a, b = bisect.bisect_right(times, start), bisect.bisect_right(times, end)
            if (b - a) < MIN_COVERAGE * (end - start) / STEP:
                continue   # no data (or the window has not finished): not scored
            probability = value_at(field, cell)
            if math.isnan(probability):
                continue
            count = int(sum(near[a:b]))
            observed = is_event(count, any(t in rainy for t in times[a:b]))
            when = lambda s: datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            rows.append({
                "product": kind, "cycle": f"{cycle:%Y-%m-%dT%HZ}",
                "start": when(start), "end": when(end),
                "lead_h": round((end - cycle.timestamp()) / 3600),
                "probability": round(probability, 1), "strikes_20km": count,
                "observed": int(observed), "result": score(probability, observed),
                "forecast_day": forecast_day(kind, cycle.timestamp(), start, end),
                "nearby": int(not observed and sum(every[a:b]) >= MIN_STRIKES),
                "period": "public" if cycle >= PRODUCTION else "pre-production"})
    if not rows:
        print("no pairs yet")
        return
    with open(DATA / "pairs.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    print(f"{len(rows)} pairs written to data/pairs.csv")
    print("\nForecast day 1 only (usable on arrival):")
    names = ["hit", "miss", "false alarm", "correct quiet"]
    print(f"{'product':12}{'period':16}" + "".join(f"{n:>15}" for n in names) + f"{'days':>7}")
    for kind in HOURS:
        for period in ("pre-production", "public"):
            subset = [r for r in rows if r["product"] == kind and r["period"] == period
                      and r["forecast_day"] == 1]
            if subset:
                tally = Counter(r["result"] for r in subset)
                days = len({r["end"][:10] for r in subset})
                print(f"{kind:12}{period:16}" + "".join(f"{tally[n]:>15}" for n in names) + f"{days:>7}")


if __name__ == "__main__":
    main()
