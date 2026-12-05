#!/usr/bin/env python3
"""Did HREF calibrated thunder show >= 10% at the station? By convective day.

    python3 href_station.py        update the cache and count the days

HREF, not REFS. Reads the station's pixel in the 4- and 24-hour images, any run
and any lead. A window belongs to the day it ends in (12Z-12Z). What each image
showed is kept in data/href_station.csv, so only new images are opened.
"""
import csv
import os
from datetime import datetime, timedelta, timezone

import numpy as np

import href_grib
import pair

CACHE = pair.DATA / "href_station.csv"   # image path, band floor


def days():
    """{convective day: True if any saved image showed >= 10% at the station}"""
    cache = {}
    if CACHE.exists():
        with open(CACHE) as f:
            cache = {r[0]: int(r[1]) for r in csv.reader(f)}
    here = pair.station_point()
    x, y = href_grib.pixels(np.array([here[0]]), np.array([(here[1] + 180) % 360 - 180]))
    found, grew = {}, False
    for window in ("004h", "024h"):
        for png in href_grib.ROOT.glob(f"*/*/*/*/hrefct_{window}_f*.png"):
            name = png.relative_to(href_grib.ROOT).as_posix()
            band = cache.get(name)
            if band is None:
                try:
                    band = int(href_grib.sample(href_grib.bands(png), x, y)[0])
                except (OSError, ValueError):
                    continue
                cache[name], grew = band, True
            if band == href_grib.UNKNOWN:
                continue
            run = datetime(*map(int, name.split("/")[:4]), tzinfo=timezone.utc)
            end = run + timedelta(hours=int(png.stem[-3:]))
            day = (end - timedelta(hours=12, seconds=1)).date()
            found[day] = found.get(day, False) or band >= pair.THRESHOLD
    if grew:
        part = CACHE.with_name(f"{CACHE.name}.{os.getpid()}.part")
        with open(part, "w", newline="") as f:
            csv.writer(f).writerows(cache.items())
        part.replace(CACHE)
    return found


if __name__ == "__main__":
    found = days()
    print(f"{sum(found.values())} of {len(found)} days with HREF images reached 10%")
