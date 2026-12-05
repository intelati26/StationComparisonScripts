#!/usr/bin/env python3
"""Score REFSCT over the whole grid against GLM flashes (writes GRID.md).

    python3 grid_scores.py

A check on the product, separate from the station scores. Observed at a grid
point = at least one GLM flash within the radius during the window. GLM counts
in-cloud flashes too; REFSCT is taken to mean cloud-to-ground. A window is used
when every one of its hours has been downloaded (glm_backfill.py). Needs numpy.
"""
import gzip
import math
import re
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np

import pair
import stores as saved

HOURS_DIR = pair.DATA / "glm" / "hours"
RADII = [10, 20, 30, 40]            # km
MAIN = 20
THRESHOLDS = [5, 10, 20, 30, 40, 50]
BINS = [0, 5, 10, 20, 30, 40, 50, 60, 70, 80, 101]
SOUTH, NORTH, WEST, EAST = 20.6, 54.4, -129.3, -60.7   # inside the GLM crop
NX, NY = 185, 129
EARTH_M = 6371229.0
SPACING_M = 40635.0
LOV, LATIN = 265.0, 25.0


def project(lat, lon):
    """Lambert conformal (tangent at 25N) coordinates in metres."""
    n = math.sin(math.radians(LATIN))
    f = math.cos(math.radians(LATIN)) * math.tan(math.pi / 4 + math.radians(LATIN) / 2) ** n / n
    rho = EARTH_M * f / np.tan(np.pi / 4 + np.radians(lat) / 2) ** n
    theta = n * np.radians((lon - LOV + 180) % 360 - 180)
    return rho * np.sin(theta), -rho * np.cos(theta)


