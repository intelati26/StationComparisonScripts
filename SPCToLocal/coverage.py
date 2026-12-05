#!/usr/bin/env python3
"""Write coverage.csv: one row per convective day showing what is on disk (local only).

station_rows and strikes_20km cover the convective day, 12Z on that date to 12Z
the next. screen_count_local_day is the detector's own daily counter, all distances, for
the local calendar date (midnight to midnight), as the console shows it.

Forecast columns are by cycle date (00-18Z of that date).

Forecast columns count finished stores for that day's cycles (4 is a full day).
glm_hours is out of 24 for the convective day; glm_flashes_20km is filled once
all 24 are saved. glm_download_completed_utc is when the 24th hour was saved. notes is 1 when a day note is about that day (import_notes.py).
station_rows is out of 288. Newest day first. updated_utc is when the file was
written, repeated on every row so the table stays a plain CSV.
spc_download_completed_utc is filled only when all four cycles are saved (REFSCT 1h
and 4h; from 2026-09-19 also full-period and GREFS 4h and 24h); it is then when the
latest of them finished downloading. Before
2026-11-03 (HREF retirement) a date the archiver has passed is filled even if SPC
lacks some of it: absent then is final. A date with nothing at all stays blank.
From 2026-11-03, a passed date that is not all there reads "missing", to be checked
by hand (also in the HREF column).

HREF (not REFS) columns are also by run date, counting model runs out of 2 (00Z
and 12Z). A run counts once every hour asked for is saved or recorded as absent,
with at least one image. href-severe needs all seven severe products.
href_download_completed_utc is filled only when all four HREF columns, lightning
and severe, are 2, or, before 2026-11-03, once every image has been asked for and
some are absent; it is then when the date's latest image was saved.
Rows go back to 2025-11-18 whether or not anything is saved yet.

refsct_ge10 is by convective day: 1 if any REFSCT window at the station, at any
lead, showed 10% or more; 0 if the saved ones all showed less; blank if none is
saved. A 0 can still change while that day's forecasts are arriving. It does not
include HREF; hrefct_ge10 is the same for HREF 4- and 24-hour thunder (lightning
only, never severe).
"""
import re
from collections import Counter
import csv
import json
import math
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone

import archive_href
import href_station
import import_notes
import pair
import stores as refs_stores

KINDS = ["refsct-1hr", "refsct-4hr", "refsct-full", "grefs-4hr", "grefs-24hr",
         "grefs-tl-4hr", "grefs-tl-24hr"]
FIRST = date(2025, 11, 18)  # as far back as HREF is fetched; REFSCT starts 2026-04-02
OUT = pair.HERE / "coverage.csv"
RETIRED = date(2026, 11, 3)      # HREF ended: what is absent before this stays absent
ALL_PRODUCTS = date(2026, 9, 19)  # before this no full-period or GREFS found all day


def spc_complete(stores, day):
    """All four cycles of every product SPC offered for that date are saved."""
    kinds = ["refsct-1hr", "refsct-4hr"]
    if day >= ALL_PRODUCTS:
        kinds += ["refsct-full", "grefs-4hr", "grefs-24hr"]
    return all(stores[(k, day)] == 4 for k in kinds)


def passed():
    """The date of the archiver's latest logged cycle: earlier dates have been checked."""
    log = pair.DATA / "archive.log"
    found = re.findall(r"^(\d{4}-\d\d-\d\d) \d\dZ ", log.read_text() if log.exists() else "", re.M)
    return date.fromisoformat(found[-1]) if found else FIRST


def screen_counts():
    """Highest lightning_day counter per local calendar date (any distance)."""
    db = sqlite3.connect(f"file:{pair.DATA / 'station.db'}?mode=ro", uri=True)
    best = {}
    for table in ("obs_hyperlocal", "obs"):
        for ms, text in db.execute(f"SELECT dateutc, record FROM {table}"):
            count = json.loads(text).get("lightning_day")
            if count is not None:
                # a row stamped exactly midnight belongs to the day that just ended
                day = datetime.fromtimestamp(ms / 1000 - 1).date()
                best[day] = max(int(count), best.get(day, 0))
    return best


HREF = {"hrefct-1hr": ("hrefct_001h",), "hrefct-4hr": ("hrefct_004h",),
        "hrefct-24hr": ("hrefct_024h",), "href-severe": archive_href.SEVERE}


def href_status():
    """{(column, day): finished runs}, {day: latest image time}, {days fully asked for}"""
    runs, latest, checked = Counter(), {}, Counter()
    for folder in archive_href.ROOT.glob("*/*/*/*"):
        y, m, d, run = folder.relative_to(archive_href.ROOT).parts
        day = date(int(y), int(m), int(d))
        files = {e.name: e for e in os.scandir(folder) if e.name.endswith((".png", ".absent"))}
        saved = [e.stat().st_mtime for name, e in files.items() if name.endswith(".png")]
        if saved:
            latest[day] = max(max(saved), latest.get(day, 0))
        checked[day] += all(f"{p}_f{lead:03d}.png" in files or f"{p}_f{lead:03d}.absent" in files
                            for products in HREF.values() for p in products
                            for lead in archive_href.leads(p, int(run)))
        for column, products in HREF.items():
            names = [f"{p}_f{lead:03d}" for p in products
                     for lead in archive_href.leads(p, int(run))]
            if (all(n + ".png" in files or n + ".absent" in files for n in names)
                    and any(n + ".png" in files for n in names)):
                runs[column, day] += 1
    return runs, latest, {d for d, n in checked.items() if n == 2}


