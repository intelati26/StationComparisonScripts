#!/usr/bin/env python3
"""Progress monitor for the verification program. Local only: no network.

Prints a report and writes it to PROGRESS.md. Archive figures are measured from
disk. Build and question statuses are the tables below: edit them as work lands.
"""
import json
import re
import sqlite3
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from statistics import median
from pathlib import Path

import stores

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
PRODUCTION = datetime(2026, 9, 18, 18)  # same cutoff as archive_refs.py
NAME = re.compile(r"(.+)_(\d{8}_\d{4})\.zarr$")

# (step, deliverable, done-when, status). IDs follow the design export.
BUILD = [
    ("S0", "Archive floor + event definition", "Both known",
     "done: REFSCT from 2026-04-02 12Z, public from 09-18 18Z; event = contour, lightning >= 10%"),
    ("S1", "Archiver (archive_refs.py)", "Second run fetches nothing already saved", "built; offline test: re-run and growing store (2026-12-03)"),
    ("S1.5", "Scheduled runs (cron)", "A scheduled run saves a new cycle", "installed, not yet observed"),
    ("S2", "Revision detection", "A revised file is noticed", "not started"),
    ("S3", "GRIB2 section 4 reader", "Prints event definition and duration", "checked once (2026-12-03): durations confirmed; no radius or CG in metadata"),
    ("S4", "Point extraction from stores", "Reproduces a known value",
     "grid layout and F04/F10 time matched the viewer by shape (2026-12-03); no point value (viewer shows none)"),
    ("--", "Station history import", "5-minute lightning rows loaded, gaps marked",
     "rows loaded; gaps not yet marked"),
    ("--", "Pairing table (BOUNDS.md output)", "One row per cycle and window",
     "pair.py: 1-h and 4-h; full-period left out"),
    ("--", "File catalog / journal (data/catalog.db)", "Every store and file listed with hash",
     "next, before packing"),
    ("--", "Pack finished days into one tar each", "Members verified, scripts read the tars",
     "planned, after backfill"),
    ("--", "Move into StationComparisonScripts (BOUNDS.md)", "Runs from the repo subfolder, no private files committed",
     "planned, after backfill"),
    ("--", "Scoring tests (test_pair.py)", "python3 -m unittest passes", "done: 14 tests"),
    ("--", "Reliability table (BINS.md)", "Updates with bins.py", "done"),
    ("--", "Performance diagram in the summary (BOUNDS.md)", "Drawn from the full pairs", "planned, after backfill"),
    ("--", "Grid scores against GLM (grid_scores.py)", "GRID.md from saved days", "done; re-run as GLM days arrive"),
    ("S5", "ladder.py", "Same input gives identical output", "later"),
    ("S6", "replay.py", "Two ladder versions compared", "later"),
    ("S7", "SPC outlook fetch", "Day 1-8 saved", "later"),
]

# (id, question, needs, status)
QUESTIONS = [
    ("V8", "How many lightning days per year at the station?", "station history", "not started"),
    ("V1", "Does the 1-h 10% contour come before the first strike?", "pairing table", "not started"),
    ("V2", "Full-period >= 40% days with no 1-h hour >= 20%?", "pairing table", "not started"),
    ("V4", "Are threshold crossings spikes or plateaus?", "point extraction", "not started"),
    ("V9", "How does the detector compare with GOES GLM?", "GLM data", "later"),
    ("--", "GLM flashes within 20 km as a second source", "GLM data", "later"),
    ("V10", "Does peak gust follow the last flash?", "station history", "later"),
    ("V3", "Did the dawn 4-h product flag loss days?", "event journal", "later"),
    ("V5", "Which LightningCast version is the placefile?", "LightningCast", "later"),
    ("V6", "Which REFSCT threshold matches HREFCT 20%?", "parallel-run files", "later"),
    ("V7", "When does each REFSCT product arrive?", "arrival times, from 2026-09-18 18Z", "collecting (see Arrival times)"),
]


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return lines


def archive():
    cycles, gaps, partial, newest_write = defaultdict(list), defaultdict(int), 0, 0.0
    early = defaultdict(int)
    for store in stores.stores(DATA / "refs"):
        m = NAME.match(store.name)
        if not m:
            continue
        done = store / ".complete"
        if not done.exists():
            partial += 1
            continue
        kind, stamp = m.groups()
        cycles[kind].append(datetime.strptime(stamp, "%Y%m%d_%H%M"))
        early[kind] += cycles[kind][-1] < PRODUCTION
        gaps[kind] += bool(json.loads(done.read_text())["missing"])
        newest_write = max(newest_write, done.stat().st_mtime)
    rows = [(k, len(v), early[k], f"{min(v):%Y-%m-%d %HZ}", f"{max(v):%Y-%m-%d %HZ}", gaps[k])
            for k, v in sorted(cycles.items())]
    size = sum(f.stat().st_size for f in DATA.rglob("*") if f.is_file())
    out = table(["product", "stores", "before 09-18 18Z", "oldest", "newest", "with missing chunks"], rows)
    out += ["", f"- Size on disk: {size / 1e6:.0f} MB (file contents)",
            f"- Unfinished stores: {partial}"]
    if newest_write:
        age = (datetime.now().timestamp() - newest_write) / 60
        out.append(f"- Last store finished: {age:.0f} minutes ago")
    return out


