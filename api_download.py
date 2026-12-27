"""Point-value downloads from web APIs, tried inside a tier before its GRIB download (weather_common.try_model_extraction).

  urma, rtma          NOAA's own AWS file, a few KB of it: just the squares around the point (no key, no GDAL, no eccodes), back to 2019, index or not
  urma, rtma          dynamical.org point API (no key, no account): only the hours asked for, one request per stretch, cached for the run
  urma, rtma          GribStream (needs GRIBSTREAM_TOKEN)      4 variables x 1 hour = 4 credits (free plan: 1200 a day)
  hrrr_fNN, rrfs_fNN  Open-Meteo (no key; its newest run for that hour, not a given forecast lead)
  urma, rtma          also the AWS file by byte range, read with GDAL's gdallocationinfo (no key, no eccodes), when GribStream has nothing or its quota is out;
                      grib_points() reads several stations from one download

The tiers themselves are unchanged: each returns the same (temp_f, temp_sd, cloud_cover, wind_speed, precip) tuple
as the GRIB path, or None, and the caller then goes on to Herbie. temp_sd (the 3x3 stencil spread) and precip are not
available from the APIs and come back None. A 429 or any error from a service turns that service off for the rest of
the run, so the GRIB path takes over without retrying a refused call for every hour.

Environment:
  GRIBSTREAM_TOKEN        token for GribStream; without it URMA/RTMA go straight to GRIB
  GRIBSTREAM_DAILY_CREDITS  credits to spend per UTC day (default 1200, the free plan); counted in .gribstream_credits.json, so separate runs add up.
                          URMA costs 4 credits an hour, so the free plan covers 300 hours a day; past that the AWS file is read instead
  WEATHER_API_DOWNLOADS   "off" to disable all API downloads, or a list: "noaa", "dynamical", "gribstream", "openmeteo", "gribfast" (default: all five)
  DYNAMICAL_MIN_GAP       seconds between dynamical.org requests (default 1.5; its edge limit is 30 per 10 s, shared by all its point routes)
  DYNAMICAL_HOME          "off" keeps the home station (WEATHER_LAT/WEATHER_LON, within about 2 km) off dynamical.org; otherwise it is read like any point, by grid
                          cell index (a 2.5 km location, no coordinates in the request)
  WEATHER_ELEVATION_FT    station elevation; sent to Open-Meteo so it does not adjust to its own terrain height

GribStream and Open-Meteo are sent the station's latitude and longitude with every call, except for the home station (WEATHER_LAT/WEATHER_LON), which only the local AWS read gets.
"""
import csv, io, json, math, os, struct, threading, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

_dead = set()      # services switched off for this run
_om_cache = {}     # (model, yyyy-mm-dd, lat, lon) -> {hour: tuple}


def _enabled(service):
    spec = os.environ.get("WEATHER_API_DOWNLOADS", "noaa,dynamical,gribstream,openmeteo,gribfast").strip().lower()
    if spec in ("off", "none", "0", "false", ""):
        return False
    return service in spec and service not in _dead


def _fail(service, why):
    _dead.add(service)
    print(f"    {service}: {why} - using GRIB for the rest of this run")


_CREDITS_PER_HOUR = 4          # one credit per variable-hour, four variables


# ---- NOAA's own files, only the bytes needed (the same method as BarnWX's Noaa.kt) ----
# An hour's file is about 85 MB of maps, 2345 x 1597 squares each, packed at a fixed number of bits a square and not compressed, so the place of any square
# can be worked out. For each of the four maps the 184 byte header is read, then part of one row: always the same 256 squares (about 400 miles) around the
# point, so the request does not tell which one is wanted. 3 to 5 KB an hour, against 24 MB for the four whole maps.
_NOAA_GRID = (-3271147.2882942613, 3789568.4852873166, (2681916.543705739 + 3271147.2882942613) / 2344, 2345, 1597)
_NOAA_WIDE = 256
_NOAA_WANT = {(0, 0, 103, 2): "TMP", (2, 2, 103, 10): "UGRD", (2, 3, 103, 10): "VGRD", (6, 1, 200, 0): "TCDC"}      # category, number, level type, level
_noaa_local = threading.local()      # one kept connection a thread
_noaa_misses = [0]                   # failures in a row