def refsct_ge10():
    """{convective day: highest REFSCT % at the station reaches the threshold}

    What each store showed is cached, so only new or grown stores are read.
    """
    cache_path = pair.DATA / "refsct_station.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    cell, found = None, {}
    for store in refs_stores.stores(pair.DATA / "refs"):
        done = store / ".complete"
        if not store.name.startswith("refsct-") or not done.exists():
            continue
        stamp = (store / ".zmetadata").stat().st_mtime if (store / ".zmetadata").exists() else 0
        stamp = max(stamp, done.stat().st_mtime)
        entry = cache.get(store.name)
        if not entry or entry[0] != stamp:
            if cell is None:
                cell = pair.nearest_cell(store, *pair.station_point())
            kind, days = store.name.split("_")[0], {}
            for i, end in enumerate(pair.end_times(store)):
                field = store / "thunder_prob" / f"{i}.0.0"
                if math.isnan(end) or not field.exists():
                    continue
                bounds = pair.window(kind, int(end))
                value = pair.value_at(field, cell) if bounds else math.nan
                if not math.isnan(value):
                    day = datetime.fromtimestamp(bounds[1] - 1 - 12 * 3600, timezone.utc).date()
                    days[day.isoformat()] = max(value, days.get(day.isoformat(), 0))
            entry = cache[store.name] = [stamp, days]
        for day, value in entry[1].items():
            found[day] = max(value, found.get(day, 0))
    part = cache_path.with_suffix(".part")
    part.write_text(json.dumps(cache))
    part.replace(cache_path)
    return {day: int(value >= pair.THRESHOLD) for day, value in found.items()}


def main():
    screen = screen_counts()
    stores, finished = Counter(), {}
    for store in refs_stores.stores(pair.DATA / "refs"):
        done = store / ".complete"
        m = re.match(r"(.+)_(\d{8})_\d{4}\.zarr$", store.name)
        if m and done.exists():
            day = datetime.strptime(m[2], "%Y%m%d").date()
            stores[(m[1], day)] += 1
            fetched = datetime.fromisoformat(json.loads(done.read_text())["fetched_utc"])
            finished[day] = max(fetched, finished.get(day, fetched))
    rows, strikes = Counter(), Counter()
    for t, n in zip(*pair.strikes()):
        day = datetime.fromtimestamp(t - 1 - 12 * 3600, timezone.utc).date()
        rows[day] += 1
        strikes[day] += n
    noted = {e["target"] for e in import_notes.load(pair.DATA / "notes.jsonl") if "target" in e}
    # GLM: saved hours per convective day, and nearby flashes once summarised
    glm_hours = Counter((datetime.strptime(p.name[:10], "%Y%m%d%H") - timedelta(hours=12)).date()
                        for p in (pair.DATA / "glm" / "hours").glob("*.csv.gz"))
    saved = {}   # day: write times of its saved hours
    for p in (pair.DATA / "glm" / "hours").glob("*.csv.gz"):
        key = (datetime.strptime(p.name[:10], "%Y%m%d%H") - timedelta(hours=12)).date()
        saved.setdefault(key, []).append(p.stat().st_mtime)
    glm_done = {d: datetime.fromtimestamp(max(t), timezone.utc) for d, t in saved.items() if len(t) == 24}
    glm_near, summary = {}, pair.DATA / "glm_days.csv"
    if summary.exists():
        with open(summary) as f:
            glm_near = {r["convective_day"]: r["glm_flashes_20km"]
                        for r in csv.DictReader(f) if r["hours_saved"] == "24"}
    ge10 = refsct_ge10()
    href10 = {d.isoformat(): int(v) for d, v in href_station.days().items()}
    href, href_done, href_checked = href_status()
    reached = passed()
    day = datetime.now(timezone.utc).date()
    updated = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%MZ}"
    tmp = OUT.with_suffix(".part")
    with open(tmp, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["convective_day", *KINDS, *HREF, "station_rows", "strikes_20km", "refsct_ge10", "hrefct_ge10",
                      "screen_count_local_day", "glm_hours", "glm_flashes_20km", "notes",
                      "spc_download_completed_utc", "glm_download_completed_utc",
                      "href_download_completed_utc", "updated_utc"])
        while day >= FIRST:
            out.writerow([day, *(stores[(k, day)] for k in KINDS),
                          *(href[(k, day)] for k in HREF),
                          rows[day], int(strikes[day]) if rows[day] else "",
                          ge10.get(day.isoformat(), ""),
                          href10.get(day.isoformat(), ""),
                          screen.get(day, ""), glm_hours[day], glm_near.get(day.isoformat(), ""),
                          int(day.isoformat() in noted),
                          f"{finished[day]:%Y-%m-%d %H:%MZ}" if day in finished and (spc_complete(stores, day)
                                                   or day < min(RETIRED, reached))
                          else "missing" if RETIRED <= day < reached else "",
                          f"{glm_done[day]:%Y-%m-%d %H:%MZ}" if day in glm_done else "",
                          f"{datetime.fromtimestamp(href_done[day], timezone.utc):%Y-%m-%d %H:%MZ}"
                          if day in href_done and (all(href[(k, day)] == 2 for k in HREF)
                          or day < RETIRED and day in href_checked)
                          else "missing" if day in href_checked and day >= RETIRED else "",
                          updated])
            day -= timedelta(days=1)
    tmp.replace(OUT)


if __name__ == "__main__":
    main()
