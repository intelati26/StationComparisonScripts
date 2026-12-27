#!/usr/bin/env python3
"""
forecast_verify.py -- save Wunderground, NWS point, OpenWeather and NBM forecasts (highs,
lows, chance of precipitation) as issued, and score them against airport ASOS observations.

  python forecast_verify.py collect --station KJLN            # run twice a day
  python forecast_verify.py collect --station KJLN,KSGF,KTUL  # several cities
  python forecast_verify.py score                             # everything pooled
  python forecast_verify.py score --station KJLN --issue pm
  python forecast_verify.py score --by-station --csv pairs.csv
  python forecast_verify.py status
  python forecast_verify.py rebuild                           # rework everything from the saved originals
  python forecast_verify.py plot --station KJLN               # 2026-12-27_1630_forecast_KJLN.png
  python forecast_verify.py score --png scores.png
  python forecast_verify.py board --station KJLN              # 2026-12-27_1630_board_KJLN.png: misses so far, latest changes
  python forecast_verify.py stability --station KJLN --png stability.png

Sources
  wu    The Weather Company daily forecast (Wunderground / weather.com),
        WUNDERGROUND_API_KEY in the environment or .env. 5 days by default.
  nws   the api.weather.gov point forecast at the station (14 day/night periods)
  nbm   the National Blend of Models, NBE + NBX text bulletins for the station,
        from NOAA's AWS bucket (to about day 10). Automated guidance, NOT an
        official NWS forecast: a benchmark, and the extension past day 7.
  ow    OpenWeather One Call 4.0, only with OPENWEATHER_API_KEY. Contains data from
        OpenWeather (openweathermap.org), ODbL. Highs to about day 9: its high is
        the calendar day's. Its low is too, which is not an overnight low, and
        its daily chance of rain is for 24 hours; so lows and rain are worked out
        from its hourly forecast, which covers 48 hours: the next night or two.
        The chance for 12 hours is the highest hourly one. Rounded to whole
        degrees, as the others are. 4 calls a station and run.

  google  only drawn, by plot --google (GOOGLE_WEATHER_API_KEY), never saved: the
        Maps Platform terms let daily forecasts be kept for 24 hours only.

Everything is kept: each source's whole answer (forecast_raw, compressed; for
the NWS also the gridpoint data: wind, gusts, sky, rain, snow, ice...) and the
station's reports (forecast_obs). It is saved before it is read, so a mistake
in reading it loses nothing: fix it and run rebuild.

How the comparison is kept fair
  - Forecasts are archived as issued. All sources are fetched in the same run,
    at the ASOS's own coordinates, and share that run's time.
  - A forecast counts only if it was fetched before its window opened.
  - A "low" is the OVERNIGHT low, filed under the evening's date, which is what
    the sources forecast. It is not the calendar-day minimum (that one is
    often set at 12:44 AM by the night before).
  - Truth: max over 7 AM-7 PM and min over 7 PM-8 AM local STANDARD time (the
    NWS MaxT/MinT windows), from the METARs' tenths-of-a-degree groups and
    6-hour max/min groups, and the timed extremes in the NWS climate reports
    (the API loses some METARs). A window whose extreme is not known to
    about 1 F from those and the 5-minute readings is left out, not guessed.
    (Wunderground's night ends at 7 AM and the NBM's windows are wider; only an
    extreme set right at the edge of a window can differ.)
  - Precipitation is yes/no: did 0.01 inch or more fall in the 12 hours (12-00Z
    by day, 00-12Z by night, the NWS PoP periods in the contiguous US; a trace
    is a no). The probabilities get a Brier score, and calling "yes" at 50% or
    more gets a hit rate, false alarm ratio and equitable threat score.
  - Days 8-10 are pooled into one extended tier: one day alone is too noisy.
  - Homogeneous samples: at each lead the table uses only the cases every
    source has, and each head-to-head only the cases both of its sources have.
    Where OpenWeather lacks more than a tenth of the others' cases, the others
    are tabled on all of theirs first, and then everyone on the cases it has.
  - Skill is against the 1991-2020 daily normals; persistence is shown too.
  - Confidence intervals on the difference in MAE come from a circular block
    bootstrap over valid DATES, so neighbouring days, the two runs a day and
    nearby cities do not pass for independent evidence (after Hamill 1999).
    P-values are screened for false discovery across leads (Wilks 2016).

Stability: how much the forecast for one date moves about from run to run
  - change     mean size of a run-to-run change
  - flip-flop  the Flip-Flop Index: (sum of the changes - range) / (runs - 2).
               0 for a forecast that only ever moves one way, however far, so a
               steady march to the right answer costs nothing; going back and
               forth does. (As in the "scores" package, flip_flop_index.)
  - biggest    the largest single change, averaged over dates
  - helped     of all the movement, the share that went toward what happened
  Read it next to the accuracy: a forecast of the normals would be perfectly
  stable and useless. Every source is judged on the same runs.

Days ahead: 1 = tomorrow's high, 1.5 = tomorrow night's low, 0.5 = tonight.
For precipitation a day and the night after it are counted together.
"""
import argparse
import csv
import io
import json
import math
import os
import re
import sqlite3
import sys
import time
import zlib
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from dotenv import find_dotenv, load_dotenv
    load_dotenv(find_dotenv(usecwd=True) or find_dotenv())
except ImportError:
    pass  # dotenv is optional

UTC = timezone.utc
# Not imported from weather_common: that module needs the AMBIENT_* keys.
_DB = os.environ.get("WEATHER_DB_PATH", "weather_archive.db")
DB_PATH = _DB if os.path.isabs(_DB) else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), _DB)

