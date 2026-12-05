#!/usr/bin/env python3
"""Check suspect detector strikes against GOES GLM flashes (see GLM_CHECK.md).

    python3 glm_check.py --control          biggest storm; should be 'confirmed'
    python3 glm_check.py                    days with 1-2 strikes within 20 km
    python3 glm_check.py --day YYYY-MM-DD   one convective day
    python3 glm_check.py --list             show cases and size, download nothing

Whole-disk files are downloaded, the CONUS flashes kept in data/glm/conus/, and
the original discarded. Needs `ncdump`. The station location is used locally
only. Results go to data/glm_check.csv; rows already there are skipped.
"""
import argparse
import csv
import gzip
import json
import math
import re
import sqlite3
import subprocess
import tempfile
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pair

VERSION = "1"
BUCKET = "https://noaa-goes19.s3.amazonaws.com"
CACHE = pair.DATA / "glm" / "conus"
RESULTS = pair.DATA / "glm_check.csv"
CONUS = (20.0, 55.0, -130.0, -60.0)   # south, north, west, east
MARGIN = 120                          # seconds added around the 5-minute row
FIELDS = ["convective_day", "row_end_utc", "detector_strikes", "detector_miles", "label",
          "nearest_km", "flashes_20km", "flashes_40km", "files_read", "files_expected",
          "temp_f", "humidity", "pm25", "satellite", "version"]


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "glm-check/" + VERSION})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def keys_between(start, end):
    """(key, size) for files whose start time falls in [start, end)."""
    found = []
    hour = start.replace(minute=0, second=0)
    while hour < end:
        prefix = f"GLM-L2-LCFA/{hour:%Y/%j/%H}/"
        query = urllib.parse.urlencode({"list-type": 2, "prefix": prefix})
        xml = fetch(f"{BUCKET}/?{query}").decode()
        for key, size in re.findall(r"<Key>([^<]+)</Key>.*?<Size>(\d+)</Size>", xml):
            m = re.search(r"_s(\d{13})", key)
            when = datetime.strptime(m[1], "%Y%j%H%M%S").replace(tzinfo=timezone.utc)
            if start <= when < end:
                found.append((key, int(size)))
        hour += timedelta(hours=1)
    return found


def ncdump_values(text, name):
    m = re.search(rf"^ {name} = (.*?) ;", text.split("\ndata:", 1)[1], re.S | re.M)
    if not m:
        return []   # a file with no flashes has no values
    return [None if v.strip() == "_" else float(v) for v in m[1].split(",")]


