#!/usr/bin/env python3
"""Turn saved HREF thunder images (archive_href.py) into GRIB2.

    python3 href_grib.py            convert every run that is new or has grown

HREF, not REFS. Writes two files per run and window in data/href/YYYY/MM/DD/HH/,
one PNG-packed message per image:
    hrefct_{window}.grib2        for scoring against REFSCT: its 40 km grid,
                                 borrowed, not claimed to be HREF's own
    hrefct_{window}_pixel.grib2  for maps: one point per image pixel (about 6 km,
                                 which adds no forecast detail), PNG packed
The value is the LOWER EDGE of the
colour band in percent: 0 means under 10, 10 means 10 to 20, and so on to 90.
It is read from a picture, not the model: each grid point takes the colour of the
pixel it falls on. Points off the map are missing. Severe products are not
converted (different legends). Needs numpy, Pillow and the ecCodes tools.
"""
import fcntl
import io
import math
import struct
import subprocess
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from PIL import Image

import grid_scores as gs
import pair
import stores

ROOT = pair.DATA / "href"
SIZE = (1050, 812)
# Legend colours of the thunder overlay, 10% band first.
COLOURS = [(153, 153, 153), (102, 89, 191), (51, 25, 229), (12, 102, 12), (70, 178, 70),
           (127, 255, 127), (255, 255, 102), (210, 140, 51), (165, 25, 0)]
# Map projection fitted to 23 state corners on the viewer's base map (rms 0.6 px
# at double size): Lambert conformal, then scale and offset to pixels.
LOV, LAT0, SCALE, CX, CY = -97.5815, 86.4853, 1087.3587, 524.2402, -625.6956
FRAME = (20, 49, 1030, 753)   # inside the map edges: left, top, right, bottom
UNKNOWN = 255
MISSING = 9999


def pixels(lat, lon):
    """Image (column, row) of each position."""
    n = math.sin(math.radians(LAT0))
    f = math.cos(math.radians(LAT0)) * math.tan(math.pi / 4 + math.radians(LAT0) / 2) ** n / n
    rho = SCALE * f / np.tan(np.pi / 4 + np.radians(lat) / 2) ** n
    theta = n * np.radians((lon - LOV + 180) % 360 - 180)
    return CX + rho * np.sin(theta), CY + rho * np.cos(theta)


def bands(path):
    """[row, column] band floor in percent; UNKNOWN for any other colour."""
    image = Image.open(path).convert("RGBA")
    if image.size != SIZE:
        raise ValueError(f"unexpected image size {image.size}")
    rgba = np.array(image)
    out = np.full(rgba.shape[:2], UNKNOWN, np.uint8)
    out[rgba[..., 3] == 0] = 0
    for i, colour in enumerate(COLOURS):
        out[(rgba[..., 3] == 255) & (rgba[..., :3] == colour).all(axis=-1)] = 10 * (i + 1)
    return out


def sample(image, x, y):
    """Band at each position; where the pixel is another colour, its neighbours' commonest."""
    inside = (x >= FRAME[0]) & (x <= FRAME[2]) & (y >= FRAME[1]) & (y <= FRAME[3])
    out = np.full(x.shape, UNKNOWN, np.uint8)
    col, row = np.rint(x[inside]).astype(int), np.rint(y[inside]).astype(int)
    values = image[row, col]
    for k in np.flatnonzero(values == UNKNOWN):
        near = image[row[k] - 2:row[k] + 3, col[k] - 2:col[k] + 3]
        near = near[near != UNKNOWN]
        if near.size:
            values[k] = np.bincount(near).argmax()
    out[inside] = values
    return out


def grid():
    """lat, lon of the REFSCT grid, from any finished store."""
    done = next(s for s in stores.stores(pair.DATA / "refs")
                if s.name.startswith("refsct-1hr_") and (s / ".complete").exists())
    return (gs.read(done / "latitude" / "0.0", "d"),
            gs.read(done / "longitude" / "0.0", "d"))


def rule(values, run, hours, lead, lat0, lon0):
    """grib_filter statements for one message."""
    end = run + timedelta(hours=lead)
    data = ",".join(str(MISSING if v == UNKNOWN else v) for v in values.tolist())
    keys = {
        "centre": 7, "gridDefinitionTemplateNumber": 30, "shapeOfTheEarth": 6,
        "Nx": gs.NX, "Ny": gs.NY,
        "latitudeOfFirstGridPointInDegrees": f"{lat0:.6f}",
        "longitudeOfFirstGridPointInDegrees": f"{lon0 % 360:.6f}",
        "LaDInDegrees": gs.LATIN, "LoVInDegrees": gs.LOV,
        "Latin1InDegrees": gs.LATIN, "Latin2InDegrees": gs.LATIN,
        "DxInMetres": int(gs.SPACING_M), "DyInMetres": int(gs.SPACING_M),
        "iScansNegatively": 0, "jScansPositively": 1,
        "dataDate": f"{run:%Y%m%d}", "dataTime": run.hour * 100,
        "discipline": 0, "productDefinitionTemplateNumber": 9,
        "parameterCategory": 19, "parameterNumber": 2, "typeOfGeneratingProcess": 5,
        "indicatorOfUnitOfTimeRange": 1, "forecastTime": lead - hours,
        "probabilityType": 1, "scaleFactorOfLowerLimit": 0, "scaledValueOfLowerLimit": 0,
        "yearOfEndOfOverallTimeInterval": end.year, "monthOfEndOfOverallTimeInterval": end.month,
        "dayOfEndOfOverallTimeInterval": end.day, "hourOfEndOfOverallTimeInterval": end.hour,
        "typeOfStatisticalProcessing": 1, "indicatorOfUnitForTimeRange": 1,
        "lengthOfTimeRange": hours,
        "bitmapPresent": 1, "missingValue": MISSING, "decimalScaleFactor": 0, "bitsPerValue": 8,
    }
    return ("".join(f"set {k}={v};\n" for k, v in keys.items())
            + f"set values={{{data}}};\nwrite;\n")


