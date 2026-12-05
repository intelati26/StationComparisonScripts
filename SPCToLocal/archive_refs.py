#!/usr/bin/env python3
"""Mirror SPC's rolling REFSCT / GREFS Zarr stores as raw bytes (stdlib only).

Each store is saved whole (full CONUS grid) as a normal Zarr v2 directory under
data/refs/YYYY/MM/DD/; once a run is complete and settled its folders are packed
into run_HH.tar there (see stores.py). Safe to re-run: saved chunks are skipped. SPC adds
forecast hours while a run arrives, so a store saved before it was SETTLE old is
checked again on later runs until one check happens after that age.
Oldest cycles are fetched first, because they drop off first.
"""
import argparse
import fcntl
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path

import stores

BASE = "https://www.spc.noaa.gov/exper/refs/data"
KINDS = ["refsct-1hr", "refsct-4hr", "refsct-full", "grefs-4hr", "grefs-24hr",
         "grefs-tl-4hr", "grefs-tl-24hr"]
ROOT = Path(__file__).resolve().parent / "data" / "refs"
# Oldest cycle to try per product family (UTC). REFSCT goes back as far as the
# server answers (nothing found on 2026-02-06); GREFS from the viewer's start;
# time-lagged GREFS (the earlier version of a run) only from when it was added.
START = {"refsct": "2026-02-01T00", "grefs": "2026-09-18T18",
         "grefs-tl": "2026-12-03T00"}
MIN_INTERVAL = 0.5  # seconds between requests, across all threads: be kind to SPC
MAX_FAILURES = 5    # consecutive failed stores before giving up for this run
PAUSE = ROOT.parent / "PAUSE_UNTIL"  # optional file holding a UTC ISO time
_turn, _next = threading.Lock(), 0.0
# Viewer start. Older stores may be pre-production, so arrival times are only
# recorded from here on.
PRODUCTION = datetime(2026, 9, 18, 18, tzinfo=timezone.utc)
SETTLE = stores.SETTLE         # younger stores may still be filling in


class Blocked(Exception):
    """The server is refusing us; stop rather than keep asking."""


def wait_turn():
    global _next
    with _turn:
        time.sleep(max(0.0, _next - time.monotonic()))
        _next = time.monotonic() + MIN_INTERVAL


def get(url, method="GET", headers=None):
    """Return the bytes, or None for 404. Retries temporary failures."""
    req = urllib.request.Request(url, headers={"User-Agent": "refs-archiver/0.1"}, method=method)
    for attempt in range(4):
        wait_turn()
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if headers is not None:
                    headers["Last-Modified"] = r.headers.get("Last-Modified")
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429):
                raise Blocked(f"HTTP {e.code} for {url}")
            err = e
        except OSError as e:
            err = e
        time.sleep(10 * 2 ** attempt)
    raise OSError(f"giving up on {url}: {err}")


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def chunk_keys(meta):
    for name, spec in meta.items():
        if not name.endswith("/.zarray"):
            continue
        var = name.rsplit("/", 1)[0]
        sep = spec.get("dimension_separator", ".")
        counts = [math.ceil(s / c) for s, c in zip(spec["shape"], spec["chunks"])]
        for idx in product(*map(range, counts)):
            yield f"{var}/{sep.join(map(str, idx)) or '0'}"


def record_arrival(dest, headers):
    """Keep the server's Last-Modified for .zmetadata (verification question V7)."""
    if headers.get("Last-Modified"):
        save(dest / ".arrival", headers["Last-Modified"].encode())


def note_time(dest, key, headers):
    """Append a chunk's server Last-Modified to the store's .times file."""
    if headers.get("Last-Modified"):
        with open(dest / ".times", "a") as f:
            f.write(f"{key}\t{headers['Last-Modified']}\n")


def fill_times(url, dest, cycle):
    """Ask (HEAD only) for forecast-hour times missing from an already saved store."""
    if cycle < PRODUCTION:
        return
    times = dest / ".times"
    known = {l.split("\t")[0] for l in times.read_text().splitlines()} if times.exists() else set()
    for chunk in sorted(dest.glob("*_prob/[0-9]*")):
        key = f"{chunk.parent.name}/{chunk.name}"
        if key not in known and not key.endswith(".part"):
            headers = {}
            if get(f"{url}/{key}", "HEAD", headers) is not None:
                note_time(dest, key, headers)