def _noaa_bytes(url, start, n):
    """n bytes from start (fewer at the end of the file), b"" past its end, None when there is no such file."""
    import requests
    if not hasattr(_noaa_local, "session"):
        _noaa_local.session = requests.Session()
    for attempt in (1, 2):
        try:
            with _noaa_local.session.get(url, headers={"Range": f"bytes={start}-{start + n - 1}"}, timeout=(15, 30), stream=True) as r:
                if r.status_code == 206:
                    return r.content
                if r.status_code == 416:
                    return b""
                if r.status_code == 404:
                    return None
                raise OSError(f"HTTP {r.status_code}")          # 200 would be the whole file: it is not read
        except (OSError, requests.RequestException):
            if attempt == 2:
                raise
            time.sleep(1.5)


def _noaa_header(b, at, hour):
    """The map beginning at byte `at` of a file: what it shows, its length, and where and how its numbers are packed. Anything unexpected raises ValueError."""
    if len(b) < 184 or b[:4] != b"GRIB":
        raise ValueError("no map where one was expected")
    m = {"what": None, "length": struct.unpack(">Q", b[8:16])[0]}
    signed = lambda i: (-1 if b[i] & 128 else 1) * (((b[i] & 127) << 8) | b[i + 1])
    p = 16
    while p + 5 <= len(b):
        n, section = struct.unpack(">IB", b[p:p + 5])
        if section == 7:
            if n != 5 + (_NOAA_GRID[3] * _NOAA_GRID[4] * m["bits"] + 7) // 8:
                raise ValueError("a map of another size")
            m["data"] = at + p + 5
            return m
        if n < 5 or p + n > len(b):
            break
        if section == 1 and struct.unpack(">HBBB", b[p + 12:p + 17]) != (hour.year, hour.month, hour.day, hour.hour):
            raise ValueError("another hour's map")
        if section == 3 and (b[p + 13] != 30 or struct.unpack(">II", b[p + 30:p + 38]) != _NOAA_GRID[3:] or b[p + 64] != 64):
            raise ValueError("another grid")
        if section == 4:
            m["what"] = _NOAA_WANT.get((b[p + 9], b[p + 10], b[p + 22], struct.unpack(">I", b[p + 24:p + 28])[0]))
            if not m["what"]:                            # not wanted, only stepped over: some hold a long list of blank squares next
                return m
        if section == 5:
            if b[p + 9:p + 11] != b"\0\0":
                raise ValueError("another packing")
            m.update(ref=struct.unpack(">f", b[p + 11:p + 15])[0], two=2.0 ** signed(p + 15), ten=10.0 ** -signed(p + 17), bits=b[p + 19])
        if section == 6 and b[p + 5] != 255:
            raise ValueError("a map with holes")
        p += n
    raise ValueError("a header that does not end")