NWS = "https://api.weather.gov"
WU = "https://api.weather.com/v3/wx/forecast/daily/{}day"
GOOGLE = "https://weather.googleapis.com/v1/forecast/days:lookup"
OW = "https://api.openweathermap.org/data/4.0/onecall/timeline/"
NBM = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
NORMALS = "https://noaa-normals-pds.s3.amazonaws.com/normals-daily/1991-2020/access"
GHCN = "https://noaa-ghcn-pds.s3.amazonaws.com/ghcnd-stations.txt"
SOURCES = ("wu", "nws", "ow", "nbm")
MAX_UNSEEN_HOURS = 2     # hours of a truth window allowed without an observation
EXTENDED = 8             # leads from this day on are pooled
MIN_DATES = 30           # dates needed before a difference is given a verdict
FDR = 0.05               # false discovery rate across the leads of one comparison
BOOTSTRAPS = 5000
CHANGE_HOURS = 6         # the board's change is from the last run at least this much older
MIN_RUNS = 4             # runs of one date's forecast needed to judge its stability
WET = {"max": "wet_day", "min": "wet_night"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecast_station (
    station TEXT PRIMARY KEY, name TEXT, latitude REAL, longitude REAL,
    tz TEXT, forecast_url TEXT, normals_id TEXT);
CREATE TABLE IF NOT EXISTS forecast_issued (
    source TEXT NOT NULL, station TEXT NOT NULL,
    run_time TEXT NOT NULL,          -- when it was fetched (UTC), shared by all sources
    element TEXT NOT NULL,           -- 'max' (day) or 'min' (overnight)
    valid_date TEXT NOT NULL,        -- local date; for 'min', the evening's date
    temp_f REAL NOT NULL, pop REAL,
    source_issued TEXT,              -- the source's own issue time
    PRIMARY KEY (source, station, run_time, element, valid_date));
CREATE TABLE IF NOT EXISTS forecast_truth (
    station TEXT NOT NULL,
    element TEXT NOT NULL,           -- max, min (F); wet_day, wet_night (1 or 0)
    valid_date TEXT NOT NULL, value REAL NOT NULL,
    unseen_hours INTEGER,            -- hours of a max/min window with no reading
    PRIMARY KEY (station, element, valid_date));
CREATE TABLE IF NOT EXISTS forecast_normals (
    station TEXT NOT NULL, mmdd TEXT NOT NULL, tmax REAL, tmin REAL,
    PRIMARY KEY (station, mmdd));
CREATE TABLE IF NOT EXISTS forecast_raw (
    source TEXT NOT NULL,            -- wu, nws, nws_grid, ow, nbm; cli = NWS climate reports
    station TEXT NOT NULL,
    run_time TEXT NOT NULL,          -- as in forecast_issued; for cli, the report's id
    body BLOB NOT NULL,              -- the answer as received, zlib-compressed (raw_text())
    PRIMARY KEY (source, station, run_time));
CREATE TABLE IF NOT EXISTS forecast_obs (
    station TEXT NOT NULL, time TEXT NOT NULL,       -- UTC
    temp_c REAL, qc TEXT, raw TEXT,  -- raw: the METAR, when the API has it
    PRIMARY KEY (station, time));
"""


class FetchError(Exception):
    """A failed request. The message never holds the URL (it can carry a key)."""


def get(url, params=None, missing_ok=False, timeout=60, headers=None):
    import requests
    if not hasattr(get, "session"):
        get.session = requests.Session()
        get.session.headers["User-Agent"] = "forecast-verify/1.0"
    host = url.split("/")[2]
    why = ""
    for attempt in range(4):
        if attempt:
            time.sleep(2 ** attempt)
        try:
            r = get.session.get(url, params=params, timeout=timeout, headers=headers)
        except requests.RequestException as e:
            why = type(e).__name__
            continue
        if r.status_code == 200:
            return r
        if r.status_code == 404 and missing_ok:
            return None
        why = f"HTTP {r.status_code}"
        if r.status_code != 429 and r.status_code < 500:
            m = re.search(r'"message"\s*:\s*"([^"]*)"', r.text)
            code = re.search(r'"reason"\s*:\s*"([A-Z_]+)"', r.text)       # Google's, such as BILLING_DISABLED
            detail = "; ".join(x.group(1) for x in (m, code) if x)
            raise FetchError(f"{host}: {why}" + (f" ({detail})" if detail else ""))
    raise FetchError(f"{host}: {why} after 4 tries")


def connect(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    return conn


def save_raw(conn, source, station, run_time, text):
    with conn:
        conn.execute("INSERT OR REPLACE INTO forecast_raw VALUES (?,?,?,?)",
                     (source, station, run_time, zlib.compress(text.encode(), 9)))


def raw_text(body):
    return zlib.decompress(body).decode()


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def window(tz, element, day):
    """The UTC start and end of the window filed under a local date."""
    if element in ("wet_day", "wet_night"):
        start = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        if element == "wet_night":
            start += timedelta(hours=12)
        return start, start + timedelta(hours=12)
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo(tz))
    std = noon.utcoffset() - noon.dst()
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC) - std
    h0, h1 = (7, 19) if element == "max" else (19, 32)
    return midnight + timedelta(hours=h0), midnight + timedelta(hours=h1)


# ---------------------------------------------------------------- stations

def station_info(conn, station):
    row = conn.execute("SELECT * FROM forecast_station WHERE station=?", (station,)).fetchone()
    if row:
        return row
    s = get(f"{NWS}/stations/{station}").json()
    lon, lat = s["geometry"]["coordinates"][:2]
    p = get(f"{NWS}/points/{lat:.4f},{lon:.4f}").json()["properties"]
    with conn:
        conn.execute("INSERT INTO forecast_station VALUES (?,?,?,?,?,?,NULL)",
                     (station, s["properties"]["name"], lat, lon,
                      s["properties"]["timeZone"], p["forecast"]))
    return station_info(conn, station)


def load_normals(conn, info):
    """Daily 1991-2020 normals of the nearest airport climate station (once)."""
    if info["normals_id"]:
        return
    if not hasattr(load_normals, "listing"):
        load_normals.listing = get(GHCN).text.splitlines()
    near = []
    for line in load_normals.listing:
        if line.startswith("USW"):
            dy = (float(line[12:20]) - info["latitude"]) * 111.2
            dx = (float(line[21:30]) - info["longitude"]) * 111.2 * math.cos(math.radians(info["latitude"]))
            if math.hypot(dx, dy) < 10:
                near.append((math.hypot(dx, dy), line[:11]))
    for km, sid in sorted(near):
        r = get(f"{NORMALS}/{sid}.csv", missing_ok=True)
        if r is None:
            continue
        rows = []
        for d in csv.DictReader(io.StringIO(r.text)):
            try:
                hi, lo = float(d["DLY-TMAX-NORMAL"]), float(d["DLY-TMIN-NORMAL"])
            except (KeyError, ValueError):
                continue
            if hi > -100 and lo > -100:      # -9999, -7777: missing
                rows.append((info["station"], f"{int(d['month']):02d}-{int(d['day']):02d}", hi, lo))
        if len(rows) >= 365:
            with conn:
                conn.executemany("INSERT OR REPLACE INTO forecast_normals VALUES (?,?,?,?)", rows)
                conn.execute("UPDATE forecast_station SET normals_id=? WHERE station=?",
                             (sid, info["station"]))
            print(f"  normals: {sid}, {km:.1f} km away")
            return
    print(f"  no 1991-2020 normals within 10 km of {info['station']}: no skill score for it")
    with conn:
        conn.execute("UPDATE forecast_station SET normals_id='none' WHERE station=?", (info["station"],))


# --------------------------------------------------------------- forecasts
# Each source's answer is fetched as text, saved, and then read by its parser,
# which returns (source's issue time, [(element, valid date, temp F, PoP %)]).

def parse_nws(text, info):
    p, out = json.loads(text)["properties"], []
    for x in p["periods"]:
        start = datetime.fromisoformat(x["startTime"])
        day = start.date()
        if not x["isDaytime"] and start.hour < 12:      # "Overnight": last evening's night
            day -= timedelta(days=1)
        temp = x["temperature"]
        if x["temperatureUnit"] == "C":
            temp = temp * 9 / 5 + 32
        out.append(("max" if x["isDaytime"] else "min", day, temp,
                    (x.get("probabilityOfPrecipitation") or {}).get("value")))
    return p["updateTime"], out


def parse_wu(text, info):
    j = json.loads(text)
    part, out = j["daypart"][0], []
    for i, valid in enumerate(j["validTimeLocal"]):
        for k, element in ((2 * i, "max"), (2 * i + 1, "min")):
            temp = part["temperature"][k]
            if temp is None:                            # today's day part, once it has passed
                continue
            if part["dayOrNight"][k] != ("D" if element == "max" else "N"):
                raise FetchError("api.weather.com: day parts are not in the expected order")
            out.append((element, date.fromisoformat(valid[:10]), temp, part["precipChance"][k]))
    issued = datetime.fromtimestamp(min(j["expirationTimeUtc"]), UTC)
    return "expires " + issued.isoformat(), out


def fetch_wu(info, days, key):
    r = get(WU.format(days), {"geocode": f"{info['latitude']:.4f},{info['longitude']:.4f}",
                              "format": "json", "units": "e", "language": "en-US", "apiKey": key})
    return r.text


def fetch_ow(info, key):
    """(answer, what went wrong with its hourly part or None). The answer's links to
    the next page hold the key, so they are never kept."""
    ask = {"lat": f"{info['latitude']:.4f}", "lon": f"{info['longitude']:.4f}", "units": "imperial", "appid": key}
    daily = get(OW + "1day", ask).json()
    out, problem, start = {"daily": daily["data"], "hourly": []}, None, {}
    try:
        for _ in range(3):                              # 20 hours a page, 48 in all
            j = get(OW + "1h", {**ask, **start}).json()
            out["hourly"] += j["data"]
            after = parse_qs(urlsplit(j.get("next") or "").query).get("start")
            if not after:
                break
            start = {"start": after[0]}
    except FetchError as e:
        problem = f"no lows or rain chances, hourly forecast: {e}"
    text = json.dumps(out)
    if key in text:
        raise FetchError("api.openweathermap.org: the key is in the answer; not saved")
    return text, problem


def parse_ow(text, info):
    j, tz, out = json.loads(text), ZoneInfo(info["tz"]), {}
    whole = lambda t: math.floor(t + 0.5)
    for x in j["daily"]:
        out["max", datetime.fromtimestamp(x["dt"], tz).date()] = [whole(x["temp"]["max"]), None]
    hours = {datetime.fromtimestamp(x["dt"], UTC): x for x in j["hourly"]}
    for day in sorted({t.astimezone(tz).date() for t in hours}):
        start, end = window(info["tz"], "min", day)
        night = [start + timedelta(hours=h) for h in range(int((end - start).total_seconds() // 3600) + 1)]
        if all(t in hours for t in night):
            out["min", day] = [whole(min(hours[t]["temp"] for t in night)), None]
        for element, period in WET.items():
            start = window(info["tz"], period, day)[0]
            part = [start + timedelta(hours=h) for h in range(12)]
            if (element, day) in out and all(t in hours for t in part):
                out[element, day][1] = round(100 * max(hours[t]["pop"] for t in part))
    return None, [(e, d, t, p) for (e, d), (t, p) in out.items()]


def parse_google(j):
    """Highs and lows are of Google's day, 7 AM to 7 AM local, not of the day and night parts."""
    out = []
    for x in j["forecastDays"]:
        day = date(*(x["displayDate"][k] for k in ("year", "month", "day")))
        for element, temp, part in (("max", "maxTemperature", "daytimeForecast"),
                                    ("min", "minTemperature", "nighttimeForecast")):
            if "degrees" in x.get(temp, {}):
                pop = x.get(part, {}).get("precipitation", {}).get("probability", {}).get("percent")
                out.append((element, day, x[temp]["degrees"], pop))
    return out


def fetch_google(info, key):
    r = get(GOOGLE, {"location.latitude": f"{info['latitude']:.4f}", "location.longitude": f"{info['longitude']:.4f}",
                     "days": 10, "pageSize": 10, "unitsSystem": "IMPERIAL"}, headers={"X-Goog-Api-Key": key})
    return parse_google(r.json())


def fetch_nbm_bulletins(now):
    """The newest run that has both extended bulletins: (run time, [text, text])."""
    for back in range(30):
        run = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=back)
        if run.hour % 6 > 1:                            # 00/01, 06/07, 12/13, 18/19Z
            continue
        base = f"{NBM}/blend.{run:%Y%m%d}/{run:%H}/text/blend_"
        texts = []
        for kind in ("nbx", "nbe"):
            r = get(f"{base}{kind}tx.t{run:%H}z", missing_ok=True, timeout=180)
            if r is None:
                break
            texts.append(r.content.decode("ascii", "replace"))
        if len(texts) == 2:
            return run, texts
    raise FetchError("no NBM bulletins in the last 30 hours")