def template():
    folder = subprocess.run(["codes_info", "-s"], capture_output=True, text=True, check=True).stdout
    return Path(folder.strip().split(":")[0]) / "GRIB2.tmpl"


def first_pixel():
    """lat, lon of the bottom left pixel inside the frame."""
    n = math.sin(math.radians(LAT0))
    f = math.cos(math.radians(LAT0)) * math.tan(math.pi / 4 + math.radians(LAT0) / 2) ** n / n
    x, y = (FRAME[0] - CX) / SCALE, (FRAME[3] - CY) / SCALE
    lat = 2 * math.atan((f / math.hypot(x, y)) ** (1 / n)) - math.pi / 2
    return math.degrees(lat), LOV + math.degrees(math.atan2(x, y) / n)


def section(number, body):
    return struct.pack(">IB", len(body) + 5, number) + body


def pixel_grid():
    """GRIB2 grid definition (template 3.30) of the image's own map, rows south to north."""
    nx, ny = FRAME[2] - FRAME[0] + 1, FRAME[3] - FRAME[1] + 1
    lat, lon = first_pixel()
    micro = lambda deg: round(deg * 1e6)          # positive values only here
    step = round(6371229.0 / SCALE * 1000)        # millimetres per pixel
    body = struct.pack(">BIBBH", 0, nx * ny, 0, 0, 30)
    body += struct.pack(">B", 6) + bytes(15)      # sphere of radius 6371229 m
    body += struct.pack(">IIIIBIIIIBBIIII", nx, ny, micro(lat), micro(lon % 360), 0,
                        micro(LAT0), micro(LOV % 360), step, step, 0, 0x40,
                        micro(LAT0), micro(LAT0), 0, 0)
    return section(3, body)


def pixel_message(coarse, values):
    """The 40 km message's time and product sections with the pixel grid and values."""
    parts, at = {}, 16
    while coarse[at:at + 4] != b"7777":
        length, number = struct.unpack(">IB", coarse[at:at + 5])
        parts[number] = coarse[at:at + length]
        at += length
    packed = io.BytesIO()
    Image.fromarray(values[::-1].copy()).save(packed, "PNG")
    body = (parts[1] + pixel_grid() + parts[4]
            + section(5, struct.pack(">IHfHHBB", values.size, 41, 0.0, 0, 0, 8, 0))
            + section(6, b"\xff") + section(7, packed.getvalue()) + b"7777")
    return coarse[:8] + struct.pack(">Q", 16 + len(body)) + body


def messages(data):
    at = 0
    while at < len(data):
        length = struct.unpack(">Q", data[at + 8:at + 16])[0]
        yield data[at:at + length]
        at += length


def full_frame(path):
    """[row, column] band floor for every pixel inside the map frame."""
    x, y = np.meshgrid(np.arange(FRAME[0], FRAME[2] + 1.0), np.arange(FRAME[1], FRAME[3] + 1.0))
    values = sample(bands(path), x.ravel(), y.ravel()).reshape(x.shape)
    values[values == UNKNOWN] = 0                 # a few line pixels with no neighbour
    return values


def pack(path):
    """Repack every message of a GRIB file with PNG compression (lossless here)."""
    packed = path.with_suffix(".pngpart")
    subprocess.run(["grib_set", "-r", "-s", "packingType=grid_png", str(path), str(packed)],
                   check=True)
    packed.replace(path)


def convert(folder, window, images, lat, lon):
    run = datetime(*map(int, folder.relative_to(ROOT).parts), tzinfo=timezone.utc)
    x, y = pixels(lat, lon)
    rules, used = [], []
    for png in images:
        try:
            values = sample(bands(png), x, y)
        except (OSError, ValueError) as e:
            print(f"  skipped {png}: {e}")
            continue
        used.append(png)
        rules.append(rule(values, run, int(window[:-1]), int(png.stem[-3:]), lat[0], lon[0]))
    if not rules:
        return
    target = folder / f"hrefct_{window}.grib2"
    part = target.with_suffix(".part")
    with tempfile.NamedTemporaryFile("w", suffix=".filter") as f:
        f.write("".join(rules))
        f.flush()
        subprocess.run(["grib_filter", "-o", str(part), f.name, str(template())], check=True)
    pack(part)
    pixel = folder / f"hrefct_{window}_pixel.part"
    pixel.write_bytes(b"".join(pixel_message(m, full_frame(png))
                               for m, png in zip(messages(part.read_bytes()), used)))
    pixel.replace(pixel.with_suffix(".grib2"))
    part.replace(target)


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = open(ROOT / ".grib.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)   # a second run waits: they share .part files
    runs = defaultdict(list)
    for png in sorted(ROOT.glob("*/*/*/*/hrefct_*.png")):
        runs[png.parent, png.name.split("_")[1]].append(png)
    lat = lon = None
    done = 0
    for (folder, window), images in sorted(runs.items()):
        targets = [folder / f"hrefct_{window}{kind}.grib2" for kind in ("", "_pixel")]
        newest = max(p.stat().st_mtime for p in images)
        if all(t.exists() and t.stat().st_mtime >= newest for t in targets):
            continue
        if lat is None:
            lat, lon = grid()
        convert(folder, window, images, lat, lon)
        done += 1
    print(f"{done} runs converted")


if __name__ == "__main__":
    main()
