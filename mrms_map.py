#!/usr/bin/env python3
"""
mrms_map.py -- radar-estimated rainfall (NOAA MRMS) between any two dates: a map,
and the totals at airports.

  python mrms_map.py --from 2026-07-01 --to 2026-08-31                  # both days included
  python mrms_map.py --from 2026-07-01 --to 2026-08-31 --range 0 5      # colour scale, inches
  python mrms_map.py --from 2026-07-01 --to 2026-08-31 --show departure # or percent (of average)
  python mrms_map.py --from 2026-07-01 --to 2026-08-31 --station KJLN,KSGF
  python mrms_map.py --from 2026-07-01 --state MO

Iowa State's IEM adds up and draws the maps: this asks its Autoplot 84
(https://mesonet.agron.iastate.edu/plotting/auto/?q=84) for the dates given, so
nothing large is downloaded. MRMS goes back to 2001; a day is a US Central one.

--station prints totals from the IEM Reanalysis service: MRMS, PRISM (gauges and
terrain; a day or two behind, and its days end at 12Z) and the average for the
same dates. They are for a grid cell of about 8 miles around the airport, so a
narrow downpour is smoothed: the map is finer. It takes station ids only, so that
no home coordinates are sent.
"""
import argparse
import sys
from datetime import date, datetime, timedelta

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


def totals(stations, first, last):
    print(f"\nInches, {first} to {last}\n{'':<6}{'MRMS':>7}{'PRISM':>8}{'average':>9}{'MRMS/avg':>10}")
    failed = 0
    for station in stations:
        r = get(f"https://api.weather.gov/stations/{station}", 60)
        if r.status_code != 200:
            print(f"{station:<6} not found", file=sys.stderr)
            failed = 1
            continue
        lon, lat = r.json()["geometry"]["coordinates"][:2]
        r = get(f"{IEM}/iemre/multiday/{first}/{last}/{lat:.2f}/{lon:.2f}/json")
        days = r.json().get("data", []) if r.status_code == 200 else []
        if not days:
            print(f"{station:<6} no data (HTTP {r.status_code})", file=sys.stderr)
            failed = 1
            continue
        sums, notes = [], []
        for name, key in (("MRMS", "mrms_precip_in"), ("PRISM", "prism_precip_in"), ("average", "climate_daily_precip_in")):
            seen = [d[key] for d in days if d.get(key) is not None]
            sums.append(sum(seen) if seen else None)
            if len(seen) < (last - first).days + 1:
                notes.append(f"{name} has {len(seen)} of {(last - first).days + 1} days")
        cells = [f"{v:.2f}" if v is not None else "--" for v in sums]
        share = f"{sums[0] / sums[2]:.0%}" if sums[0] is not None and sums[2] and not any(n.startswith(("MRMS", "average")) for n in notes) else "--"
        print(f"{station:<6}{cells[0]:>7}{cells[1]:>8}{cells[2]:>9}{share:>10}"
              + (f"   ({'; '.join(notes)})" if notes else ""))
    return failed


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
    if args.no_map and not args.station:
        ap.error("--no-map needs --station")
    if not args.no_map:
        draw(args, first, last)
    if args.station:
        return totals([s.strip().upper() for s in args.station.split(",") if s.strip()], first, last)
    return 0


if __name__ == "__main__":
    sys.exit(main())
