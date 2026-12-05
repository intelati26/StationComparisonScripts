#!/usr/bin/env python3
"""Fill GOES GLM flashes for whole convective days (12Z-12Z), in priority order.

    python3 glm_backfill.py --list     show the queue, download nothing
    python3 glm_backfill.py            run until done or the size cap
    python3 glm_backfill.py --all      then every other day too (priority 3)
    python3 glm_backfill.py --report   rebuild data/glm_days.csv from saved hours

Priority 1: days the detector had a strike within 20 km (check strikes and how
long they lasted). Priority 2: days with no such strike where REFSCT (any window)
or HREF thunder (4- or 24-hour images) showed >= 10% at the station at any lead
(look for missed lightning). The queue
is rebuilt after each day, so days appear as the forecast backfill grows.

CONUS flashes are kept, one file per UTC hour: data/glm/hours/YYYYMMDDHH.csv.gz
with "file start (epoch s),lat,lon". Originals are discarded. Resumable: a saved
hour is never fetched again. The station location is used locally only.

Downloading and processing run in separate threads. Each download thread keeps
one connection open, and the next hour downloads while this one is processed.
"""
import argparse
import contextlib
import csv
import fcntl
import gzip
import http.client
import io
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import glm_check as g
import href_station
import pair

HOURS = pair.DATA / "glm" / "hours"
SUMMARY = pair.DATA / "glm_days.csv"
FIRST = date(2025, 11, 20)     # first detector value; REFSCT starts 2026-04-02
MIN_FREE_GB = 20
# seconds to wait after each failed try of an hour; stop when they run out
WAITS = (30, 60, 120, 240, 480, 900, 900, 900)
FIELDS = ["convective_day", "priority", "detector_strikes_20km", "glm_flashes_20km",
          "glm_flashes_40km", "detector_first_utc", "detector_last_utc",
          "glm_first_20km_utc", "glm_last_20km_utc", "hours_saved", "files_missing"]


def day_of(t):
    return datetime.fromtimestamp(t - 1 - 12 * 3600, timezone.utc).date()


def station_days():
    """{day: (nearby strikes, 5-minute rows, first strike s, last strike s)}"""
    days = {}
    for t, n in zip(*pair.strikes()):
        total, rows, first, last = days.get(day_of(t), (0, 0, None, None))
        if n:
            first, last = first or t, t
        days[day_of(t)] = (total + n, rows + 1, first, last)
    return days