def nbm_blocks(run, texts, info):
    """The station's own part of the bulletins, as JSON."""
    blocks = []
    for text in texts:
        m = re.search(rf"^ *{re.escape(info['station'])} +NBM.*$", text, re.M)
        if m:
            end = re.search(r"^ *\S+ +NBM .*GUIDANCE", text[m.end():m.end() + 20000], re.M)
            blocks.append(text[m.start():m.end() + (end.start() if end else 6000)].rstrip() + "\n")
    return json.dumps({"run": run.isoformat(), "blocks": blocks})


def parse_nbm(text, info):
    saved, out = json.loads(text), {}
    run = parse_time(saved["run"])
    for text in saved["blocks"]:
        m = re.search(rf"^ *{re.escape(info['station'])} +NBM.*$", text, re.M)
        if not m:
            continue
        rows = {}
        for line in text[m.end():m.end() + 6000].splitlines()[2:]:     # past the row of dates
            tag = line[:5].strip()
            if not tag or " NBM " in line:
                break
            if tag in ("FHR", "TXN", "P12"):
                rows[tag] = line
            if len(rows) == 3:
                break
        if "FHR" not in rows or "TXN" not in rows:
            continue
        # fixed columns: a value ends where its forecast hour ends
        hours = [(int(x.group()), x.end()) for x in re.finditer(r"\d+", rows["FHR"])]
        for fhr, end in hours:
            cell = rows["TXN"][end - 3:end].strip(" |")
            if not re.fullmatch(r"-?\d+", cell) or int(cell) <= -88:
                continue
            valid = run + timedelta(hours=fhr)
            if valid.hour not in (0, 12):
                raise FetchError(f"NBM: unexpected column at {valid:%H}Z")
            element = "max" if valid.hour == 0 else "min"
            local = (valid - timedelta(hours=6 if element == "max" else 12)).astimezone(ZoneInfo(info["tz"]))
            pop = rows.get("P12", "")[end - 3:end].strip(" |")
            out[element, local.date()] = (int(cell), int(pop) if pop.isdigit() else None)
    if not out:
        raise FetchError(f"NBM: {info['station']} is not in the bulletins")
    return run.isoformat(), [(e, d, t, p) for (e, d), (t, p) in out.items()]


PARSERS = {"wu": parse_wu, "nws": parse_nws, "ow": parse_ow, "nbm": parse_nbm}


def save_forecast(conn, source, info, run_time, text):
    """Read one saved answer into forecast_issued: (issue time, rows)."""
    try:
        issued, rows = PARSERS[source](text, info)
        rows = [(source, info["station"], run_time, e, d.isoformat(), float(t), p, issued) for e, d, t, p in rows]
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise FetchError(f"could not read the answer ({type(e).__name__}: {e}); it is saved, for rebuild") from None
    if not rows:
        raise FetchError("the answer holds no forecast; it is saved, for rebuild")
    with conn:
        conn.executemany("INSERT OR REPLACE INTO forecast_issued VALUES (?,?,?,?,?,?,?,?)", rows)
    return issued, rows


# ------------------------------------------------------------------- truth

def c_to_f(c):
    return c * 9 / 5 + 32


def signed(group):
    return (-1 if group[0] == "1" else 1) * int(group[1:]) / 10


def six_hourly(t):
    """The scheduled 6-hourly report (about 05:53, 11:53, 17:53, 23:53Z), not a special after it."""
    return t.minute >= 40 and t.hour % 6 == 5


def parse_obs(features):
    """exact: {time: F} from tenths; coarse: {time: F} from all readings;
    six: [(time, max F or None, min F or None)] from the 6-hour groups."""
    exact, coarse, six, bare = {}, {}, [], {}
    minutes = defaultdict(int)
    for f in features:
        p = f["properties"]
        t = parse_time(p["timestamp"])
        raw, temp = p.get("rawMessage") or "", p["temperature"]
        if temp.get("qualityControl") in ("X", "Q"):    # failed or questioned
            continue
        if temp["value"] is not None:
            coarse[t] = c_to_f(temp["value"])
        remarks = raw.partition(" RMK ")[2]
        m = re.search(r"\bT([01]\d{3})(?:[01]\d{3})?\b", remarks)
        if m:
            exact[t] = c_to_f(signed(m.group(1)))
            if raw.startswith(("METAR", "K", "P")):
                minutes[t.minute] += 1
            # a space must follow: "PK WND 20031/1656" is wind, not a minimum
            hi = re.search(r" 1([01]\d{3})(?= |$)", remarks)
            lo = re.search(r" 2([01]\d{3})(?= |$)", remarks)
            if (hi or lo) and six_hourly(t):
                six.append((t, c_to_f(signed(hi.group(1))) if hi else None,
                            c_to_f(signed(lo.group(1))) if lo else None))
        elif temp["value"] is not None and not raw:
            bare[t] = coarse[t]
    if minutes:                 # an hourly report whose raw text the API lost is still in tenths
        usual = max(minutes, key=minutes.get)
        exact.update({t: v for t, v in bare.items() if t.minute == usual})
    return exact, coarse, six


def fetch_climate_reports(conn, info, first, last):
    """Save the NWS daily climate reports (CLI) that are not saved yet."""
    station = info["station"]
    have = {r[0] for r in conn.execute("SELECT run_time FROM forecast_raw WHERE source='cli' AND station=?", (station,))}
    listing = get(f"{NWS}/products/types/CLI/locations/{station[1:]}", missing_ok=True)
    for x in listing.json()["@graph"] if listing else []:
        key = f"{x['issuanceTime']} {x['id']}"
        if key not in have and first < parse_time(x["issuanceTime"]) < last + timedelta(days=1):
            save_raw(conn, "cli", station, key, get(f"{NWS}/products/{x['id']}").json()["productText"])