def _noaa_value(url, m, cell):
    """The value in one square."""
    y, x = cell; nx, ny = _NOAA_GRID[3:]; west = x // _NOAA_WIDE * _NOAA_WIDE; wide = min(_NOAA_WIDE, nx - west)
    if not m["bits"]:                                    # the same value everywhere
        return m["ref"] * m["ten"]
    first = ((ny - 1 - y) * nx + west) * m["bits"]       # rows go from the south, each from the west
    n = (first % 8 + wide * m["bits"] + 7) // 8
    b = _noaa_bytes(url, m["data"] + first // 8, n)
    if b is None or len(b) != n:
        raise ValueError("a part of the map is missing")
    after = n * 8 - (first % 8 + (x - west + 1) * m["bits"])
    return (m["ref"] + ((int.from_bytes(b, "big") >> after) & ((1 << m["bits"]) - 1)) * m["two"]) * m["ten"]


def noaa_points(model_key, target_time, points):
    """URMA/RTMA at one hour for points [(lat, lon), ...] -> [(temp_f, None, cloud, wind_mph, None) or None outside the grid, ...], or None when the hour
    cannot be read this way. The maps are found with the file's index, or by going from map to map where there is none (most URMA before 2025)."""
    if model_key not in ("urma", "rtma") or not _enabled("noaa"):
        return None
    cells = [_cell(lat, lon, *_NOAA_GRID) for lat, lon in points]
    if not any(cells):
        return None
    t0 = target_time.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    url = f"https://noaa-{model_key}-pds.s3.amazonaws.com/{model_key}2p5.{t0:%Y%m%d}/{model_key}2p5.t{t0:%H}z.2dvaranl_ndfd.grb2_wexp"
    try:
        index = _noaa_bytes(url + ".idx", 0, 20000); maps = {}
        if index:
            rows = [l.split(":") for l in index.decode(errors="replace").splitlines()]
            for at in [int(r[1]) for r in rows if len(r) > 4 and (r[3], r[4]) in _GRIB_WANT]:
                m = _noaa_header(_noaa_bytes(url, at, 200) or b"", at, t0); maps[m["what"]] = m
        else:
            at = 0
            for _ in range(20):
                b = _noaa_bytes(url, at, 200)
                if b is None:
                    return None                          # that hour is not published (yet)
                if not b:
                    break
                m = _noaa_header(b, at, t0); at += m["length"]
                if m["what"]:
                    maps[m["what"]] = m
                if len(maps) == len(_NOAA_WANT):
                    break
        if not set(_NOAA_WANT.values()) <= set(maps):
            raise ValueError("not every map is there")
        got = {}; names = list(_NOAA_WANT.values()); todo = [(c, k) for c in {c for c in cells if c} for k in names]
        one = lambda i: _noaa_value(url, maps[i[1]], i[0])
        if len(todo) > len(names):                       # several stations: eight requests at a time
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(8) as ex:
                values = dict(zip(todo, ex.map(one, todo)))
        else:
            values = {i: one(i) for i in todo}
        for c in {c for c, _ in todo}:
            v = {k: values[c, k] for k in names}
            if not (183 < v["TMP"] < 343 and -1 <= v["TCDC"] <= 101 and abs(v["UGRD"]) < 120 and abs(v["VGRD"]) < 120):
                raise ValueError("impossible values")
            got[c] = ((v["TMP"] - 273.15) * 9 / 5 + 32, None, v["TCDC"], math.hypot(v["UGRD"], v["VGRD"]) * 2.23694, None)
    except ImportError:
        _fail("noaa", "the requests package is not installed")
        return None
    except Exception as e:                               # this hour goes to the next source; three in a row and the rest of the run does
        _noaa_misses[0] += 1
        print(f"    {model_key}: NOAA's file could not be read in part ({e})")
        if _noaa_misses[0] >= 3:
            _fail("noaa", "three hours in a row failed")
        return None
    _noaa_misses[0] = 0
    return [got.get(c) for c in cells]


def noaa(model_key, target_time, lat, lon):
    r = noaa_points(model_key, target_time, [(lat, lon)])
    if r and r[0] is not None:
        print(f"    {model_key}: from NOAA's AWS file, a few KB")
        return r[0]
    return None


# ---- dynamical.org: point time series read server-side from the URMA/RTMA archives (https://dynamical.org/api/) ----
# The point is sent as a GRID CELL INDEX (the canonical GET /v1/data/<product>/<snapshot>/points/<y>,<x>), worked out here from the latitude and longitude with
# the product's own Lambert conformal grid, so the request carries no coordinates, and is for exactly the cell the AWS read would use. The cell is a 2.5 km square.
# Published limits (checked 2026-12-23): 30 requests per 10 s per IP at the edge (the canonical read has its own, wider, Worker limit), 450 million decoded chunk
# values per request. URMA/RTMA are "virtual" products whose chunk is a whole hourly CONUS field (3.7 million values), so about 120 variable-hours fit in one
# request: a UTC day of 3 variables is 72, so a stretch of hours for one cell is the unit fetched here. It is a free beta: keep the gap wide, honour Retry-After once,
# and fall back to the GRIB read on anything else.
_DYN_PRODUCT = {"urma": "noaa-urma-analysis-virtual", "rtma": "noaa-rtma-analysis-virtual"}
_DYN_VARS = ("temperature_2m", "wind_speed_10m", "total_cloud_cover_atmosphere")
_DYN_GRID = {}       # product -> (x_min, y_max, spacing_m, nx, ny), read from the product's metadata (one small GET per run)
_dyn_snap = {}       # product -> snapshot id this run reads from (one tiny POST at a fixed public point)
_dyn_cache = {}      # (product, y, x, yyyy-mm-dd) -> {hour 'YYYY-MM-DDTHH': (temp_f, None, cloud, wind_mph, None)}
_dyn_last = [0.0]    # when the last request left (time.monotonic)
_dyn_units = [0]     # X-Dynamical-Work-Units used by this run
_DYN_REF = (37.15, -94.50)   # a public airport: the snapshot lookup needs some point


def _is_home(lat, lon):
    """True for the home station (WEATHER_LAT/WEATHER_LON, within about 2 km)."""
    try:
        return abs(float(os.environ["WEATHER_LAT"]) - lat) < 0.02 and abs(float(os.environ["WEATHER_LON"]) - lon) < 0.02
    except (KeyError, ValueError):
        return False


def _dyn_call(url, body=None):
    """One request, paced and retried once on 429/5xx. The parsed JSON on success, the HTTP status (an int) on an HTTP error, None on a network error."""
    gap = float(os.environ.get("DYNAMICAL_MIN_GAP", "1.5"))
    for attempt in (1, 2):
        wait = _dyn_last[0] + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _dyn_last[0] = time.monotonic()
        headers = {"User-Agent": "StationComparisonScripts"}
        if body is not None:
            headers["content-type"] = "application/json"
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
        try:
            r = urllib.request.urlopen(req, timeout=90)
            _dyn_units[0] += int(r.headers.get("X-Dynamical-Work-Units") or 0)
            return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and attempt == 1:
                try:
                    wait_s = float(e.headers.get("Retry-After"))
                except (TypeError, ValueError):
                    wait_s = 10
                time.sleep(min(max(wait_s, 10), 60))
                continue
            return e.code
        except Exception:
            return None
    return None


def _dyn_cell(product, lat, lon):
    """(y, x) index of the cell holding the point on the product's grid, or None (outside the grid, or the metadata is not there). Local arithmetic, nothing sent."""
    if product not in _DYN_GRID:
        meta = _dyn_call(f"https://api.dynamical.org/v1/data-products/{product}")
        try:
            dims = meta["dimensions"]; nx, ny = dims["x"]["size"], dims["y"]["size"]
            x0, x1 = dims["x"]["extent"]; y1 = dims["y"]["extent"][1]
            _DYN_GRID[product] = (x0, y1, (x1 - x0) / (nx - 1), nx, ny)
        except (TypeError, KeyError, ValueError):
            _fail("dynamical", "no grid metadata")
            return None
    return _cell(lat, lon, *_DYN_GRID[product])


def _cell(lat, lon, x0, y1, d, nx, ny):
    """(y, x) of the cell holding the point, counted from the north-west corner, or None outside the grid."""
    # NDFD CONUS grid: Lambert conformal, standard parallel 25N, central meridian 95W, sphere of radius 6371200 m (checked against the API's own cells at four points)
    p1 = math.radians(25.0); n = math.sin(p1); big_f = math.cos(p1) * math.tan(math.pi / 4 + p1 / 2) ** n / n
    rho = lambda la: 6371200.0 * big_f / math.tan(math.pi / 4 + math.radians(la) / 2) ** n
    th = n * math.radians(lon + 95.0)
    iy, ix = round((y1 - (rho(25.0) - rho(lat) * math.cos(th))) / d), round((rho(lat) * math.sin(th) - x0) / d)
    return (iy, ix) if 0 <= iy < ny and 0 <= ix < nx else None


def _dyn_snapshot(product):
    """The snapshot id to read from: one tiny POST (1 variable, 1 hour) at a fixed public point."""
    if product not in _dyn_snap:
        t = (datetime.now(timezone.utc) - timedelta(hours=12)).replace(minute=0, second=0, microsecond=0)
        q = {"dataProductId": product, "location": {"latitude": _DYN_REF[0], "longitude": _DYN_REF[1]},
             "startTime": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "endTime": (t + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "variables": ["temperature_2m"]}
        res = _dyn_call("https://api.dynamical.org/v1/analyses", {"queries": [q]})
        try:
            _dyn_snap[product] = res["results"][0]["snapshotId"]
        except (TypeError, KeyError, IndexError):
            _fail("dynamical", f"no snapshot (HTTP {res})" if isinstance(res, int) else "no snapshot")
            return None
    return _dyn_snap[product]


def dynamical(model_key, target_time, lat, lon):
    """URMA/RTMA at one hour -> (temp_f, None, cloud, wind_mph, None) or None. Only the hours asked for are fetched (one request, cached for the run).
    DYNAMICAL_HOME=off keeps the home station off this service (its cell index is a 2.5 km location)."""
    product = _DYN_PRODUCT.get(model_key)
    if not product or not _enabled("dynamical"):
        return None
    if _is_home(lat, lon) and os.environ.get("DYNAMICAL_HOME", "").lower() == "off":
        return None
    cell = _dyn_cell(product, lat, lon)
    snap = _dyn_snapshot(product) if cell else None
    if not (cell and snap):
        return None
    t0 = target_time.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    day0 = t0.replace(hour=0)
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    end = min(day0 + timedelta(days=1), max(now, t0 + timedelta(hours=1)))      # nothing past the present hour exists yet
    key = (product, cell[0], cell[1], day0.strftime("%Y-%m-%d"))
    # Only the hours asked for are read (a chunk is a whole hourly field): the first request of a cell-day reads from that hour to the end of the day, a later
    # request for an earlier hour reads the rest of the morning in one go, and one past the end reads the new tail. So a top-off of the last dozen hours
    # reads a dozen hours, not a day.
    ent = _dyn_cache.setdefault(key, {"hours": {}, "lo": None, "hi": None})
    segs = []
    if ent["lo"] is None:
        segs = [(t0, end)]
    else:
        if t0 < ent["lo"]:
            segs.append((day0, ent["lo"]))
        if t0 >= ent["hi"]:
            segs.append((ent["hi"], end))
    for a_, b_ in segs:
        def url(x, y):
            return (f"https://api.dynamical.org/v1/data/{product}/{snap}/points/{cell[0]},{cell[1]}?variables={','.join(_DYN_VARS)}"
                    f"&startTime={x.strftime('%Y-%m-%dT%H:%M:%SZ')}&endTime={y.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        res = _dyn_call(url(a_, b_))
        if res == 422:                                    # over the read budget: this hour alone
            a_, b_ = t0, t0 + timedelta(hours=1)
            res = _dyn_call(url(a_, b_))
        if not isinstance(res, dict):
            if res != 404:                                # 404: not in the archive (yet): GRIB may have it, the service is fine
                _fail("dynamical", f"HTTP {res}" if res else "no answer")
            return None
        try:
            for i, t in enumerate(res["analysisTimes"]):
                v = [res["data"][name][i] for name in _DYN_VARS]
                if None in v or any(math.isnan(x) for x in v):
                    continue
                ent["hours"][t[:13]] = (v[0] * 9 / 5 + 32, None, v[2], v[1] * 2.23694, None)
        except (KeyError, IndexError, TypeError):
            _fail("dynamical", "unexpected response")
            return None
        ent["lo"] = a_ if ent["lo"] is None else min(ent["lo"], a_)
        ent["hi"] = b_ if ent["hi"] is None else max(ent["hi"], b_)
    got = ent["hours"].get(t0.strftime("%Y-%m-%dT%H"))
    if got:
        print(f"    {model_key}: from the dynamical.org API")
    return got


def _credits_file():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), ".gribstream_credits.json")


def _credits_used():
    """Credits this machine has spent today (UTC), kept in a small file so separate runs add up."""
    try:
        d = json.load(open(_credits_file()))
        return d["used"] if d.get("day") == datetime.now(timezone.utc).strftime("%Y-%m-%d") else 0
    except Exception:
        return 0


def _credits_add(n):
    try:
        json.dump({"day": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "used": _credits_used() + n}, open(_credits_file(), "w"))
    except OSError:
        pass


def gribstream(model_key, target_time, lat, lon):
    """URMA/RTMA at one hour -> (temp_f, None, cloud, wind_mph, None) or None."""
    token = os.environ.get("GRIBSTREAM_TOKEN")
    if not token or not _enabled("gribstream"):
        return None
    budget = int(os.environ.get("GRIBSTREAM_DAILY_CREDITS", "1200"))       # the free plan; set it lower to keep some for other uses
    if _credits_used() + _CREDITS_PER_HOUR > budget:
        _fail("gribstream", f"today's {budget} credits are used")
        return None
    t0 = target_time.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    body = {"fromTime": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "untilTime": (t0 + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "coordinates": [{"lat": lat, "lon": lon}],
            "variables": [{"name": "TMP", "level": "2 m above ground", "info": ""},
                          {"name": "UGRD", "level": "10 m above ground", "info": ""},
                          {"name": "VGRD", "level": "10 m above ground", "info": ""},
                          {"name": "TCDC", "level": "entire atmosphere (considered as a single layer)", "info": ""}]}
    req = urllib.request.Request(f"https://gribstream.com/api/v2/{model_key}/timeseries",
                                 data=json.dumps(body).encode(), headers={"Authorization": "Bearer " + token})
    try:
        text = urllib.request.urlopen(req, timeout=60).read().decode()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            _fail("gribstream", f"HTTP {e.code}")
        return None          # 404 etc.: this hour is not there, GRIB may have it
    except Exception as e:
        _fail("gribstream", str(e))
        return None
    for r in csv.DictReader(io.StringIO(text)):
        try:
            if not r["forecasted_time"].startswith(t0.strftime("%Y-%m-%dT%H")):
                continue
            temp_f = (float(r["TMP|2 m above ground|"]) - 273.15) * 9 / 5 + 32
            wind = math.hypot(float(r["UGRD|10 m above ground|"]), float(r["VGRD|10 m above ground|"])) * 2.23694
            cloud = float(r["TCDC|entire atmosphere (considered as a single layer)|"])
        except (KeyError, ValueError):
            continue
        if math.isnan(temp_f):
            continue
        _credits_add(_CREDITS_PER_HOUR)
        print(f"    {model_key}: from the GribStream API")
        return temp_f, None, cloud, wind, None
    return None


def openmeteo(model_key, target_time, lat, lon):
    """hrrr_fNN / rrfs_fNN -> Open-Meteo's value for that hour, or None."""
    if not _enabled("openmeteo"):
        return None
    name = "ncep_hrrr_conus" if model_key.startswith("hrrr") else "ncep_rrfs_conus"
    t0 = target_time.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    day = t0.strftime("%Y-%m-%d")
    key = (name, day, round(lat, 4), round(lon, 4))
    if key not in _om_cache:
        q = {"latitude": lat, "longitude": lon, "models": name, "timezone": "UTC",
             "hourly": "temperature_2m,cloud_cover,wind_speed_10m",
             "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "start_date": day, "end_date": day}
        ft = os.environ.get("WEATHER_ELEVATION_FT")
        if ft:
            q["elevation"] = round(float(ft) * 0.3048, 1)
        try:
            d = json.loads(urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q), timeout=30).read().decode())
            h = d["hourly"]
            _om_cache[key] = {t: (a, c, w) for t, a, c, w in zip(h["time"], h["temperature_2m"], h["cloud_cover"], h["wind_speed_10m"])}
        except urllib.error.HTTPError as e:
            if e.code in (429, 403):
                _fail("openmeteo", f"HTTP {e.code}")
            _om_cache[key] = {}
        except Exception as e:
            _fail("openmeteo", str(e))
            return None
    row = _om_cache[key].get(t0.strftime("%Y-%m-%dT%H:%M"))
    if not row or row[0] is None:
        return None
    print(f"    {model_key}: from the Open-Meteo API ({name})")
    return row[0], None, row[1], row[2], None


_GRIB_WANT = (("TMP", "2 m above ground"), ("UGRD", "10 m above ground"), ("VGRD", "10 m above ground"),
              ("TCDC", "entire atmosphere (considered as a single layer)"))


_gdal_grib_ok = True      # False once gdallocationinfo has shown it cannot open a GRIB file (a GDAL build without its GRIB driver, as on some Windows installs)
_grid_cache = {}
_grid_lock = __import__("threading").Lock()      # the four reads run in threads: the grid's coordinates are made once


def _pygrib_values(path, points):
    """The value at each point of the first message of a GRIB file, read with pygrib (pip install pygrib: its Windows wheels carry eccodes). The grid's latitudes and longitudes are worked out once
    per grid shape; a point more than about 0.1 degree from any grid point is outside the grid (None)."""
    import numpy as np
    import pygrib
    g = pygrib.open(path)
    try:
        msg = g[1]
        vals = np.asarray(msg.values, dtype=float)
        key = vals.shape
        with _grid_lock:
            if key not in _grid_cache:
                lats, lons = msg.latlons()
                _grid_cache.clear()
                _grid_cache[key] = (np.asarray(lats), np.asarray(lons))
            lats, lons = _grid_cache[key]
        out = []
        for lat, lon in points:
            dlon = (lons - lon + 180.0) % 360.0 - 180.0
            d2 = (lats - lat) ** 2 + (dlon * math.cos(math.radians(lat))) ** 2
            i = int(np.argmin(d2))
            out.append(float(vals.flat[i]) if d2.flat[i] < 0.1 ** 2 and not np.ma.is_masked(vals.flat[i]) else None)
        return out
    finally:
        g.close()


def _gdal_values(path, points):
    """One line a point from gdallocationinfo: a blank line is a point outside the grid. Raises when GDAL cannot read the file at all."""
    import subprocess
    global _gdal_grib_ok
    coords = "".join(f"{lon} {lat}\n" for lat, lon in points)
    run = subprocess.run(["gdallocationinfo", "-valonly", "-wgs84", path], input=coords.encode(), capture_output=True)
    err = run.stderr.decode(errors="replace")
    if "not recognized" in err or "not available in your installation" in err or "gdal_GRIB" in err:
        _gdal_grib_ok = False                           # no GRIB driver in this GDAL: do not try it again this run
        raise RuntimeError("this GDAL has no GRIB driver")
    lines = run.stdout.decode(errors="replace").splitlines()
    vals = [float(x.split()[0]) if x.strip() else None for x in lines]
    if len(vals) != len(points):
        raise ValueError("gdallocationinfo returned the wrong number of values (%d for %d points)%s" % (len(vals), len(points), (": " + err.strip()[:200]) if err.strip() else ""))
    return vals


def _have_pygrib():
    try:
        import pygrib  # noqa: F401
        import numpy  # noqa: F401
        return True
    except Exception:
        return False


def grib_points(model_key, target_time, points):
    """URMA/RTMA straight from NOAA's AWS bucket without eccodes or Herbie: the .idx, then only the four messages (about 6 MB each) by byte range,
    each read at ALL the points at once with gdallocationinfo (needs GDAL's command line tools). points = [(lat, lon), ...]
    -> [(temp_f, None, cloud, wind_mph, None), ...] in the same order, or None. Several stations cost one download, not one each."""
    import shutil, subprocess, tempfile
    from concurrent.futures import ThreadPoolExecutor
    few = noaa_points(model_key, target_time, points) if len(points) > 1 else None      # one point was tried by extract() already
    if few:
        return few
    if not _enabled("gribfast") or model_key not in ("urma", "rtma"):
        return None
    if not ((_gdal_grib_ok and shutil.which("gdallocationinfo")) or _have_pygrib()):
        return None                                  # neither GDAL's command line tools (with a GRIB driver) nor pygrib
    t0 = target_time.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    base = f"https://noaa-{model_key}-pds.s3.amazonaws.com/{model_key}2p5.{t0:%Y%m%d}/{model_key}2p5.t{t0:%H}z.2dvaranl_ndfd.grb2_wexp"
    try:
        idx = urllib.request.urlopen(base + ".idx", timeout=30).read().decode().splitlines()
    except Exception:
        return None                                  # that hour is not published (yet)
    rows = [l.split(":") for l in idx if l.count(":") >= 4]
    spans = {}
    for i, r in enumerate(rows):
        for name, level in _GRIB_WANT:
            if r[3] == name and r[4] == level:
                spans[name] = (int(r[1]), int(rows[i + 1][1]) - 1 if i + 1 < len(rows) else None)
    if len(spans) < len(_GRIB_WANT):
        return None
    coords = "".join(f"{lon} {lat}\n" for lat, lon in points)

    def one(item):
        name, (a, b) = item
        req = urllib.request.Request(base, headers={"Range": f"bytes={a}-{b if b is not None else ''}"})
        # The file is closed before it is opened again (Windows will not let a second program open a temp file that is still open).
        import os as _os
        fd, path = tempfile.mkstemp(suffix=".grb2")
        try:
            with _os.fdopen(fd, "wb") as f:
                f.write(urllib.request.urlopen(req, timeout=120).read())
            vals = None
            if _gdal_grib_ok and shutil.which("gdallocationinfo"):
                try:
                    vals = _gdal_values(path, points)
                except RuntimeError:
                    vals = None                      # no GRIB driver: pygrib below
            if vals is None:
                if not _have_pygrib():
                    raise RuntimeError("GDAL has no GRIB driver and pygrib is not installed (pip install pygrib)")
                vals = _pygrib_values(path, points)
        finally:
            try:
                _os.remove(path)
            except OSError:
                pass
        return name, vals
    try:
        with ThreadPoolExecutor(4) as ex:
            v = dict(ex.map(one, spans.items()))
    except Exception as e:
        print(f"    {model_key}: fast GRIB read failed ({e})")
        return None
    result = []
    for i in range(len(points)):
        if any(v[k][i] is None for k in v):             # the point is outside the grid this model covers
            print(f"    {model_key}: the point ({points[i][0]}, {points[i][1]}) is outside the grid (CONUS only)")
            result.append(None)
            continue
        tc = v["TMP"][i]
        tc = tc - 273.15 if tc > 150 else tc         # GDAL gives degrees C for temperature, Kelvin if it did not convert
        result.append((tc * 9 / 5 + 32, None, v["TCDC"][i], math.hypot(v["UGRD"][i], v["VGRD"][i]) * 2.23694, None))
    return result


def gribfast(model_key, target_time, lat, lon):
    r = grib_points(model_key, target_time, [(lat, lon)])
    if r and r[0] is not None:
        print(f"    {model_key}: from the AWS file, byte ranges (no eccodes)")
        return r[0]
    return None


def extract(model_key, target_time, lat, lon):
    """The API attempt for a tier; None means use the GRIB download.
    The home station's coordinates never go to a web service: NOAA is asked for a stretch of 256 squares, dynamical.org (only if NOAA fails) for its grid cell index."""
    home = _is_home(lat, lon)
    if model_key in ("urma", "rtma"):
        if home:
            return (noaa(model_key, target_time, lat, lon) or dynamical(model_key, target_time, lat, lon)
                    or gribfast(model_key, target_time, lat, lon))
        return (noaa(model_key, target_time, lat, lon) or dynamical(model_key, target_time, lat, lon)
                or gribstream(model_key, target_time, lat, lon) or gribfast(model_key, target_time, lat, lon))
    if model_key.startswith(("hrrr_f", "rrfs_f")) and not home:
        return openmeteo(model_key, target_time, lat, lon)
    return None
