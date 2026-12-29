#!/usr/bin/env python3
"""When does the station start to run colder than the grid, counted from sunset?  A test of the equation's N(t), which ramps from 0 to 1 over the 2 h after sunset.
That shape was assumed: the fit uses only hours 2 h past sunset and later, so it never saw the ramp.
  python analysis/evening_ramp.py [--db weather_archive.db] [--cloud 30] [--wind 8]

From the database: the station's readings within 15 minutes of each hour (not the hour's mean, which would sit half an hour late while the air cools fast) and URMA (RTMA where there is no URMA) at home.
Evenings used: mostly clear and light wind from 2 h before sunset to 8 h after, and at least 3 F colder than the grid once settled (the mean of hours 3 to 8, the plateau).
Each hour's deficit (grid minus station) is divided by its evening's plateau: 0 = no colder yet, 1 = all of it. Then the ramp (start, length) with the smallest error is compared with the
2 h one, each evening predicted from the others. Reads the database only; needs WEATHER_LAT and WEATHER_LON (.env), which stay here."""
import argparse, math, os, random, sqlite3, statistics as st, sys
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [HERE, os.path.dirname(HERE)]
import coldpool as c
c.load_env()
from station_ids import AMBIENT_ID

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--db", default=None, help="default: WEATHER_DB_PATH, relative to the StationComparisonScripts folder")
ap.add_argument("--cloud", type=float, default=30, help="most mean cloud, %% (default 30)")
ap.add_argument("--wind", type=float, default=8, help="most mean 10 m wind, mph (default 8)")
a = ap.parse_args()
db = a.db or os.path.join(os.path.dirname(HERE), os.environ.get("WEATHER_DB_PATH", "weather_archive.db"))
if not os.path.exists(db):
    sys.exit(f"no database at {db}")
try:
    lat, lon = float(os.environ["WEATHER_LAT"]), float(os.environ["WEATHER_LON"])
except KeyError as e:
    sys.exit(f"set {e.args[0]} in .env")
con = sqlite3.connect(f"file:{os.path.abspath(db)}?mode=ro", uri=True)


def utc(s):
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


near = {}
for s, v in con.execute("SELECT timestamp, temperature FROM station_obs WHERE station=? AND temperature IS NOT NULL", (AMBIENT_ID,)):
    t = utc(s); k = (t + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    if abs((t - k).total_seconds()) <= 900:
        near.setdefault(k, []).append(v)
obs = {k: st.mean(v) for k, v in near.items()}
grid = {}
for m in ("rtma", "urma"):                                                  # URMA last: it replaces RTMA
    for s, t_, cl, w in con.execute("SELECT valid_time, temp_f, cloud_cover, wind_speed FROM model_analysis WHERE lower(model)=? AND temp_f IS NOT NULL AND abs(latitude-?)<0.03 AND abs(longitude-?)<0.03", (m, lat, lon)):
        grid[utc(s)] = (t_, cl, w)
if not obs or not grid:
    sys.exit(f"nothing to compare: {len(obs)} station hours ({AMBIENT_ID}), {len(grid)} URMA/RTMA hours at home")

evenings = {}                                                                # date: [(hours after sunset, share of the plateau, plateau F)]
seen = 0
day = min(obs).date() - timedelta(days=1)
while day <= max(obs).date():
    sett = c.sun_times(lat, lon, day)[1]
    first = (sett - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    hrs = [first + timedelta(hours=i) for i in range(10)]
    day += timedelta(days=1)
    got = [(h, (h - sett).total_seconds() / 3600, grid[h][0] - obs[h], grid[h][1], grid[h][2]) for h in hrs if h in obs and h in grid]
    if len(got) < 9:
        continue
    seen += 1
    cl = [g[3] for g in got if g[3] is not None]; w = [g[4] for g in got if g[4] is not None]
    settled = [g[2] for g in got if g[1] >= 3]
    if not cl or not w or st.mean(cl) > a.cloud or st.mean(w) > a.wind or len(settled) < 3 or st.mean(settled) < 3:
        continue
    p = st.mean(settled)
    evenings[(day - timedelta(days=1))] = [(g[1], g[2] / p, p) for g in got]


def ramp(h, start, length):
    return min(1.0, max(0.0, (h - start) / length))


GRID = [(s / 4, l / 4) for s in range(-8, 5) for l in range(2, 17)]
USE = lambda h: -2 <= h < 3                                                 # the hours the ramp is about


def errors(E):
    """{evening: {ramp: sum of squared errors, F}}, and the hours of each"""
    return ({d: {g: sum(((r - ramp(h, *g)) * p) ** 2 for h, r, p in x if USE(h)) for g in GRID} for d, x in E.items()},
            {d: sum(USE(h) for h, _, _ in x) for d, x in E.items()})


def clock(h):
    return "at sunset" if abs(h) < 0.05 else f"{abs(h):g} h {'before' if h < 0 else 'after'} sunset"


def report(name, E):
    print(f"\n{name}: {len(E)} evenings")
    if len(E) < 5:
        print("  too few to say anything"); return
    print(f"  {'hours from sunset':<20}{'measured':>9}{'spread':>14}{'equation':>10}")
    for lo in range(-2, 7):
        v = sorted(r for x in E.values() for h, r, _ in x if lo <= h < lo + 1)
        if len(v) >= 5:
            q = lambda f: v[int(f * (len(v) - 1))]
            print(f"  {lo:+d} to {lo + 1:+d}{'':<11}{st.median(v):9.0%}{f'{q(.25):.0%} to {q(.75):.0%}':>14}{st.mean(ramp(h, 0, 2) for x in E.values() for h, _, _ in x if lo <= h < lo + 1):10.0%}")
    sse, n = errors(E)
    best = lambda days: min(GRID, key=lambda g: sum(sse[d][g] for d in days))
    ds = list(E); b = best(ds); N = sum(n.values())
    tot = {g: sum(sse[d][g] for d in ds) for g in GRID}
    held, now = {}, {}
    for d in ds:                                                             # each evening from the ramp the others choose
        g = min(GRID, key=lambda g: tot[g] - sse[d][g])
        held[d], now[d] = sse[d][g], sse[d][0.0, 2.0]
    rng = random.Random(0); boot = []
    for _ in range(400):
        s = [rng.choice(ds) for _ in ds]; g = best(s)
        boot.append((g[0], g[0] + g[1], sum(now[d] - held[d] for d in s)))
    lohi = lambda i: (sorted(x[i] for x in boot)[10], sorted(x[i] for x in boot)[389])
    print(f"  best ramp: starts {clock(b[0])} (95% {lohi(0)[0]:+g} to {lohi(0)[1]:+g}), full {clock(b[0] + b[1])} (95% {lohi(1)[0]:+g} to {lohi(1)[1]:+g})")
    print(f"  error in those hours: {math.sqrt(sum(now.values()) / N):.2f} F with the 2 h ramp, {math.sqrt(sum(held.values()) / N):.2f} F with the measured one (each evening left out)")
    print("  " + ("too few evenings for a verdict (15 wanted)" if len(ds) < 15 else
                  f"the measured ramp is better: HYPERLOCAL_RAMP={b[0]:g} {b[1]:g} in .env" if lohi(2)[0] > 0 else "no clear gain over the 2 h ramp"))


print(f"{seen} evenings with nearly all their hours, {len(evenings)} of them clear, light-wind and at least 3 F colder than the grid")
report("All", evenings)
report("November to February", {d: x for d, x in evenings.items() if d.month in (11, 12, 1, 2)})
report("March to October", {d: x for d, x in evenings.items() if 3 <= d.month <= 10})