def mirror(kind, cycle, pool):
    """Return 'done', 'have', 'absent' or 'partial'."""
    name = f"{kind}_{cycle:%Y%m%d_%H}00.zarr"
    url = f"{BASE}/{cycle:%Y/%m/%d}/{name}"
    dest = ROOT / f"{cycle:%Y/%m/%d}" / name
    if stores.packed(dest.parent, name):   # settled and verified into its run tar
        return "have"
    wanted = cycle >= PRODUCTION and not (dest / ".arrival").exists()
    headers = {}
    done = dest / ".complete"
    info = json.loads(done.read_text()) if done.exists() else None
    unsettled = info is not None and datetime.fromisoformat(
        info.get("checked_utc", info["fetched_utc"])) - cycle < SETTLE
    if info is not None and not unsettled:
        if wanted and get(f"{url}/.zmetadata", "HEAD", headers) is not None:
            record_arrival(dest, headers)
        fill_times(url, dest, cycle)
        return "have"
    checked = datetime.now(timezone.utc)
    raw = get(f"{url}/.zmetadata", headers=headers)
    if raw is None:
        return "have" if info else "absent"
    saved = dest / ".zmetadata"
    if info and saved.exists() and saved.read_bytes() == raw:
        fill_times(url, dest, cycle)
        info["checked_utc"] = checked.isoformat(timespec="seconds")
        save(done, json.dumps(info).encode())
        return "have"
    meta = json.loads(raw)["metadata"]
    old = json.loads(saved.read_bytes())["metadata"] if saved.exists() else {}
    # a grown array with several leads per chunk has stale chunks: fetch those again
    stale = {key.rsplit("/", 1)[0] for key, spec in meta.items()
             if key.endswith("/.zarray") and key in old
             and old[key]["shape"] != spec["shape"] and spec["chunks"][0] > 1}
    if wanted:
        record_arrival(dest, headers)
    for key, value in meta.items():
        # keys come from the server: never let one escape the store directory
        if ".." in key or key.startswith("/"):
            raise OSError(f"unsafe key in {url}: {key}")
        save(dest / key, json.dumps(value).encode())

    def one(key):
        # an empty file is not a chunk: SPC has served a few, so ask again
        have = (dest / key).is_file() and (dest / key).stat().st_size
        if have and key.rsplit("/", 1)[0] not in stale:
            return None
        seen = {}
        data = get(f"{url}/{key}", headers=seen)
        if not data:   # 404, or "found" with no bytes
            if data is not None:
                print(f"  empty at SPC, skipped: {name}/{key}", flush=True)
            return key
        # note the time before saving the chunk, so a saved chunk always has one
        if cycle >= PRODUCTION:
            note_time(dest, key, seen)
        save(dest / key, data)
        return None

    missing = [k for k in pool.map(one, list(chunk_keys(meta))) if k]
    if missing and datetime.now(timezone.utc) - cycle < SETTLE:
        return "partial"
    # written after the chunks, so an interrupted refresh is noticed next time
    save(saved, raw)
    save(done, json.dumps({
        "fetched_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "missing": missing,
    }).encode())
    return "done"


def family(kind):
    """START key for a product: its name without the window."""
    return kind.rsplit("-", 1)[0]