def climate_reports(conn, info):
    """{(element, time): F}, the timed extremes in the saved climate reports,
    and the set of dates they give as dry. They come from the ASOS itself, so
    they survive a lost METAR."""
    latest = {}
    for r in conn.execute("SELECT body FROM forecast_raw WHERE source='cli' AND station=? ORDER BY run_time",
                          (info["station"],)):
        text = raw_text(r["body"])
        m = re.search(r"CLIMATE SUMMARY FOR (\w+ \d+,? \d{4})", text)
        if m:                                           # a later report replaces an earlier one
            latest[datetime.strptime(m.group(1).replace(",", ""), "%B %d %Y")] = text
    out, dry = {}, set()
    for day, text in latest.items():
        if re.search(r"^ +YESTERDAY +(0\.00|T)\b", text.partition("PRECIPITATION (IN)")[2], re.M):
            dry.add(day.date())
        noon = (day + timedelta(hours=12)).replace(tzinfo=ZoneInfo(info["tz"]))
        offset = noon.utcoffset() - (timedelta(0) if "(LDT)" in text else noon.dst())
        for word, element in (("MAXIMUM", "max"), ("MINIMUM", "min")):
            m = re.search(rf"^ +{word} +(-?\d+)R? +(\d{{1,2}}):?(\d\d) ([AP])M", text, re.M)
            if m:
                hour = int(m.group(2)) % 12 + (12 if m.group(4) == "P" else 0)
                t = day + timedelta(hours=hour, minutes=int(m.group(3))) - offset
                out[element, t.replace(tzinfo=UTC)] = float(m.group(1))
    return out, dry