class Grid:
    def __init__(self, lat, lon):
        self.lat, self.lon = lat, (lon + 180) % 360 - 180
        x, y = project(self.lat, self.lon)
        self.x0, self.y0 = x[0], y[0]
        i, j = (x - self.x0) / SPACING_M, (y - self.y0) / SPACING_M
        off = np.max(np.hypot(i - np.arange(NX * NY) % NX, j - np.arange(NX * NY) // NX))
        if off > 0.05:
            raise ValueError(f"grid does not match the projection ({off:.2f} cells)")
        self.inside = ((self.lat >= SOUTH) & (self.lat <= NORTH)
                       & (self.lon >= WEST) & (self.lon <= EAST))

    def hit(self, lat, lon):
        """bool[radius, point]: points with at least one of these flashes within it."""
        found = np.zeros((len(RADII), NX * NY), bool)
        if not len(lat):
            return found
        x, y = project(lat, lon)
        i = np.rint((x - self.x0) / SPACING_M).astype(int)
        j = np.rint((y - self.y0) / SPACING_M).astype(int)
        for di in range(-2, 3):
            for dj in range(-2, 3):
                a, b = i + di, j + dj
                ok = (a >= 0) & (a < NX) & (b >= 0) & (b < NY)
                k = b[ok] * NX + a[ok]
                p1, p2 = np.radians(lat[ok]), np.radians(self.lat[k])
                dlon = np.radians(self.lon[k] - lon[ok])
                h = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlon / 2) ** 2
                km = 12742 * np.arcsin(np.sqrt(h))
                for r, radius in enumerate(RADII):
                    found[r][k[km <= radius]] = True
        return found


def observed_hours(grid):
    """{hour start (epoch s): bool[radius, point]} for every downloaded hour."""
    out = {}
    for path in sorted(HOURS_DIR.glob("*.csv.gz")):
        start = datetime.strptime(path.name[:10], "%Y%m%d%H").replace(tzinfo=timezone.utc)
        try:
            with gzip.open(path, "rt") as f:
                f.readline()
                text = f.read()
            data = np.array(text.replace("\n", ",").split(",")[:-1], float).reshape(-1, 3)
        except (OSError, EOFError, ValueError) as e:
            print(f"damaged, skipped: {path.name} ({type(e).__name__})")
            continue
        out[int(start.timestamp())] = grid.hit(data[:, 1], data[:, 2])
    return out


def read(path, kind):
    return np.frombuffer(pair.chunk(path, kind).tobytes(), "f4" if kind == "f" else "f8")


def collect():
    """{(product, forecast day, period): counts[radius, percent, observed]} and their days."""
    stores = []
    for store in saved.stores(pair.DATA / "refs"):
        m = re.match(r"(refsct-(?:1hr|4hr))_(\d{8}_\d{4})\.zarr$", store.name)
        if m and (store / ".complete").exists():
            cycle = datetime.strptime(m[2], "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
            stores.append((store, m[1], cycle))
    if not stores:
        return {}, {}
    first = stores[0][0]
    grid = Grid(read(first / "latitude" / "0.0", "d"), read(first / "longitude" / "0.0", "d"))
    seen = observed_hours(grid)
    counts = defaultdict(lambda: np.zeros((len(RADII), 101, 2), np.int64))
    days = defaultdict(set)
    windows = {}
    for store, kind, cycle in stores:
        length = pair.HOURS[kind]
        for i, stamp in enumerate(pair.end_times(store)):
            field = store / "thunder_prob" / f"{i}.0.0"
            if math.isnan(stamp) or not field.is_file() or not field.stat().st_size:
                continue
            end = int(stamp)
            start = end - length * 3600
            number = pair.forecast_day(kind, cycle.timestamp(), start, end)
            hours = range(start, end, 3600)
            if not number or any(h not in seen for h in hours):
                continue
            if (start, end) not in windows:
                windows[(start, end)] = np.logical_or.reduce([seen[h] for h in hours])
            probability = read(field, "f")
            use = grid.inside & ~np.isnan(probability)
            percent = np.clip(np.rint(probability[use]), 0, 100).astype(int)
            period = "public" if cycle >= pair.PRODUCTION else "pre-production"
            key = (kind, number, period)
            for r in range(len(RADII)):
                happened = windows[(start, end)][r][use]
                counts[key][r] += np.bincount(percent * 2 + happened, minlength=202).reshape(101, 2)
            days[key].add((end - 1 - 12 * 3600) // 86400)
    return counts, days


def table(header, rows):
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header),
            *("| " + " | ".join(map(str, r)) + " |" for r in rows)]


def report(counts, days):
    percent = np.arange(101)
    out = ["# Grid scores: REFSCT against GLM", "",
           f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%MZ} by `grid_scores.py`.", "",
           "GLM includes in-cloud flashes. Only windows with every GLM hour downloaded are used. "
           "Points and cycles are not independent: judge by the days."]
    for key in sorted(counts):
        c = counts[key]
        main = c[RADII.index(MAIN)]
        total, events = main.sum(axis=1), main[:, 1]
        out += ["", f"## {key[0]}, forecast day {key[1]}, {key[2]} ({len(days[key])} days)", "",
                f"### Reliability at {MAIN} km", ""]
        rows = []
        for low, high in zip(BINS, BINS[1:]):
            n = total[low:high].sum()
            if n:
                rows.append([f"{low}-{min(high, 100)}%", n,
                             f"{(percent * total)[low:high].sum() / n:.0f}%",
                             f"{events[low:high].sum() / n:.0%}"])
        out += table(["forecast range", "point windows", "mean forecast", "actual rate"], rows)
        out += ["", f"### Yes/no thresholds at {MAIN} km", ""]
        rows = []
        for t in THRESHOLDS:
            hit, yes, happened = events[t:].sum(), total[t:].sum(), events.sum()
            if yes and happened:
                miss, false = happened - hit, yes - hit
                rows.append([f"{t}%", f"{hit / happened:.0%}", f"{hit / yes:.0%}",
                             f"{hit / (hit + miss + false):.2f}", f"{yes / happened:.2f}"])
        out += table(["forecast at or above", "detection", "1 - false alarm ratio", "CSI", "bias"], rows)
        out += ["", "### Radius", "",
                "Overall, a calibrated radius gives an actual rate equal to the mean forecast.", ""]
        mean = (percent * total).sum() / total.sum()
        out += table(["radius", "mean forecast", "actual rate"],
                     [[f"{radius} km", f"{mean:.1f}%", f"{c[r][:, 1].sum() / c[r].sum():.1%}"]
                      for r, radius in enumerate(RADII)])
    return "\n".join(out) + "\n"


def main():
    counts, days = collect()
    if not counts:
        print("no window has both a forecast and downloaded GLM hours")
        return
    text = report(counts, days)
    (pair.HERE / "GRID.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