def parse_flashes(data):
    """[(lat, lon)] of good-quality CONUS flashes in one downloaded file."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "glm.nc"
        raw.write_bytes(data)
        text = subprocess.run(
            ["ncdump", "-p", "9,17", "-v", "flash_lat,flash_lon,flash_quality_flag", str(raw)],
            capture_output=True, text=True, check=True).stdout
    s, n, w, e = CONUS
    return [(la, lo) for la, lo, q in zip(*(ncdump_values(text, v) for v in
            ("flash_lat", "flash_lon", "flash_quality_flag")))
            if q == 0 and la is not None and lo is not None and s <= la <= n and w <= lo <= e]


def conus_flashes(key):
    """[(lat, lon)] of CONUS flashes in one file, cached."""
    cached = CACHE / (Path(key).stem + ".csv.gz")
    if not cached.exists():
        flashes = parse_flashes(fetch(f"{BUCKET}/{key}"))
        CACHE.mkdir(parents=True, exist_ok=True)
        part = cached.with_suffix(".part")
        with gzip.open(part, "wt") as f:
            f.writelines(f"{la:.4f},{lo:.4f}\n" for la, lo in flashes)
        part.replace(cached)
    with gzip.open(cached, "rt") as f:
        return [tuple(map(float, line.split(","))) for line in f]


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def cases(args):
    """Detector rows to check: dicts with day, end time, strikes and weather."""
    records = {}
    db = sqlite3.connect(f"file:{pair.DATA / 'station.db'}?mode=ro", uri=True)
    for table in ("obs_hyperlocal", "obs"):
        for ms, text in db.execute(f"SELECT dateutc, record FROM {table}"):
            records[ms // 1000] = json.loads(text)
    days = {}
    for t, n in zip(*pair.strikes()):
        day = datetime.fromtimestamp(t - 1 - 12 * 3600, timezone.utc).date()
        days.setdefault(day, []).append((t, int(n)))
    if args.control:
        top = max(days, key=lambda d: sum(n for _, n in days[d]))   # the biggest storm on record
        rows = sorted(days[top], key=lambda x: -x[1])[:3]
        chosen = [(top, t, n) for t, n in rows]
    else:
        wanted = [args.day] if args.day else [
            d for d, v in sorted(days.items()) if 1 <= sum(n for _, n in v) <= args.max_strikes]
        chosen = [(d, t, n) for d in wanted for t, n in days.get(d, []) if n]
    for day, t, n in chosen:
        r = records[t]
        first = lambda *names: next((r[k] for k in names if r.get(k) is not None), "")
        yield {"convective_day": day.isoformat(), "time": t, "detector_strikes": n,
               "detector_miles": first("lightning_distance"),
               "temp_f": first("tempf", "temperature"),
               "humidity": first("humidity", "relative_humidity"), "pm25": first("pm25")}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--day", type=date.fromisoformat)
    ap.add_argument("--max-strikes", type=int, default=2)
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    done = set()
    if RESULTS.exists():
        with open(RESULTS) as f:
            done = {r["row_end_utc"] for r in csv.DictReader(f) if r["label"] != "no data"}
    todo = []
    for case in cases(args):
        end = datetime.fromtimestamp(case.pop("time"), timezone.utc)
        case["row_end_utc"] = f"{end:%Y-%m-%dT%H:%M:%SZ}"
        if case["row_end_utc"] not in done:
            todo.append((case, end))
    print(f"{len(todo)} detector rows on {len({c['convective_day'] for c, _ in todo})} days to check"
          f" (about {len(todo) * 11} MB)", flush=True)
    if args.list or not todo:
        return

    here = pair.station_point()
    for case, end in todo:
        start, stop = end - timedelta(seconds=300 + MARGIN), end + timedelta(seconds=MARGIN)
        expected = int((stop - start).total_seconds() // 20)
        distances, read = [], 0
        try:
            for key, _ in keys_between(start, stop):
                distances += [km(here, flash) for flash in conus_flashes(key)]
                read += 1
        except (OSError, subprocess.CalledProcessError) as e:
            print(f"{case['row_end_utc']}: {type(e).__name__}", flush=True)
        near = sum(d <= 20 for d in distances)
        wide = sum(d <= 40 for d in distances)
        complete = read >= 0.9 * expected
        label = ("confirmed" if near else "no data" if not complete
                 else "nearby" if wide else "unsupported")
        case.update(label=label, nearest_km=f"{min(distances):.0f}" if distances else "",
                    flashes_20km=near, flashes_40km=wide, files_read=read,
                    files_expected=expected, satellite="GOES-19", version=VERSION)
        rows = []
        if RESULTS.exists():   # a re-checked row replaces its earlier result
            with open(RESULTS) as f:
                rows = [r for r in csv.DictReader(f) if r["row_end_utc"] != case["row_end_utc"]]
        part = RESULTS.with_suffix(".part")
        with open(part, "w", newline="") as f:
            writer = csv.DictWriter(f, FIELDS)
            writer.writeheader()
            writer.writerows(rows + [case])
        part.replace(RESULTS)
        print(f"{case['row_end_utc']} detector {case['detector_strikes']}: {label}"
              f" (GLM within 20 km: {near}, within 40 km: {wide}, files {read}/{expected})", flush=True)


if __name__ == "__main__":
    main()