def arrivals():
    lags = defaultdict(list)
    for store in stores.stores(DATA / "refs"):
        stamp_file = store / ".arrival"
        m = NAME.match(store.name)
        if not m or not stamp_file.exists():
            continue
        cycle = datetime.strptime(m[2], "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
        if cycle.replace(tzinfo=None) >= PRODUCTION:
            arrived = parsedate_to_datetime(stamp_file.read_text())
            lags[m[1]].append((arrived - cycle).total_seconds() / 3600)
    if not lags:
        return ["None recorded yet."]
    rows = [(k, len(v), f"{median(v):.1f}", f"{min(v):.1f}", f"{max(v):.1f}")
            for k, v in sorted(lags.items())]
    return table(["product", "cycles", "median hours after cycle", "min", "max"], rows)


def first_hours():
    """Hours from cycle to the first and last forecast-hour file, per store."""
    spans = defaultdict(list)
    for store in stores.stores(DATA / "refs"):
        times = store / ".times"
        m = NAME.match(store.name)
        if not m or not times.exists() or not (store / ".complete").exists():
            continue
        cycle = datetime.strptime(m[2], "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
        lags = [(parsedate_to_datetime(stamp) - cycle).total_seconds() / 3600
                for key, stamp in (l.split("\t") for l in times.read_text().splitlines())
                if "_prob/" in key]
        if lags:
            spans[m[1]].append((min(lags), max(lags)))
    if not spans:
        return ["No per-forecast-hour times recorded yet."]
    rows = [(k, len(v), f"{median(a for a, _ in v):.1f}", f"{median(b for _, b in v):.1f}")
            for k, v in sorted(spans.items())]
    return table(["product", "cycles", "first file, median hours", "last file, median hours"], rows)


def station():
    db_path = DATA / "station.db"
    if not db_path.exists():
        return ["No station database yet."]
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = []
    for name, in db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'obs%' ORDER BY name"):
        n, first, last = db.execute(f'SELECT COUNT(*), MIN(dateutc), MAX(dateutc) FROM "{name}"').fetchone()
        day = lambda ms: f"{datetime.fromtimestamp(ms / 1000, timezone.utc):%Y-%m-%d %H:%MZ}"
        rows.append((name, n, day(first) if n else "-", day(last) if n else "-"))
    return table(["table", "rows", "oldest", "newest"], rows)


def command(args):
    try:
        return subprocess.run(args, capture_output=True, text=True).stdout
    except OSError:
        return ""


def health():
    running = bool(command(["pgrep", "-f", r"python3 -u archive_refs\.py"]).strip())
    jobs = [l for l in command(["crontab", "-l"]).splitlines()
            if "archive_refs.py" in l and not l.startswith("#")]
    out = [f"- Archiver running now: {'yes' if running else 'no'}",
           f"- Cron entries for it: {len(jobs)}"]
    if (DATA / "PAUSE_UNTIL").exists():
        out.append(f"- Pause file: until {(DATA / 'PAUSE_UNTIL').read_text().strip()}")
    for name in ("archive.log", "cron.log"):
        log = DATA / name
        if log.exists():
            lines = log.read_text(errors="replace").splitlines()
            bad = [l for l in lines if "giving up" in l or l.startswith("stopped")]
            out.append(f"- {name}: {len(bad)} failure lines")
            if bad:
                out.append(f"  - latest: `{bad[-1][:150]}`")
    return out


def main():
    report = ["# Verification program progress", "",
              f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%MZ} by `progress.py`.",
              "", "## Archive (measured)", "", *archive(),
              "", "## Arrival times (V7, from 2026-09-18 18Z only)", "", *arrivals(),
              "", "Per forecast hour:", "", *first_hours(),
              "", "## Station data (measured)", "", *station(),
              "", "## Collector health (measured)", "", *health(),
              "", "## Build steps (hand-maintained)", "",
              *table(["step", "deliverable", "done when", "status"], BUILD),
              "", "## Verification questions (hand-maintained)", "",
              *table(["id", "question", "needs", "status"], QUESTIONS), ""]
    text = "\n".join(report)
    (HERE / "PROGRESS.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