def strike_cycles():
    """Cycles that forecast any convective day (12Z-12Z) with a detector event.

    For day D: every cycle from D-1 00Z to D+1 06Z.
    """
    import pair  # needs data/station.db
    totals, wet, rainy = {}, set(), pair.rainy_strikes()
    for t, n in zip(*pair.strikes()):
        day = datetime.fromtimestamp(t - 1 - 12 * 3600, timezone.utc).replace(
            hour=0, minute=0, second=0)
        totals[day] = totals.get(day, 0) + n
        if t in rainy:
            wet.add(day)
    return {day + timedelta(hours=h) for day, n in totals.items()
            if pair.is_event(n, day in wet) for h in range(-24, 36, 6)}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", help="override all start cycles, UTC, as YYYY-MM-DDTHH")
    ap.add_argument("--days", type=int, help="only look this many days back (for scheduled runs)")
    ap.add_argument("--from", dest="resume", help="resume the walk here, UTC, YYYY-MM-DDTHH; "
                    "unlike --start, products still begin at their own dates")
    ap.add_argument("--end", help="stop before this cycle, UTC, as YYYY-MM-DDTHH")
    ap.add_argument("--strike-days", action="store_true", help="only cycles covering days with lightning")
    ap.add_argument("--workers", type=int, default=1, help="parallel downloads")
    ap.add_argument("--interval", type=float, default=MIN_INTERVAL,
                    help="seconds between requests; scheduled runs keep the default")
    args = ap.parse_args()
    globals()["MIN_INTERVAL"] = max(0.25, args.interval)   # never above 4 a second

    ROOT.mkdir(parents=True, exist_ok=True)
    if PAUSE.exists():
        until = datetime.fromisoformat(PAUSE.read_text().strip())
        if datetime.now(timezone.utc) < until:
            print(f"paused until {until.isoformat()}")
            return
    recent_pause = ROOT.parent / "PAUSE_RECENT_UNTIL"   # holds back --days runs only
    if args.days and recent_pause.exists():
        until = datetime.fromisoformat(recent_pause.read_text().strip())
        if datetime.now(timezone.utc) < until:
            print(f"scheduled fetches paused until {until.isoformat()}")
            return
    lock = open(ROOT / ".lock", "w")
    try:
        # recent runs (--days) wait their turn, between HREF model runs if need be
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if args.days else fcntl.LOCK_NB))
    except BlockingIOError:
        sys.exit("another run is already active")

    now = datetime.now(timezone.utc)
    starts = {name: datetime.strptime(args.start or default, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
              for name, default in START.items()}
    if any(s.hour % 6 for s in starts.values()):
        sys.exit("--start hour must be 00, 06, 12 or 18")
    if args.days:
        recent = now - timedelta(days=args.days)
        recent = recent.replace(hour=recent.hour // 6 * 6, minute=0, second=0, microsecond=0)
        starts = {name: max(start, recent) for name, start in starts.items()}
    wanted = strike_cycles() if args.strike_days else None
    end = (datetime.strptime(args.end, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
           if args.end else None)
    tally, failed, streak = {}, 0, 0
    cycle = min(starts.values())
    if args.resume:
        cycle = max(cycle, datetime.strptime(args.resume, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc))
    with ThreadPoolExecutor(args.workers) as pool:
        while cycle <= now and (end is None or cycle < end):
            if wanted is not None and cycle not in wanted:
                cycle += timedelta(hours=6)
                continue
            kinds = [k for k in KINDS if cycle >= starts[family(k)]]
            results = []
            for kind in kinds:
                try:
                    results.append(mirror(kind, cycle, pool))
                    streak = 0
                except Blocked as e:
                    sys.exit(f"stopped: {e}")
                except (OSError, ValueError, KeyError) as e:
                    results.append("error")
                    failed += 1
                    streak += 1
                    print(f"{cycle:%Y-%m-%d %H}Z {kind}: {e}", flush=True)
                    if streak >= MAX_FAILURES:
                        sys.exit("stopped: repeated failures, try again later")
            for r in results:
                tally[r] = tally.get(r, 0) + 1
            if any(r not in ("absent", "have") for r in results):
                print(f"{cycle:%Y-%m-%d %H}Z " + " ".join(
                    f"{k}={r}" for k, r in zip(kinds, results)), flush=True)
            if "error" not in results and now - cycle >= SETTLE:
                try:
                    stores.pack_run(ROOT, cycle)   # one tar per finished run
                except (OSError, ValueError, KeyError) as e:
                    print(f"{cycle:%Y-%m-%d %H}Z not packed, folders kept: {e}", flush=True)
            if not args.days:   # long runs let a waiting recent run in
                fcntl.flock(lock, fcntl.LOCK_UN)
                time.sleep(1)
                fcntl.flock(lock, fcntl.LOCK_EX)
            cycle += timedelta(hours=6)
    print("finished:", tally)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
