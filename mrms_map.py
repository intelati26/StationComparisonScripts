#!/usr/bin/env python3
"""
mrms_map.py -- radar-estimated rainfall (NOAA MRMS) between any two dates: a map,
and the totals at airports.

  python mrms_map.py --from 2026-07-01 --to 2026-08-31                  # both days included
  python mrms_map.py --from 2026-07-01 --to 2026-08-31 --range 0 5      # colour scale, inches
  python mrms_map.py --from 2026-07-01 --to 2026-08-31 --show departure # or percent (of average)
  python mrms_map.py --from 2026-07-01 --to 2026-08-31 --station KJLN,KSGF
  python mrms_map.py --from 2026-07-01 --station KJLN --gauge --daily --no-map
  python mrms_map.py --from 2026-07-01 --state MO

Iowa State's IEM adds up and draws the maps: this asks its Autoplot 84
(https://mesonet.agron.iastate.edu/plotting/auto/?q=84) for the dates given, so
nothing large is downloaded. MRMS goes back to 2001; a day is a US Central one.

--station prints totals from the IEM Reanalysis service: MRMS, PRISM (gauges and
terrain; a day or two behind, and its days end at 12Z) and the average for the
same dates. They are for a grid cell of about 8 miles around the airport, so a
narrow downpour is smoothed: the map is finer. It takes station ids only, so that
no home coordinates are sent.

--gauge adds the rain of your own Ambient station (AMBIENT_STATION_ID) from the
database, on the days it covers, beside the same days' MRMS and PRISM. A day counts
if there is a reading in its last hour. The gauge is at home and the others are at
the airport: one storm can differ a lot, a season much less.
"""
import argparse
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

IEM = "https://mesonet.agron.iastate.edu"
SHOW = {"total": ("acc", "plasma"), "departure": ("dep", "RdBu"), "percent": ("per", "RdBu")}
SINCE = {"mrms": date(2001, 1, 1), "prism": date(1981, 1, 1), "stage4": date(1998, 4, 1)}


def get(url, timeout=180):
    import requests
    try:
        r = requests.get(url, timeout=timeout, headers={"User-Agent": "mrms-map/1.0"})
    except requests.RequestException as e:
        sys.exit(f"{url.split('/')[2]}: {type(e).__name__}")
    return r


def draw(args, first, last):
    opt, cmap = SHOW[args.show]
    area = (f"sector:{args.state.upper()}" if args.state else f"ugc:{args.county.upper()}" if args.county
            else f"cwa:{args.wfo.upper()}")
    options = [area, f"src:{args.source}", f"opt:{opt}", "ptype:g", f"sdate:{first}", f"edate:{last}",
               f"cmap:{args.cmap or cmap}", "_r:169", f"dpi:{args.dpi}"]
    if args.range:
        options.append("rng:{:g}%20{:g}".format(*args.range))
    r = get(f"{IEM}/plotting/auto/plot/84/{'::'.join(options)}.png")
    if r.status_code != 200 or not r.content.startswith(b"\x89PNG"):
        sys.exit(f"IEM could not draw it (HTTP {r.status_code}). Check the area ({area.split(':')[1]}) and the colours.")
    out = args.out or (f"{datetime.now():%Y-%m-%d_%H%M}_{args.source}_{args.show}_{area.split(':')[1]}"
                       f"_{first}_to_{last}.png")
    with open(out, "wb") as f:
        f.write(r.content)
    print(f"Map: {out}")


def gauge_days(readings, first, last):
    """{date: inches} from [(local time, daily running total)]: the station's own total
    resets at midnight, or up to an hour or so later, and until then a new day's
    readings still carry the day before. A day needs a reading in its last hour."""
    by_day = defaultdict(list)
    for t, v in readings:
        by_day[t.date()].append((t, v))
    out, before = {}, None                              # before: the last total of the day before
    for day in sorted(by_day):
        rows, extra = by_day[day], 0.0
        start = 0
        known = before is not None and before[0] == day - timedelta(days=1)
        if known and rows[0][1] >= before[1] > 0:
            for k in range(1, len(rows)):
                if rows[k][0].hour >= 2:
                    break
                if rows[k][1] < rows[k - 1][1]:         # the reset
                    start, extra = k, rows[k - 1][1] - before[1]
                    break
        if first <= day <= last and rows[-1][0].hour == 23:
            out[day] = max(v for _, v in rows[start:]) + extra
        before = (day, rows[-1][1])
    return out


