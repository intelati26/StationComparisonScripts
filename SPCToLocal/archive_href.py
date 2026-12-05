#!/usr/bin/env python3
"""Save SPC HREF probability images before the HREF viewer is retired.

    python3 archive_href.py

This is HREF, not REFS: nothing here is REFSCT or GREFS, which live in data/refs.
Everything is kept under data/href/YYYY/MM/DD/HH/{product}_fNNN.png, where product
is hrefct_* (calibrated thunder), hail_/tor_/wind_hrefgefs_* (calibrated severe,
HREF with GEFS) or tor_stp_024h. The viewer only offers pictures, one transparent
overlay per forecast hour. Thunder is banded every 10% from 10%; the severe
products have their own legends. Order: what REFSCT is known to lack (24-hour thunder April to August, missing
runs), then thunder before April back to the first station record with a
lightning field, then April to November 2026, then severe. Safe to re-run.

Two requests a second (user, 2026-12-04; was one, briefly four), in its own stream beside the forecast archiver (user,
2026-12-03: the viewer is due to be shut down).
"""
import fcntl
import sys
from datetime import date, timedelta

import archive_refs as a

BASE = "https://www.spc.noaa.gov/exper/href/graphics/models/href"
ROOT = a.ROOT.parent / "href"
FIRST = date(2026, 4, 2)    # same start as the REFSCT archive
LAST = date(2026, 11, 9)    # HREF ended on or about 2026-11-03
EARLIEST = date(2025, 11, 18)  # 48 h before the first detector value (2025-11-20)
SEVERE = tuple(f"{hazard}_hrefgefs_{window}" for window in ("004h", "024h")
               for hazard in ("tor", "hail", "wind")) + ("tor_stp_024h",)
THUNDER = [("hrefct_004h", "hrefct_024h"), ("hrefct_001h",)]
NO_REFS_FULL = date(2026, 8, 31)   # no REFSCT full-period file found up to here
# 00/12Z runs REFSCT is known to lack (the viewer has no 06/18Z)
MISSING_RUNS = [(date(2026, 4, 17), 0)]


def leads(product, run):
    """Forecast hours to ask for; some may not exist and are recorded as absent."""
    if product.endswith("001h"):
        return range(1, 49)
    if product.endswith("004h"):
        return range(4, 49)
    return (36,) if run == 0 else (24, 48)   # 24 h windows ending 12Z


def fetch_run(day, run, products):
    """Return (images saved, images absent) for one model run."""
    folder = ROOT / f"{day:%Y/%m/%d}" / f"{run:02d}"
    saved = absent = 0
    # hour by hour, all products together: a cut-off run is even across hazards
    for lead in sorted({n for p in products for n in leads(p, run)}):
        for product in (p for p in products if lead in leads(p, run)):
            path = folder / f"{product}_f{lead:03d}.png"
            none = path.with_suffix(".absent")
            if path.exists() or none.exists():
                continue
            data = a.get(f"{BASE}/{day:%Y/%m/%d}/{run:02d}00/f{lead:03d}00/"
                         f"guidance_{product}.conus.f{lead:03d}00.png")
            if not data:   # 404, or a "found" image with no bytes in it
                a.save(none, b"")
                absent += 1
            elif data.startswith(b"\x89PNG"):
                a.save(path, data)
                saved += 1
            else:
                raise a.Blocked("the server sent something that is not a PNG")
    return saved, absent


def schedule():
    """(day, run, products) in the order wanted."""
    def days(start, stop):
        step = timedelta(days=1 if stop >= start else -1)
        while True:
            yield start
            if start == stop:
                return
            start += step

    def passes(start, stop, groups):
        for products in groups:
            for day in days(start, stop):
                for run in (0, 12):
                    yield day, run, products

    yield from passes(FIRST, NO_REFS_FULL, [("hrefct_024h",)])
    for day, run in MISSING_RUNS:
        for products in THUNDER:
            yield day, run, products
    before = FIRST - timedelta(days=1)
    yield from passes(before, EARLIEST, THUNDER)
    yield from passes(FIRST, LAST, THUNDER)
    yield from passes(FIRST, LAST, [SEVERE])
    yield from passes(before, EARLIEST, [SEVERE])


def main():
    a.MIN_INTERVAL = 0.5   # this process only
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = open(ROOT / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another run is already active")
    failures = 0
    for day, run, products in schedule():
        while True:
            try:
                saved, absent = fetch_run(day, run, products)
                failures = 0
                break
            except a.Blocked as e:
                sys.exit(f"stopped: {e}")
            except OSError as e:
                failures += 1
                print(f"{day} {run:02d}Z: {e}", flush=True)
                if failures >= a.MAX_FAILURES:
                    sys.exit("stopped: repeated failures, try again later")
        if saved or absent:
            print(f"{day} {run:02d}Z {products[0]} (+{len(products) - 1}): "
                  f"{saved} saved, {absent} absent", flush=True)
    print("finished")


if __name__ == "__main__":
    main()
