#!/usr/bin/env python3
"""Download Ambient Weather 5-minute history into SQLite (stdlib only).

Every field the station reports is kept, as the original JSON record.
Keys are read from the hyperlocal project's .env (never put them on the command
line): AMBIENT_API_KEY, AMBIENT_APP_KEY and AMBIENT_STATION_MAC. The values are
only sent to Ambient and are not copied anywhere.

Each run first catches up on new rows, then continues the backfill until the
server has nothing older. Safe to stop and re-run.
"""
import fcntl
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://rt.ambientweather.net/v1/devices"
DATA = Path(__file__).resolve().parent / "data"
ENV = Path(__file__).resolve().parent.parent / "hyperlocal" / ".env"
DB = DATA / "station.db"
PAGE = 288          # API maximum: one day of 5-minute rows
INTERVAL = 1.5      # seconds between requests (the API allows about 1 per second)
DAY_MS = 86_400_000
GIVE_UP_DAYS = 30   # this many empty days in a row is the start of the record


def config():
    if not ENV.exists():
        sys.exit(f"missing {ENV}; see the top of this script for its contents")
    pairs = (l.strip().removeprefix("export ").split("=", 1) for l in ENV.read_text().splitlines()
             if "=" in l and not l.lstrip().startswith("#"))
    cfg = {k.strip(): v.strip().strip("\"'") for k, v in pairs}
    for need in ("AMBIENT_API_KEY", "AMBIENT_APP_KEY"):
        if not cfg.get(need):
            sys.exit(f"{need} is not set in {ENV}")
    return cfg


def get_json(path, cfg, **params):
    """GET an API path. Error messages never include the URL, which holds keys."""
    query = urllib.parse.urlencode({
        "apiKey": cfg["AMBIENT_API_KEY"],
        "applicationKey": cfg["AMBIENT_APP_KEY"], **params})
    for attempt in range(5):
        time.sleep(INTERVAL)
        try:
            with urllib.request.urlopen(f"{API}{path}?{query}", timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit(f"HTTP {e.code}: check the keys in {ENV}")
            problem = f"HTTP {e.code}"
        except (OSError, ValueError) as e:
            problem = type(e).__name__
        time.sleep(5 * 2 ** attempt)
    sys.exit(f"giving up after repeated failures ({problem})")


def store(db, rows):
    """Insert rows not already held; return how many were new."""
    before = db.total_changes
    db.executemany("INSERT OR IGNORE INTO obs VALUES (?, ?)",
                   [(int(r["dateutc"]), json.dumps(r, sort_keys=True)) for r in rows])
    db.commit()
    return db.total_changes - before


def walk_back(db, fetch, end, stop_at=None):
    """Page backwards from `end` (ms) until `stop_at` or the start of the record.

    An empty answer may be an outage, not the start: step back a day and ask
    again. Returns (new rows, True if the server had nothing older).
    """
    added = empty = 0
    while True:
        rows = fetch(end)
        if not rows:
            empty += 1
            end = (int(time.time() * 1000) if end is None else end) - DAY_MS
            if stop_at is not None and end <= stop_at:
                return added, False
            if stop_at is None and empty >= GIVE_UP_DAYS:
                return added, True
            continue
        empty = 0
        added += store(db, rows)
        oldest = min(int(r["dateutc"]) for r in rows)
        if stop_at is not None and oldest <= stop_at:
            return added, False
        if end is not None and oldest > end:
            sys.exit("server did not page backwards; stopping")
        end = oldest - 1
        print(f"  back to {when(oldest)} (+{added} rows)", flush=True)


def when(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def sync(db, fetch):
    db.execute("CREATE TABLE IF NOT EXISTS obs (dateutc INTEGER PRIMARY KEY, record TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    added = 0
    newest = db.execute("SELECT MAX(dateutc) FROM obs").fetchone()[0]
    if newest is not None:
        # "gap_end"/"gap_stop" survive an interrupted catch-up, so no hole is left
        pending = dict(db.execute("SELECT key, value FROM meta WHERE key = 'catchup_from'"))
        stop_at = int(pending.get("catchup_from", newest))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('catchup_from', ?)", (str(stop_at),))
        db.commit()
        added += walk_back(db, fetch, None, stop_at)[0]
        db.execute("DELETE FROM meta WHERE key = 'catchup_from'")
        db.commit()
    if not db.execute("SELECT 1 FROM meta WHERE key = 'backfill_done'").fetchone():
        oldest = db.execute("SELECT MIN(dateutc) FROM obs").fetchone()[0]
        n, exhausted = walk_back(db, fetch, None if oldest is None else oldest - 1)
        added += n
        if exhausted and db.execute("SELECT 1 FROM obs").fetchone():
            db.execute("INSERT OR REPLACE INTO meta VALUES ('backfill_done', '1')")
            db.commit()
    return added


def main():
    DATA.mkdir(exist_ok=True)
    lock = open(DATA / ".ambient.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another run is already active")
    cfg = config()
    mac = cfg.get("AMBIENT_STATION_MAC")
    if not mac:
        devices = get_json("", cfg)
        if len(devices) != 1:
            macs = ", ".join(d["macAddress"] for d in devices) or "none"
            sys.exit(f"set AMBIENT_STATION_MAC in {ENV}; devices found: {macs}")
        mac = devices[0]["macAddress"]

    def fetch(end):
        extra = {} if end is None else {"endDate": end}
        return get_json(f"/{urllib.parse.quote(mac)}", cfg, limit=PAGE, **extra)

    db = sqlite3.connect(DB)
    added = sync(db, fetch)
    total, first, last = db.execute("SELECT COUNT(*), MIN(dateutc), MAX(dateutc) FROM obs").fetchone()
    span = f"{when(first)} to {when(last)}" if total else "no data"
    print(f"added {added}; holding {total} rows, {span}")


if __name__ == "__main__":
    main()