def queue(every=False):
    """[(priority, day)] for finished days, priority 1 before 2 (then 3 if every)."""
    with contextlib.redirect_stdout(io.StringIO()):
        pair.main()
    forecast = set()
    with open(pair.DATA / "pairs.csv") as f:
        for r in csv.DictReader(f):
            if float(r["probability"]) >= pair.THRESHOLD:
                end = datetime.strptime(r["end"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
                forecast.add(day_of(end.timestamp()))
    forecast |= {d for d, reached in href_station.days().items() if reached}
    seen = station_days()
    newest = day_of(time.time()) - timedelta(days=1)
    days = {d: v for d, v in seen.items() if FIRST <= d <= newest}
    first = sorted((d for d, v in days.items() if v[0] >= 2)) + \
        sorted(d for d, v in days.items() if v[0] == 1)
    second = sorted(d for d, v in days.items() if v[0] == 0 and d in forecast)
    rest = []
    if every:   # whole-CONUS record: all other days, with or without station rows
        taken = set(first) | set(second)
        calendar = (FIRST + timedelta(days=n) for n in range((newest - FIRST).days + 1))
        rest = [d for d in calendar if d not in taken]
    return [(1, d) for d in first] + [(2, d) for d in second] + [(3, d) for d in rest]


def hours_of(day):
    start = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    return [start + timedelta(hours=h) for h in range(24)]


def path_of(hour):
    return HOURS / f"{hour:%Y%m%d%H}.csv.gz"


_local = threading.local()
AHEAD = 2   # hours downloading or waiting to be written


def download(key):
    """One file over this thread's kept-open connection."""
    host = g.BUCKET.split("//")[1]
    if getattr(_local, "conn", None) is None:
        _local.conn = http.client.HTTPSConnection(host, timeout=60)
    try:
        _local.conn.request("GET", "/" + key, headers={"User-Agent": "glm-check/" + g.VERSION})
        response = _local.conn.getresponse()
        data = response.read()
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        return data
    except (OSError, http.client.HTTPException):
        _local.conn.close()
        _local.conn = None
        raise


def process(key, data):
    start = datetime.strptime(key.split("_s")[1][:13], "%Y%j%H%M%S").replace(tzinfo=timezone.utc)
    return [f"{int(start.timestamp())},{la:.4f},{lo:.4f}\n" for la, lo in g.parse_flashes(data)]


EMPTY = "empty"


def fetch_file(item, workers):
    """Download one file and hand it to the processing threads."""
    key, size = item
    for attempt in range(3):
        try:
            data = download(key)
            if not data:   # the server's file has no bytes: note it and move on
                print(f"  empty at source, skipped: {key.rsplit('/', 1)[1]}", flush=True)
                return key, 0, EMPTY
            return key, size, workers.submit(process, key, data)
        except (OSError, http.client.HTTPException) as e:
            error = type(e).__name__
            time.sleep(5 * 2 ** attempt)
    print(f"  missing {key.rsplit('/', 1)[1]}: {error}", flush=True)
    return key, 0, None


def start_hour(hour, downloads, workers):
    keys = g.keys_between(hour, hour + timedelta(hours=1))
    return [downloads.submit(fetch_file, item, workers) for item in keys]


def save_hour(hour, started):
    """Write one started hour. Return bytes fetched. Raises if too much failed."""
    results, failed, empty, total = [], 0, 0, 0
    for future in started:
        key, size, work = future.result()
        total += size
        if work == EMPTY:
            empty += 1
            continue
        try:
            results.append(work.result() if work else None)
        except Exception as e:   # an unreadable file counts as missing
            print(f"  missing {key.rsplit('/', 1)[1]}: {type(e).__name__}", flush=True)
            results.append(None)
        failed += results[-1] is None
    if started and failed > 18:
        raise OSError("more than 10% of an hour failed; not saved")
    HOURS.mkdir(parents=True, exist_ok=True)
    part = path_of(hour).with_suffix(".part")
    with gzip.open(part, "wt") as f:
        f.write(f"# missing_files={failed + empty + max(0, 180 - len(started))}\n")
        for rows in results:
            f.writelines(rows or [])
    part.replace(path_of(hour))
    return total


def summarize(work):
    """Rewrite data/glm_days.csv for every queued day that has saved hours."""
    here = pair.station_point()
    seen = station_days()
    when = lambda s: f"{datetime.fromtimestamp(s, timezone.utc):%Y-%m-%d %H:%M}" if s else ""
    previous = {}
    if SUMMARY.exists():
        with open(SUMMARY) as f:
            previous = {r["convective_day"]: r for r in csv.DictReader(f)}
    for priority, day in work:
        saved = [path_of(h) for h in hours_of(day) if path_of(h).exists()]
        old = previous.get(day.isoformat())
        if not saved or (old and old["hours_saved"] == "24"):
            continue
        near, wide, missing = [], 0, 0
        for path in list(saved):
            try:
                with gzip.open(path, "rt") as f:
                    missing += int(f.readline().split("=")[1])
                    for line in f:
                        t, la, lo = line.split(",")
                        la, lo = float(la), float(lo)
                        if abs(la - here[0]) < 0.5 and abs(lo - here[1]) < 0.7:
                            d = g.km(here, (la, lo))
                            wide += d <= 40
                            if d <= 20:
                                near.append(int(t))
            except (OSError, EOFError, ValueError, IndexError) as e:
                print(f"  damaged, skipped: {path.name} ({type(e).__name__})", flush=True)
                saved.remove(path)
        total, _, first, last = seen.get(day, ("", 0, None, None))   # blank: no station data
        previous[day.isoformat()] = dict(zip(FIELDS, [
            day.isoformat(), priority, total if total == "" else int(total), len(near), wide, when(first), when(last),
            when(min(near, default=0)), when(max(near, default=0)), str(len(saved)), missing]))
    part = SUMMARY.with_suffix(".part")
    with open(part, "w", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        writer.writerows(previous[k] for k in sorted(previous))
    part.replace(SUMMARY)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--all", action="store_true", help="also days with no strike and under 10%%")
    ap.add_argument("--max-gb", type=float, default=150, help="download cap for this run")
    ap.add_argument("--max-hours", type=int, help="stop after this many hours (for a trial)")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    work = queue(args.all)
    todo = [(p, d) for p, d in work if not all(path_of(h).exists() for h in hours_of(d))]
    for p in (1, 2, 3) if args.all else (1, 2):
        days = sum(q == p for q, _ in todo)
        print(f"priority {p}: {days} days to fetch, about {days * 1.75:.0f} GB")
    if args.report:
        summarize(work)
    if args.list or args.report:
        return

    pair.DATA.joinpath("glm").mkdir(parents=True, exist_ok=True)
    lock = open(pair.DATA / "glm" / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another run is already active")

    fetched, hours, tried, failures = 0, 0, set(), 0
    with ThreadPoolExecutor(args.workers) as downloads, ThreadPoolExecutor(2) as workers:
        while True:
            try:
                work = queue(args.all)   # rebuilt each day: the forecast backfill adds days
            except Exception as e:   # keep going with the last good queue
                print(f"  queue not rebuilt ({type(e).__name__}: {e}); using the last one", flush=True)
            todo = [(p, d) for p, d in work if d not in tried
                    and not all(path_of(h).exists() for h in hours_of(d))]
            if not todo:
                break
            priority, day = todo[0]
            tried.add(day)
            began, size = time.monotonic(), 0
            left, started = [h for h in hours_of(day) if not path_of(h).exists()], {}
            for n, hour in enumerate(left):
                if fetched / 1e9 >= args.max_gb:
                    sys.exit(f"stopped: reached the {args.max_gb:g} GB cap")
                if shutil.disk_usage(pair.DATA).free / 1e9 < MIN_FREE_GB:
                    sys.exit("stopped: disk space is low")
                while True:   # a failed hour is tried again, waiting longer each time
                    try:
                        for ahead in left[n:n + AHEAD]:
                            if ahead not in started:
                                started[ahead] = start_hour(ahead, downloads, workers)
                        got = save_hour(hour, started.pop(hour))
                        failures = 0
                        break
                    except (OSError, http.client.HTTPException) as e:
                        started.pop(hour, None)
                        print(f"  {hour:%Y-%m-%d %H}Z: {e}", flush=True)
                        if failures >= len(WAITS):
                            sys.exit("stopped: repeated failures, try again later")
                        print(f"  waiting {WAITS[failures]} s before trying again", flush=True)
                        time.sleep(WAITS[failures])
                        failures += 1
                fetched += got
                size += got
                hours += 1
                if args.max_hours and hours >= args.max_hours:
                    summarize(work)
                    print(f"trial: {hours} h, {size / 1e6:.0f} MB in {time.monotonic() - began:.0f} s")
                    return
            try:
                summarize(work)
            except Exception as e:
                print(f"  summary not written ({type(e).__name__}: {e})", flush=True)
            print(f"{day} priority {priority}: {size / 1e9:.2f} GB in "
                  f"{(time.monotonic() - began) / 60:.1f} min, {fetched / 1e9:.1f} GB this run", flush=True)
    print("finished")


if __name__ == "__main__":
    main()