def read_gauge(first, last):
    from station_ids import AMBIENT_ID
    path = os.environ.get("WEATHER_DB_PATH", "weather_archive.db")
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    try:
        central = ZoneInfo("America/Chicago")           # the days of IEM's MRMS totals
    except ZoneInfoNotFoundError:
        sys.exit("Python has no time zone data here. Run: pip install tzdata")
    if not os.path.exists(path):
        sys.exit(f"--gauge: no database at {path} (WEATHER_DB_PATH)")
    conn = sqlite3.connect(path, timeout=30)
    try:
        rows = conn.execute("SELECT timestamp, rain_daily FROM station_obs WHERE station=? AND rain_daily IS NOT NULL "
                            "AND timestamp>=? AND timestamp<? ORDER BY timestamp",
                            (AMBIENT_ID, (first - timedelta(days=1)).isoformat(), (last + timedelta(days=2)).isoformat()))
        readings = []
        for stamp, rain in rows:
            t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            readings.append(((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(central), rain))
    except sqlite3.OperationalError as e:
        sys.exit(f"--gauge: {path}: {e}")
    finally:
        conn.close()
    if not readings:
        sys.exit(f"--gauge: no rain from {AMBIENT_ID} in those dates (AMBIENT_STATION_ID, {path})")
    return gauge_days(readings, first, last)


COLUMNS = (("MRMS", "mrms_precip_in"), ("PRISM", "prism_precip_in"), ("average", "climate_daily_precip_in"))


def airport_days(station, first, last):
    """{date: IEM's row} for an airport, or None."""
    r = get(f"https://api.weather.gov/stations/{station}", 60)
    if r.status_code != 200:
        print(f"{station:<6} not found", file=sys.stderr)
        return None
    lon, lat = r.json()["geometry"]["coordinates"][:2]
    r = get(f"{IEM}/iemre/multiday/{first}/{last}/{lat:.2f}/{lon:.2f}/json")
    days = r.json().get("data", []) if r.status_code == 200 else []
    if not days:
        print(f"{station:<6} no data (HTTP {r.status_code})", file=sys.stderr)
        return None
    return {date.fromisoformat(d["date"]): d for d in days}


def table(airports, days, gauge=None):
    """One line an airport: the sums over the given days."""
    print(f"{'':<6}" + (f"{'gauge':>7}" if gauge else "") + f"{'MRMS':>7}{'PRISM':>8}{'average':>9}{'MRMS/avg':>10}")
    for station, data in airports.items():
        sums, notes, short = [], [], set()
        for name, key in COLUMNS:
            seen = [data[d][key] for d in days if d in data and data[d].get(key) is not None]
            sums.append(sum(seen) if seen else None)
            if len(seen) < len(days):
                notes.append(f"{name} has {len(seen)} of {len(days)} days")
                short.add(name)
        cells = [f"{v:.2f}" if v is not None else "--" for v in sums]
        share = f"{sums[0] / sums[2]:.0%}" if sums[0] is not None and sums[2] and not short & {"MRMS", "average"} else "--"
        print(f"{station:<6}" + (f"{sum(gauge[d] for d in days):7.2f}" if gauge else "")
              + f"{cells[0]:>7}{cells[1]:>8}{cells[2]:>9}{share:>10}" + (f"   ({'; '.join(notes)})" if notes else ""))


def totals(args, first, last):
    stations = [s.strip().upper() for s in (args.station or "").split(",") if s.strip()]
    span = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    gauge = read_gauge(first, last) if args.gauge else {}
    airports = {s: d for s in stations if (d := airport_days(s, first, last))}
    if airports:
        print(f"\nInches, {first} to {last}")
        table(airports, span)
    if args.gauge:
        covered = sorted(gauge)
        print(f"\nYour gauge: {sum(gauge.values()):.2f} in on the {len(covered)} of {len(span)} days it covers")
        if covered and airports:
            print("The same days only:" if len(covered) < len(span) else "Side by side:")
            table(airports, covered, gauge)
    if args.daily and (airports or gauge):
        some = [d for d in span if gauge.get(d) or any((a.get(d) or {}).get("mrms_precip_in") for a in airports.values())]
        print(f"\nDays with rain{'':<4}" + ("   gauge" if args.gauge else "") + "".join(f"{s + ' MRMS':>12}" for s in airports))
        for d in some:
            show = lambda v: "--" if v is None else f"{v:.2f}"
            print(f"{d:%a} {d}{'':<4}" + (f"{show(gauge.get(d)):>8}" if args.gauge else "")
                  + "".join(f"{show((a.get(d) or {}).get('mrms_precip_in')):>12}" for a in airports.values()))
    return 1 if len(airports) < len(stations) else 0


def main():
    ap = argparse.ArgumentParser(description="Map of radar-estimated rainfall (MRMS) between two dates, drawn by IEM")
    ap.add_argument("--from", dest="first", required=True, type=date.fromisoformat, metavar="YYYY-MM-DD")
    ap.add_argument("--to", dest="last", type=date.fromisoformat, metavar="YYYY-MM-DD",
                    help="last day, included (default: yesterday)")
    area = ap.add_mutually_exclusive_group()
    area.add_argument("--wfo", default="SGF", help="area of an NWS office (default: SGF, Springfield MO)")
    area.add_argument("--state", help="a state instead, such as MO")
    area.add_argument("--county", help="around a county instead, by its NWS code, such as MOC097 (Jasper)")
    ap.add_argument("--show", choices=SHOW, default="total", help="total, or departure from or percent of average")
    ap.add_argument("--source", choices=SINCE, default="mrms", help="default: mrms")
    ap.add_argument("--range", nargs=2, type=float, metavar=("LOW", "HIGH"), help="ends of the colour scale")
    ap.add_argument("--cmap", help="matplotlib colour map (default: plasma, or RdBu for departure and percent)")
    ap.add_argument("--dpi", type=int, default=100, help="50 to 500; 100 gives 1280x720")
    ap.add_argument("--station", help="also print the totals at these airports, comma-separated")
    ap.add_argument("--gauge", action="store_true", help="compare with your own Ambient station's gauge, from the database")
    ap.add_argument("--daily", action="store_true", help="also list the days with rain")
    ap.add_argument("--no-map", action="store_true", help="only the totals")
    ap.add_argument("--out", help="output file (default: DATE_TIME_mrms_total_AREA_FROM_to_TO.png)")
    args = ap.parse_args()
    first, last = args.first, args.last or date.today() - timedelta(days=1)
    if first > last:
        ap.error(f"--from {first} is after --to {last}")
    if last > date.today():
        ap.error(f"--to {last} is in the future")
    if first < SINCE[args.source]:
        ap.error(f"{args.source} starts on {SINCE[args.source]}")
    if (args.no_map or args.daily) and not (args.station or args.gauge):
        ap.error("--no-map and --daily need --station or --gauge")
    if not args.no_map:
        draw(args, first, last)
    if args.station or args.gauge:
        return totals(args, first, last)
    return 0


if __name__ == "__main__":
    sys.exit(main())