def extreme(obs, reports, element, start, end):
    """(whole F, hours unseen) of a window, or None if it cannot be trusted."""
    exact, coarse, six = obs
    sign = 1 if element == "max" else -1                # minima as maxima of the negative
    values = [sign * v for t, v in exact.items() if start <= t <= end]
    seen = {int((t - start).total_seconds() // 3600) for t in exact if start <= t < end}
    if not values:
        return None
    pinned = set()                                      # hours whose extreme is known, not sampled
    limit = {}                                          # hour: no reading in it can have passed this
    for t, hi, lo in six:
        v = hi if element == "max" else lo
        t0 = t - timedelta(hours=6)
        if v is None or t <= start or t0 >= end:
            continue
        spans = [h for h in range(int((end - start).total_seconds() // 3600))
                 if t0 <= start + timedelta(hours=h, minutes=10) and start + timedelta(hours=h, minutes=50) <= t]
        limit.update({h: sign * v for h in spans})
        if t0 < start or t > end:
            # Partly outside the window: usable only if the outside part was
            # observed and clearly did not set the extreme.
            outside = [sign * x for s, x in coarse.items() if t0 <= s <= t and not start <= s <= end]
            if not outside or max(outside) > sign * v - 1.0:
                continue
        values.append(sign * v)
        pinned.update(spans)
    seen |= pinned
    official = [sign * v for (e, t), v in reports.items() if e == element and start <= t <= end]
    values += official
    unseen = int((end - start).total_seconds() // 3600) - len(seen)
    best = max(values)
    # 5-minute readings are whole Celsius: too coarse to use, good enough to
    # show that the reports missed the peak.
    rough = [sign * v for t, v in coarse.items() if start <= t <= end]
    if unseen > MAX_UNSEEN_HOURS or max(rough, default=best) > best + 1.5:
        return None
    # Hourly readings alone can miss the peak by a couple of degrees. Near the
    # extreme they count only if a 6-hour group rules out more than 1 F beyond
    # it, or if readings of any kind are at most half an hour apart.
    if not (official and max(official) == best):
        times = sorted(set(exact) | set(coarse))
        for t in (t for t, v in exact.items() if start <= t < end and sign * v > best - 3):
            h = int((t - start).total_seconds() // 3600)
            if h in pinned or limit.get(h, math.inf) <= best + 1.1:
                continue
            a, b = start + timedelta(hours=h), start + timedelta(hours=h + 1)
            near = [x for x in times if a - timedelta(minutes=30) <= x <= b + timedelta(minutes=30)]
            if near[0] > a or near[-1] < b or any(
                    y - x > timedelta(minutes=30) for x, y in zip(near, near[1:])):
                return None
    return math.floor(sign * best + 0.5), unseen


def wet(features, dry_dates, element, day, start, end):
    """1 if 0.01 inch or more was reported in the 12 hours, 0 if none, None if unknown."""
    dry_blocks = set()
    for f in features:
        raw, t = f["properties"].get("rawMessage") or "", parse_time(f["properties"]["timestamp"])
        remarks = raw.partition(" RMK ")[2]
        if not start < t < end or "AO2" not in remarks or "PNO" in remarks:
            continue
        hour = re.search(r" P(\d{4})\b", remarks)
        six = re.search(r" 6(\d{4})\b", remarks)         # the last 6 (or 3) hours
        if any(m and int(m.group(1)) > 0 for m in (hour, six)):
            return 1
        # the full 6-hourly report carries the max/min groups; without a
        # precipitation group it says that none fell
        if six_hourly(t) and re.search(r" 1[01]\d{3} 2[01]\d{3}(?= |$)", remarks):
            dry_blocks.add(t.hour)
    # a 12-hour day lies inside one calendar day, a night in two
    dates = {day} if element == "wet_day" else {day, day + timedelta(days=1)}
    return 0 if len(dry_blocks) == 2 or dates <= dry_dates else None


def update_truth(conn, info, now, redo=False):
    have = set() if redo else {(r["element"], r["valid_date"]) for r in conn.execute(
        "SELECT element, valid_date FROM forecast_truth WHERE station=?", (info["station"],))}
    today, wanted = now.astimezone(ZoneInfo(info["tz"])).date(), []
    for back in range(0, 7):                            # the API keeps about a week
        for element in ("max", "min", *WET.values()):
            day = today - timedelta(days=back)
            start, end = window(info["tz"], element, day)
            if (element, day.isoformat()) not in have and end + timedelta(minutes=30) < now \
                    and start - timedelta(hours=6) > now - timedelta(days=6, hours=18):
                wanted.append((element, day, start, end))
    if not wanted:
        return 0, 0
    first = min(w[2] for w in wanted) - timedelta(hours=7)
    last = max(w[3] for w in wanted) + timedelta(hours=7)
    fetch_obs(conn, info, first, min(last, now))
    fetch_climate_reports(conn, info, first, last)
    return settle(conn, info, wanted, redo)


def fetch_obs(conn, info, first, last):
    """Save the station's reports between two times."""
    url = f"{NWS}/stations/{info['station']}/observations"
    params = {"start": first.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "end": last.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 500}
    for _ in range(20):
        j = get(url, params).json()
        with conn:
            for f in j["features"]:
                p = f["properties"]
                # a later answer may have lost the METAR that an earlier one had
                conn.execute("""INSERT INTO forecast_obs VALUES (?,?,?,?,?) ON CONFLICT (station, time) DO UPDATE SET
                                temp_c = COALESCE(excluded.temp_c, temp_c), qc = excluded.qc,
                                raw = COALESCE(excluded.raw, raw)""",
                             (info["station"], parse_time(p["timestamp"]).isoformat(), p["temperature"]["value"],
                              p["temperature"].get("qualityControl"), p.get("rawMessage") or None))
        url, params = (j.get("pagination") or {}).get("next"), None
        if not url or not j["features"] or parse_time(j["features"][-1]["properties"]["timestamp"]) <= first:
            break


def so_far(conn, info, element, day, now):
    """The highest or lowest reading, F, of a period that is still running, or
    whether 0.01 inch has fallen in it yet. None without a reading."""
    start, end = window(info["tz"], element, day)
    if element in WET.values():
        reports = [{"properties": {"timestamp": r[0], "rawMessage": r[1]}} for r in conn.execute(
            "SELECT time, raw FROM forecast_obs WHERE station=? AND time BETWEEN ? AND ?",
            (info["station"], start.isoformat(), min(end, now).isoformat()))]
        if not any(r["properties"]["rawMessage"] for r in reports):
            return None
        return wet(reports, set(), element, day, start, end) == 1
    temps = [c_to_f(r[0]) for r in conn.execute(
        """SELECT temp_c FROM forecast_obs WHERE station=? AND time BETWEEN ? AND ? AND temp_c IS NOT NULL
           AND COALESCE(qc, '') NOT IN ('X', 'Q')""",
        (info["station"], start.isoformat(), min(end, now).isoformat()))]
    return (max if element == "max" else min)(temps) if temps else None


def settle(conn, info, wanted, redo):
    """Work out the wanted windows from the saved reports: (settled, not settled)."""
    station, saved = info["station"], 0
    reports, dry_dates = climate_reports(conn, info)
    with conn:
        for element, day, start, end in wanted:
            features = [{"properties": {"timestamp": r["time"], "rawMessage": r["raw"],
                                        "temperature": {"value": r["temp_c"], "qualityControl": r["qc"]}}}
                        for r in conn.execute("SELECT * FROM forecast_obs WHERE station=? AND time BETWEEN ? AND ?",
                                              (station, (start - timedelta(hours=7)).isoformat(),
                                               (end + timedelta(hours=7)).isoformat()))]
            if element in WET.values():
                value = wet(features, dry_dates, element, day, start, end)
                found = None if value is None else (value, None)
            else:
                found = extreme(parse_obs(features), reports, element, start, end)
            if found:
                conn.execute("INSERT OR REPLACE INTO forecast_truth VALUES (?,?,?,?,?)",
                             (station, element, day.isoformat(), *found))
                saved += 1
            elif redo and features:     # what was saved cannot be confirmed
                conn.execute("DELETE FROM forecast_truth WHERE station=? AND element=? AND valid_date=?",
                             (station, element, day.isoformat()))
    return saved, len(wanted) - saved


def rebuild(conn, args):
    """Read every saved original again: the forecasts, and the observed values."""
    failures = 0
    info = {r["station"]: r for r in conn.execute("SELECT * FROM forecast_station")}
    counts = defaultdict(int)
    for source, station, run_time in conn.execute(
            "SELECT source, station, run_time FROM forecast_raw ORDER BY 1, 2, 3").fetchall():
        if source not in PARSERS:
            continue
        body = conn.execute("SELECT body FROM forecast_raw WHERE source=? AND station=? AND run_time=?",
                            (source, station, run_time)).fetchone()[0]
        try:
            save_forecast(conn, source, info[station], run_time, raw_text(body))
            counts[source] += 1
        except FetchError as e:
            print(f"FAILED  {station} {source} {run_time}: {e}", file=sys.stderr)
            failures += 1
    print("Forecasts read again: " + (", ".join(f"{s} {n}" for s, n in counts.items()) or "none saved"))
    for station, i in info.items():
        first, last = conn.execute("SELECT MIN(time), MAX(time) FROM forecast_obs WHERE station=?", (station,)).fetchone()
        if not first:
            continue
        first, last, wanted = parse_time(first), parse_time(last), []
        day = first.astimezone(ZoneInfo(i["tz"])).date() - timedelta(days=1)
        while day <= last.date():
            for element in ("max", "min", *WET.values()):
                start, end = window(i["tz"], element, day)
                if start >= first and end <= last:
                    wanted.append((element, day, start, end))
            day += timedelta(days=1)
        saved, holes = settle(conn, i, wanted, True)
        print(f"{station}  {saved} observed values worked out again, {holes} not settled")
    return 1 if failures else 0


# ----------------------------------------------------------------- collect

def collect(conn, args):
    stations = split(args.station, str.upper)
    sources = split(args.sources)
    now = datetime.now(UTC).replace(microsecond=0)
    key = os.environ.get("WUNDERGROUND_API_KEY")
    failures, bulletins = [], None

    if "wu" in sources and not key:
        failures.append("wu: WUNDERGROUND_API_KEY is not in the environment or .env")
        sources.remove("wu")
    ow_key = os.environ.get("OPENWEATHER_API_KEY")
    if "ow" in sources and not ow_key:
        if split(args.sources) != list(SOURCES):                    # optional, unless asked for by name
            failures.append("ow: OPENWEATHER_API_KEY is not in the environment or .env")
        sources.remove("ow")
    if "nbm" in sources:
        try:
            bulletins = fetch_nbm_bulletins(now)
        except FetchError as e:
            failures.append(f"nbm: {e}")
            sources.remove("nbm")

    for station in stations:
        try:
            info = station_info(conn, station)
        except FetchError as e:
            failures.append(f"{station}: {e}")
            continue
        print(f"{station}  {info['name']}")
        for source in sources:
            run_time = now.isoformat()
            try:
                if source == "wu":
                    text = fetch_wu(info, args.wu_days, key)
                elif source == "nws":
                    text = get(info["forecast_url"]).text
                elif source == "ow":
                    text, problem = fetch_ow(info, ow_key)
                    if problem:
                        failures.append(f"{station} ow: {problem}")
                else:
                    text = nbm_blocks(*bulletins, info)
                save_raw(conn, source, station, run_time, text)
                issued, rows = save_forecast(conn, source, info, run_time, text)
            except FetchError as e:
                failures.append(f"{station} {source}: {e}")
                continue
            except (KeyError, TypeError, ValueError) as e:
                failures.append(f"{station} {source}: unexpected answer ({type(e).__name__})")
                continue
            if source == "nws":
                age = (now - parse_time(issued)).total_seconds() / 3600
                if age > 18:
                    print(f"  warning: the NWS forecast is {age:.0f} h old")
                try:                                    # not scored: kept for later
                    save_raw(conn, "nws_grid", station, run_time, get(info["forecast_url"].rsplit("/", 1)[0]).text)
                except FetchError as e:
                    failures.append(f"{station} nws_grid: {e}")
            print(f"  {source:<4}{len(rows):3d} periods, to {max(r[4] for r in rows)}")
        try:
            saved, holes = update_truth(conn, info, now, args.redo_obs)
            print(f"  obs {saved:3d} new observed values" + (f", {holes} not settled yet (gaps in the observations)" if holes else ""))
            load_normals(conn, info)
        except FetchError as e:
            failures.append(f"{station} observations/normals: {e}")
        time.sleep(args.pause)

    for f in failures:
        print(f"FAILED  {f}", file=sys.stderr)
    return 1 if failures else 0


# ------------------------------------------------------------------- score

def load_cases(conn, stations, sources, issue):
    """{(element, days ahead): {(station, run, valid date, period): {source: value, obs, climo, persist}}}
    with elements max, min and wet, and every lead of day 8 or more under 8."""
    info = {r["station"]: r for r in conn.execute("SELECT * FROM forecast_station")}
    truth = {(r["station"], r["element"], r["valid_date"]): r["value"]
             for r in conn.execute("SELECT * FROM forecast_truth")}
    normals = {(r["station"], r["mmdd"]): r for r in conn.execute("SELECT * FROM forecast_normals")}
    cases = defaultdict(dict)

    def add(r, element, value):
        """element: max, min, wet_day or wet_night"""
        s, is_wet = r["station"], element in WET.values()
        obs = truth.get((s, element, r["valid_date"]))
        if obs is None or value is None:
            return
        tz, run, day = info[s]["tz"], parse_time(r["run_time"]), date.fromisoformat(r["valid_date"])
        local = run.astimezone(ZoneInfo(tz))
        if run >= window(tz, element, day)[0] or (issue != "all" and issue != ("am" if local.hour < 12 else "pm")):
            return
        lead = min((day - local.date()).days, EXTENDED)
        group = cases["wet" if is_wet else element, lead]
        key = (s, r["run_time"], r["valid_date"], element)
        if key not in group:
            normal = persist = None
            if not is_wet:
                # an overnight low usually falls on the next morning's date
                mmdd = (day + timedelta(days=element == "min")).strftime("%m-%d")
                normal = normals.get((s, mmdd)) or normals.get((s, "02-28"))
            for back in range(0, 7):                    # last one complete when the forecast was made
                d = local.date() - timedelta(days=back)
                if window(tz, element, d)[1] <= run and (s, element, d.isoformat()) in truth:
                    persist = truth[s, element, d.isoformat()]
                    break
            group[key] = {"obs": obs, "persist": persist,
                          "climo": normal["tmax" if element == "max" else "tmin"] if normal else None}
        group[key][r["source"]] = value

    for r in conn.execute("SELECT * FROM forecast_issued"):
        if r["source"] in sources and (not stations or r["station"] in stations):
            add(r, r["element"], r["temp_f"])
            add(r, WET[r["element"]], None if r["pop"] is None else r["pop"] / 100)
    return cases


def shared(group, here):
    """[(sources, the cases they all have)]. OpenWeather's lows and rain reach only 48
    hours: where that would cost the others over a tenth of their cases, they come
    first without it."""
    common = lambda who: {k: c for k, c in group.items() if all(s in c for s in who)}
    core = [s for s in here if s != "ow"]
    full, base = common(here), common(core) if core else {}
    if "ow" in here and len(full) < 0.9 * len(base):
        return [(core, base)] + ([(here, full)] if full else [])
    return [(here, full)] if full else []


def block_bootstrap(diffs_by_date, lead, rng):
    """Mean difference, 95% interval and two-sided p, resampling blocks of dates."""
    import numpy as np
    days = sorted(diffs_by_date)
    total = np.array([sum(diffs_by_date[d]) for d in days], float)
    count = np.array([len(diffs_by_date[d]) for d in days], float)
    n, mean = len(days), total.sum() / count.sum()
    # Errors at a lead of h days are correlated over about h days. The block
    # length and the widening below were checked on simulated series with no
    # real difference: 5-6% false alarms at p<.05 from 90 dates, 5-8% at 30
    # (plain blocks of n^(1/3) gave 10-16% at 30).
    length = min(max(1, n // 3), max(lead + 1, math.ceil(2 * n ** (1 / 3))))
    starts = rng.integers(0, n, (BOOTSTRAPS, math.ceil(n / length)))
    idx = ((starts[:, :, None] + np.arange(length)) % n).reshape(BOOTSTRAPS, -1)[:, :n]
    means = total[idx].sum(1) / count[idx].sum(1)
    means = mean + (means - mean) * math.sqrt(n / (n - length)) * (1 + 1.2 * length / n)
    lo, hi = np.percentile(means, [2.5, 97.5])
    p = (1 + np.sum(np.abs(means - mean) >= abs(mean))) / (BOOTSTRAPS + 1)
    return mean, lo, hi, p


def passes_fdr(pvalues):
    """Benjamini-Hochberg: the largest p-value that still counts (0 if none)."""
    ranked = sorted(pvalues)
    return max((p for i, p in enumerate(ranked, 1) if p <= FDR * i / len(ranked)), default=0)


def tier(lead):
    return f"{EXTENDED}-10" if lead == EXTENDED else str(lead)


def temperature_rows(rows, here):
    import numpy as np
    mse_climo = 0
    if all(c["climo"] is not None for c in rows):
        mse_climo = np.mean([(c["climo"] - c["obs"]) ** 2 for c in rows])
    for s in here + ["persist", "climo"]:
        err = np.array([c[s] - c["obs"] for c in rows if c[s] is not None])
        if len(err) < 0.9 * len(rows):      # persistence has nothing to go on in the first days
            continue
        skill = f"{1 - np.mean(err ** 2) / mse_climo:7.2f}" if mse_climo else f"{'--':>7}"
        yield (f"{s:<8}{np.abs(err).mean():6.2f}{err.mean():+7.2f}{np.sqrt((err ** 2).mean()):7.2f}"
               f"{100 * (np.abs(err) <= 3).mean():5.0f}%{skill}")


def precipitation_rows(rows, here):
    import numpy as np
    obs = np.array([c["obs"] for c in rows])
    base = obs.mean()
    ratio = lambda a, b, f="{:.0%}": f.format(a / b) if b else "--"
    for s in here:
        p = np.array([c[s] for c in rows])
        brier, yes = np.mean((p - obs) ** 2), p >= 0.5
        hits, called, fell = (yes & (obs == 1)).sum(), yes.sum(), obs.sum()
        chance = called * fell / len(rows)
        yield (f"{s:<8}{brier:6.3f}{ratio(base * (1 - base) - brier, base * (1 - base), '{:.2f}'):>7}"
               f"{p.mean():7.0%}{base:7.0%}{ratio(hits, fell):>7}{ratio(called - hits, called):>7}"
               f"{ratio(hits - chance, called + fell - hits - chance, '{:.2f}'):>7}")


def paired_diffs(group, a, b, element):
    """{valid date: [loss of a - loss of b]} over the cases both have."""
    diffs = defaultdict(list)
    for k, c in group.items():
        if a in c and b in c:
            ea, eb = c[a] - c["obs"], c[b] - c["obs"]
            diffs[k[2]].append(ea * ea - eb * eb if element == "wet" else abs(ea) - abs(eb))
    return diffs


def report(cases, sources, title):
    import numpy as np
    rng = np.random.default_rng(0)
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")
    temp_head = f"{'':<8}{'MAE':>6}{'bias':>7}{'RMSE':>7}{'<=3F':>6}{'skill':>7}"
    temp_note = "F; bias = forecast - observed; skill = 1 - MSE/MSE of the normals"
    for element, name, note, head, lines, measure in (
            ("max", "HIGHS", temp_note, temp_head, temperature_rows, "MAE"),
            ("min", "OVERNIGHT LOWS", temp_note, temp_head, temperature_rows, "MAE"),
            ("wet", "PRECIPITATION, YES OR NO", "Brier: 0 is perfect; skill is against the sample's own\n"
             "wet frequency; hits, false alarms and ETS call it a yes at 50% or more",
             f"{'':<8}{'Brier':>6}{'skill':>7}{'chance':>7}{'fell':>7}{'hits':>7}{'false':>7}{'ETS':>7}",
             precipitation_rows, "Brier score")):
        leads = sorted(k[1] for k in cases if k[0] == element)
        if not leads:
            continue
        night = 0.5 if element == "min" else 0
        label = lambda lead: tier(lead) if lead == EXTENDED else f"{lead + night:g}"
        print(f"\n{name}   {note}\n{'days':>5} {'dates':>5} {'cases':>5}  {head}")
        tests = defaultdict(list)
        for lead in leads:
            group = cases[element, lead]
            here = [s for s in sources if any(s in c for c in group.values())]
            blocks = shared(group, here)
            for who, common in blocks:
                left = f"{label(lead):>5} {len({k[2] for k in common}):5d} {len(common):5d}  "
                for line in lines(list(common.values()), who):
                    print(left + line)
                    left = " " * len(left)
                if len(group) > len(common):
                    print(f"{left}({len(group) - len(common)} cases left out: not every source had them)")
            if not blocks:
                print(f"{label(lead):>5}  no case that {', '.join(here)} all have")
            for i, a in enumerate(here):
                for b in here[i + 1:]:
                    diffs = paired_diffs(group, a, b, element)
                    if len(diffs) >= 5:
                        span = 10 if lead == EXTENDED else lead
                        tests[a, b].append((lead, len(diffs), *block_bootstrap(diffs, span, rng)))
        places = 3 if element == "wet" else 2
        for (a, b), found in sorted(tests.items(), key=lambda t: "nbm" in t[0]):
            cut = passes_fdr([t[5] for t in found if t[1] >= MIN_DATES])
            guidance = " (guidance, not an official forecast)" if b == "nbm" else ""
            print(f"\n  {a} against {b}{guidance}: difference in {measure}, 95% interval; negative = {a} better")
            for lead, n, mean, lo, hi, p in found:
                verdict = (f"too early to say ({n} of {MIN_DATES} dates)" if n < MIN_DATES else
                           "no clear difference" if p > cut else f"{a if mean < 0 else b} better")
                print(f"  {label(lead):>5}  {mean:+.{places}f}  [{lo:+.{places}f}, {hi:+.{places}f}]"
                      f"  p={p:.3f}  {verdict}")


def score(conn, args):
    stations, sources = split(args.station, str.upper), split(args.sources)
    cases = load_cases(conn, stations, sources, args.issue)
    if not cases:
        print("Nothing to score yet: no saved forecast has been observed. See: forecast_verify.py status")
        return 0
    if args.csv:
        zones = {r["station"]: ZoneInfo(r["tz"]) for r in conn.execute("SELECT * FROM forecast_station")}
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["station", "run_time", "valid_date", "period", "days_ahead", "observed",
                        *sources, "persistence", "climatology"])
            for (e, lead), group in sorted(cases.items()):
                for (s, run, day, period), c in sorted(group.items()):
                    ahead = (date.fromisoformat(day) - parse_time(run).astimezone(zones[s]).date()).days
                    w.writerow([s, run, day, period, ahead, c["obs"], *(c.get(x) for x in sources),
                                c["persist"], c["climo"]])
        print(f"Forecast/observation pairs: {args.csv}")
    found = sorted({k[0] for g in cases.values() for k in g})
    if args.png:
        from forecast_plot import score_png
        score_png(cases, sources, f"Forecast scores: {', '.join(found)}", args.png)
        print(f"Plot: {args.png}")
    report(cases, sources, f"{', '.join(found)}   runs: {args.issue}")
    if args.by_station and len(found) > 1:
        for s in found:
            one = {k: {c: v for c, v in g.items() if c[0] == s} for k, g in cases.items()}
            report({k: g for k, g in one.items() if g}, sources, f"{s}   runs: {args.issue}")
    return 0


def load_histories(conn, stations, sources, issue):
    """{(station, period, valid date): {run time: {source: value}}}, runs made before
    the period began; temperatures in F, precipitation chances in %."""
    zones = {r["station"]: r["tz"] for r in conn.execute("SELECT * FROM forecast_station")}
    out = defaultdict(lambda: defaultdict(dict))
    for r in conn.execute("SELECT * FROM forecast_issued"):
        s = r["station"]
        if r["source"] not in sources or (stations and s not in stations):
            continue
        run, day = parse_time(r["run_time"]), date.fromisoformat(r["valid_date"])
        half = "am" if run.astimezone(ZoneInfo(zones[s])).hour < 12 else "pm"
        if issue not in ("all", half):
            continue
        for period, value in ((r["element"], r["temp_f"]), (WET[r["element"]], r["pop"])):
            if value is not None and run < window(zones[s], period, day)[0]:
                out[s, period, r["valid_date"]][run][r["source"]] = value
    return out


def flip_flop(x):
    changes = sum(abs(b - a) for a, b in zip(x, x[1:]))
    return (changes - (max(x) - min(x))) / (len(x) - 2)


def stability_rows(histories, sources, periods, truth):
    """[(valid date, runs, {source: (mean change, flip-flop, biggest, movement, movement that helped)})]"""
    out = []
    for (station, period, day), runs in histories.items():
        if period not in periods:
            continue
        common = [runs[t] for t in sorted(runs) if all(s in runs[t] for s in sources)]
        if len(common) < MIN_RUNS:
            continue
        obs, stats = truth.get((station, period, day)), {}
        if obs is not None and period in WET.values():
            obs *= 100
        for s in sources:
            x = [c[s] for c in common]
            steps = [abs(b - a) for a, b in zip(x, x[1:])]
            net = None if obs is None else abs(x[0] - obs) - abs(x[-1] - obs)
            stats[s] = (sum(steps) / len(steps), flip_flop(x), max(steps), sum(steps), net)
        out.append((day, len(common), stats))
    return out


def stability(conn, args):
    import numpy as np
    stations, sources = split(args.station, str.upper), split(args.sources)
    histories = load_histories(conn, stations, sources, args.issue)
    present = [s for s in sources if any(s in v for h in histories.values() for v in h.values())]
    truth = {(r["station"], r["element"], r["valid_date"]): r["value"]
             for r in conn.execute("SELECT * FROM forecast_truth")}
    # Wunderground stops at day 5, and OpenWeather's lows and rain at 48 hours: the
    # others get a table of their full reach too
    core = [s for s in present if s != "ow"]
    groups = []
    for g in (core, [s for s in core if s != "wu"], present):
        if g and g not in groups:
            groups.append(g)
    rng, printed = np.random.default_rng(0), False
    for group in groups:
        for name, periods, unit in (("HIGHS", ("max",), "F"), ("OVERNIGHT LOWS", ("min",), "F"),
                                    ("CHANCE OF PRECIPITATION", tuple(WET.values()), "percentage points")):
            rows = stability_rows(histories, group, periods, truth) if group else []
            if not rows:
                continue
            printed = True
            print(f"\n{name} ({unit})   {len(rows)} forecast periods on {len({r[0] for r in rows})} dates, "
                  f"{sum(r[1] for r in rows) / len(rows):.0f} runs each")
            print(f"  {'':<8}{'change':>8}{'flip-flop':>11}{'biggest':>9}{'helped':>8}")
            for s in group:
                v = [r[2][s] for r in rows]
                known = [x for x in v if x[4] is not None]
                moved = sum(x[3] for x in known)
                # net gain = helped - hurt, movement = helped + hurt
                helped = f"{(1 + sum(x[4] for x in known) / moved) / 2:8.0%}" if moved else f"{'--':>8}"
                print(f"  {s:<8}{np.mean([x[0] for x in v]):8.2f}{np.mean([x[1] for x in v]):11.2f}"
                      f"{np.mean([x[2] for x in v]):9.2f}{helped}")
            for i, a in enumerate(group):
                for b in group[i + 1:]:
                    diffs = defaultdict(list)
                    for day, _, st in rows:
                        diffs[day].append(st[a][1] - st[b][1])
                    if len(diffs) < 5:
                        continue
                    mean, lo, hi, p = block_bootstrap(diffs, 5, rng)
                    verdict = (f"too early to say ({len(diffs)} of {MIN_DATES} dates)" if len(diffs) < MIN_DATES
                               else "no clear difference" if p > 0.05 else f"{a if mean < 0 else b} steadier")
                    print(f"  flip-flop, {a} minus {b}: {mean:+.2f} [{lo:+.2f}, {hi:+.2f}]  p={p:.3f}  {verdict}")
    if not printed:
        print(f"Nothing to judge yet: it takes {MIN_RUNS} runs before a date arrives (two days of collecting).")
        return 0
    if args.png:
        from forecast_plot import stability_png
        station = stations[0] if stations else sorted(k[0] for k in histories)[0]
        if stability_png(histories, truth, station, args.png):
            print(f"\nPlot ({station}): {args.png}")
    return 0


def plot(conn, args):
    from forecast_plot import forecast_png
    stations, failed = split(args.station, str.upper), 0
    if args.out and len(stations) > 1:
        sys.exit("--out takes one station; without it each gets DATE_TIME_forecast_STATION.png")
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")       # this computer's clock
    key = os.environ.get("GOOGLE_WEATHER_API_KEY")
    if args.google and not key:
        sys.exit("--google needs GOOGLE_WEATHER_API_KEY in the environment or .env")
    for station in stations:
        info = conn.execute("SELECT * FROM forecast_station WHERE station=?", (station,)).fetchone()
        out, extra = args.out or f"{stamp}_forecast_{station}.png", {}
        if args.google and info:
            try:
                extra["google"] = fetch_google(info, key)
            except FetchError as e:
                print(f"FAILED  {station} google: {e}", file=sys.stderr)
                failed = 1
        if info and forecast_png(conn, info, out, extra):
            print(f"Plot: {out}")
        else:
            print(f"{station}: no saved forecasts; run collect first", file=sys.stderr)
            failed = 1
    return failed


def final_forecasts(had, start):
    """{source: its last value from before a period began} of {source: {run time: value}}.
    A source whose last run is much older than the others' is left out."""
    last = {s: max(t for t in runs if t < start) for s, runs in had.items() if any(t < start for t in runs)}
    return {s: had[s][t] for s, t in last.items() if max(last.values()) - t < timedelta(hours=CHANGE_HOURS)}


def board_cells(conn, info, now, ahead, past_days, next_days):
    """{(source, period, date): cell} for the board. A cell is ("miss", forecast,
    forecast - observed), ("running", forecast, None), ("waiting", forecast, None)
    when it is over but not settled, or ("next", forecast, change or None); rain in %. Also {(period, date): observed}, and the run compared with."""
    station, tz = info["station"], ZoneInfo(info["tz"])
    today = now.astimezone(tz).date()
    truth = {(r["element"], r["valid_date"]): r["value"] for r in conn.execute(
        "SELECT * FROM forecast_truth WHERE station=?", (station,))}
    runs = defaultdict(dict)                    # (source, period, date): {run: value}
    for r in conn.execute("SELECT * FROM forecast_issued WHERE station=? AND valid_date>=?",
                          (station, (today - timedelta(days=past_days)).isoformat())):
        t = parse_time(r["run_time"])
        runs[r["source"], r["element"], r["valid_date"]][t] = r["temp_f"]
        if r["pop"] is not None:
            runs[r["source"], WET[r["element"]], r["valid_date"]][t] = r["pop"]
    newest = {s: max(t for k, v in runs.items() if k[0] == s for t in v) for s in {k[0] for k in runs}}
    before = {}
    for s, t in newest.items():
        older = [x for k, v in runs.items() if k[0] == s for x in v if t - x >= timedelta(hours=CHANGE_HOURS)]
        before[s] = max(older) if older else None
    cells, observed = {}, {}
    for back in range(-past_days, next_days + 1):
        day = today + timedelta(days=back)
        for period in ("max", "min", *WET.values()):
            start, end = window(info["tz"], period, day)
            obs = truth.get((period, day.isoformat()))
            if obs is not None:
                observed[period, day] = obs = obs * 100 if period in WET.values() else obs
            final = final_forecasts({s: runs[s, period, day.isoformat()] for s in newest
                                     if (s, period, day.isoformat()) in runs}, start)
            for s in newest:
                had = runs.get((s, period, day.isoformat()), {})
                if start > now:
                    if newest[s] in had:
                        old = had.get(before[s])
                        cells[s, period, day] = ("next", had[newest[s]], None if old is None else had[newest[s]] - old)
                    continue
                made = [t for t in had if t < start]
                if obs is None:
                    if made:
                        cells[s, period, day] = ("running" if end > now else "waiting", had[max(made)], None)
                    continue
                if ahead is None:
                    if s in final:
                        cells[s, period, day] = ("miss", final[s], final[s] - obs)
                    continue
                made = [t for t in made if (day - t.astimezone(tz).date()).days >= ahead]
                # the last forecast made that many days ahead, not an older one
                if made and (day - max(made).astimezone(tz).date()).days == ahead:
                    cells[s, period, day] = ("miss", had[max(made)], had[max(made)] - obs)
    return cells, observed, newest, before


def board(conn, args):
    from forecast_plot import board_png
    stations, failed = split(args.station, str.upper), 0
    if args.out and len(stations) > 1:
        sys.exit("--out takes one station; without it each gets DATE_TIME_board_STATION.png")
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    now = datetime.now(UTC).replace(microsecond=0)
    for station in stations:
        info = conn.execute("SELECT * FROM forecast_station WHERE station=?", (station,)).fetchone()
        if not info:
            print(f"{station}: no saved forecasts; run collect first", file=sys.stderr)
            failed = 1
            continue
        if not args.offline:
            try:
                update_truth(conn, info, now)
                fetch_obs(conn, info, now - timedelta(hours=14), now)
            except FetchError as e:
                print(f"{station}: drawn without the newest observations ({e})", file=sys.stderr)
        out = args.out or f"{stamp}_board_{station}.png"
        board_png(conn, info, now, args.ahead, out)
        print(f"Board: {out}")
    return failed


def status(conn, args):
    for r in conn.execute("""SELECT station, source, COUNT(DISTINCT run_time) runs, MIN(run_time) a, MAX(run_time) b
                             FROM forecast_issued GROUP BY 1, 2 ORDER BY 1, 2"""):
        print(f"{r['station']}  {r['source']:<4} {r['runs']:5d} runs   {r['a'][:16]} to {r['b'][:16]} UTC")
    for r in conn.execute("""SELECT station, COUNT(*) n, MIN(valid_date) a, MAX(valid_date) b
                             FROM forecast_truth GROUP BY 1 ORDER BY 1"""):
        print(f"{r['station']}  obs  {r['n']:5d} values, {r['a']} to {r['b']}")
    n, size = conn.execute("SELECT COUNT(*), TOTAL(LENGTH(body)) FROM forecast_raw").fetchone()
    reports = conn.execute("SELECT COUNT(*) FROM forecast_obs").fetchone()[0]
    print(f"Originals: {n} answers, {size / 1e6:.1f} MB; {reports} station reports")
    return 0


def split(text, fix=str.lower):
    return list(dict.fromkeys(fix(x.strip()) for x in (text or "").split(",") if x.strip()))


def main():
    ap = argparse.ArgumentParser(description="Save and score Wunderground, NWS and NBM forecasts.",
                                 epilog="See the top of this file for the method.")
    sub = ap.add_subparsers(dest="command", required=True)
    c = sub.add_parser("collect", help="save the current forecasts and the latest observed highs/lows")
    c.add_argument("--station", required=True, help="ASOS station(s), comma-separated, e.g. KJLN,KSGF")
    c.add_argument("--wu-days", type=int, choices=(5, 7, 10), default=5,
                   help="length of the Wunderground forecast; more than 5 may need a paid key (default 5)")
    c.add_argument("--redo-obs", action="store_true",
                   help="work out the last 6 days' observed values again, replacing the saved ones")
    c.add_argument("--pause", type=float, default=0.5, help="seconds between stations (default 0.5)")
    s = sub.add_parser("score", help="score the saved forecasts")
    s.add_argument("--station", help="only these stations (default: all, pooled)")
    s.add_argument("--by-station", action="store_true", help="also a report for each station")
    s.add_argument("--issue", choices=("all", "am", "pm"), default="all",
                   help="only forecasts fetched before or after local noon")
    s.add_argument("--csv", help="also write the forecast/observation pairs to this file")
    s.add_argument("--png", help="also draw the scores to this file")
    sb = sub.add_parser("stability", help="how much each forecast jumps around from run to run")
    sb.add_argument("--station", help="only these stations (default: all, pooled)")
    sb.add_argument("--issue", choices=("all", "am", "pm"), default="all",
                    help="only forecasts fetched before or after local noon")
    sb.add_argument("--png", help="also draw how the latest dates' forecasts moved (the first station)")
    pl = sub.add_parser("plot", help="draw the latest saved forecasts to a PNG")
    pl.add_argument("--station", required=True, help="station(s), comma-separated")
    pl.add_argument("--out", help="output file (default: DATE_TIME_forecast_STATION.png)")
    pl.add_argument("--google", action="store_true", help="add Google's forecast, fetched now and not saved")
    bd = sub.add_parser("board", help="draw the latest misses and the latest forecast changes to a PNG")
    bd.add_argument("--station", required=True, help="station(s), comma-separated")
    bd.add_argument("--ahead", type=int, help="judge the forecasts made this many days ahead (default: the "
                    "final ones, the last before the day or night began)")
    bd.add_argument("--offline", action="store_true", help="do not fetch the newest observations")
    bd.add_argument("--out", help="output file (default: DATE_TIME_board_STATION.png)")
    st = sub.add_parser("status", help="what has been saved")
    rb = sub.add_parser("rebuild", help="work out forecasts and observed values again from the saved originals")
    for p in (c, s, sb):
        p.add_argument("--sources", default=",".join(SOURCES), help="default: wu,nws,ow,nbm (ow only if it has a key)")
    for p in (c, s, sb, pl, bd, st, rb):
        p.add_argument("--db", default=DB_PATH, help="SQLite database (default: WEATHER_DB_PATH)")
    args = ap.parse_args()
    unknown = set(split(getattr(args, "sources", ""))) - set(SOURCES)
    if unknown:
        ap.error(f"unknown source: {', '.join(sorted(unknown))}")
    try:
        ZoneInfo("America/Chicago")
    except ZoneInfoNotFoundError:           # Termux and Windows come without the time zone data
        sys.exit("Python has no time zone data here. Run: pip install tzdata")
    conn = connect(args.db)
    try:
        return {"collect": collect, "score": score, "stability": stability, "plot": plot, "board": board,
                "status": status, "rebuild": rebuild}[args.command](conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
