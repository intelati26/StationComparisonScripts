#!/usr/bin/env python3
"""A plotter-style picture of tonight's low: the station's recent readings, the HRRR forecast, the equation's temperature with the bias and SD band, the predicted low, and underneath the wind at 450 m and the equation's drop.
It runs termux/low.py --json (so it uses the same place, amplitude and options from .env) and reads the station's last hours from the Ambient API through coldpool.py.
   python plot_low.py [--back 18] [--png] [any low.py option, e.g. --amp 10 --nws]       -> log/low_plot_<time>.svg (and .png)"""
import argparse, json, math, os, subprocess, sys
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import matplotlib; matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import coldpool as c

ap = argparse.ArgumentParser(add_help=True)
ap.add_argument("--back", type=float, default=18.0, help="hours of the station's readings before now (default 18)")
ap.add_argument("--png", action="store_true", help="also write a PNG")
ap.add_argument("--out", default=None, help="the SVG path (default log/low_plot_<time>.svg)")
a, rest = ap.parse_known_args()
j = json.loads(subprocess.run([sys.executable, os.path.join(HERE, "termux", "low.py"), "--json"] + rest, capture_output=True, text=True, check=True).stdout)
off = timedelta(seconds=j["utc_offset_seconds"])
loc = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ") + off                 # local, naive
H = j["hours"]
T = [loc(h["utc"]) for h in H]
now = datetime.now(timezone.utc)
c.load_env()
def local_hours(start, end):
    """Hourly station means {hour(UTC): (temp F, wind mph, dewpoint F or None)} from the cron-kept SPCToLocal/data/station.db (no Ambient request); None if it does not cover the range."""
    import sqlite3
    db = os.environ.get("STATION_DB") or os.path.join(HERE, "..", "SPCToLocal", "data", "station.db")
    if not os.path.exists(db): return None
    try:
        rows = sqlite3.connect(f"file:{db}?mode=ro", uri=True).execute(
            "SELECT dateutc, json_extract(record,'$.tempf'), json_extract(record,'$.windspeedmph'), json_extract(record,'$.dewPoint') FROM obs WHERE dateutc BETWEEN ? AND ? AND json_extract(record,'$.tempf') IS NOT NULL",
            (int(start.timestamp() * 1000), int(end.timestamp() * 1000))).fetchall()
    except sqlite3.Error:
        return None
    acc = {}
    for ms, t_, w_, d_ in rows:
        k = datetime.fromtimestamp(ms / 1000, timezone.utc).replace(minute=0, second=0, microsecond=0)
        x = acc.setdefault(k, [0.0, 0.0, 0, 0.0, 0]); x[0] += t_; x[1] += w_ or 0.0; x[2] += 1
        if d_ is not None: x[3] += d_; x[4] += 1
    out = {k: (v[0] / v[2], v[1] / v[2], v[3] / v[4] if v[4] else None) for k, v in acc.items()}
    # covers the range when it holds a reading in the last two hours and one near the start
    return out if out and max(out) >= now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2) and min(out) <= start + timedelta(hours=2) else None
try:
    st = local_hours(now - timedelta(hours=a.back), now) or c.ambient_history(now - timedelta(hours=a.back), now)
    S = sorted((t.replace(tzinfo=None) + off, v[0]) for t, v in st.items())
    SD = sorted((t.replace(tzinfo=None) + off, v[2]) for t, v in st.items() if v[2] is not None)
except SystemExit as e:
    S = []; SD = []; print("station readings unavailable:", e)
fig, ax = plt.subplots(3, 1, figsize=(12, 10), dpi=130, sharex=True, gridspec_kw={"height_ratios": [3, 1.9, 1]})
t0, t1 = (S[0][0] if S else T[0]) - timedelta(hours=1), T[-1] + timedelta(hours=1)
for x in ax:
    x.axvspan(T[0], T[-1], color="#6250d6", alpha=0.06, zorder=0); x.grid(alpha=0.25)
    x.axvline(now.replace(tzinfo=None) + off, color="red", lw=1.2, alpha=0.6, zorder=2)
if "sunset_utc" in j:
    sunset = loc(j["sunset_utc"])
    for x in ax: x.axvline(sunset, color="darkorange", lw=1.2, ls="--", zorder=2)
    ax[1].annotate(f"sunset {sunset.hour % 12 or 12}:{sunset:%M}", (sunset, 0.02), textcoords="offset points", xytext=(4, 2), fontsize=8, color="darkorange")
top = ax[0]
if S:
    top.plot([t for t, _ in S], [v for _, v in S], color="crimson", lw=1.6, label="station (hourly mean)")
if SD:
    top.plot([t for t, _ in SD], [v for _, v in SD], color="teal", lw=1.4, label="station dewpoint (hourly mean)")
top.plot(T, [h["dewpoint"] for h in H], color="teal", ls="--", lw=1.4, marker="s", ms=3, alpha=0.85, label="forecast dewpoint as the equation uses it")
top.plot(T, [h["forecast"] for h in H], color="purple", ls="--", lw=1.4, marker="o", ms=3, alpha=0.85, label=f"{j['source']} forecast")
fin = [h["final"] for h in H]
top.fill_between(T, [f + j["bias"] - j["sd"] for f in fin], [f + j["bias"] + j["sd"] for f in fin], color="seagreen", alpha=0.16, zorder=1, label=f"equation {j['bias']:+g} F, +-{j['sd']:g} F")
top.plot(T, fin, color="seagreen", lw=1.4, ls=":", alpha=0.9, label="equation (raw)")
top.plot(T, [f + j["bias"] for f in fin], color="seagreen", lw=2.2, marker="o", ms=3, label="equation, bias applied")
lt = loc(j["low_utc"])
top.errorbar([lt], [j["low"]], yerr=[j["sd"]], fmt="*", color="darkgreen", ms=15, capsize=5, zorder=5, label=f"predicted low {j['low']:.0f} F +-{j['sd']:g}")
top.axhline(j["forecast_low"], color="purple", lw=0.8, ls=":", alpha=0.6)
top.annotate(f"{j['low']:.0f} F", (lt, j["low"] - j["sd"]), textcoords="offset points", xytext=(0, -16), ha="center", fontsize=10, color="darkgreen", weight="bold")
top.set_ylabel("temperature (F)"); top.legend(loc="upper right", fontsize=8, ncol=2, frameon=True)
asof = loc(j["as_of_utc"]); nd = datetime.strptime(j["night_date"], "%Y-%m-%d")
head = f"Night of {nd:%m/%d/%y}, as of {asof:%m/%d/%y} {asof.hour % 12 or 12}:{asof:%M}{'am' if asof.hour < 12 else 'pm'} ({j['as_of_utc'][11:16]}Z)"
top.set_title(f"{head}\nLow {j['low']:.0f} F +-{j['sd']:g}  (equation {j['equation_low']:.0f} F, bias {j['bias']:+g}; forecast low {j['forecast_low']:.0f} F, rule {j['rule']:.0f} F)   cloud {j['cloud_mean']}%, wind aloft up to {j['wind_aloft_max']} mph", fontsize=10)
# each factor of the equation's drop, 0 to 1: drop = A x night x wind x cloud x dryness, so any one near 0 removes it and the product is the share of the full drop (A) that is left
A = j["amp"]
fw = [math.exp(-(h["wind_aloft"] / 30.0) ** 3) for h in H]
fc = [1 - 0.8 * h["cloud"] / 100 for h in H]
fd = [min(1.0, max(0.0, h["forecast"] - h["dewpoint"]) / 12.0) for h in H]
# the equation's own night ramp (0 by day, up over 2 h after sunset unless --ramp says otherwise, down over 2 h after sunrise): not darkness; older low.py output lacks it, so back it out of the drop
fn = [h["night"] if "night" in h else (min(1.0, h["drop"] / (A * w * c_ * d_)) if A * w * c_ * d_ > 1e-9 else 0.0) for h, w, c_, d_ in zip(H, fw, fc, fd)]
share = [h["drop"] / A for h in H]
lines = (("sunset fade-in", fn, "#7e57c2"), ("wind 450 m up", fw, "#2a78d6"), ("cloud", fc, "gray"), ("dryness (temp - dew)", fd, "teal"))
for name, v, col in lines:
    ax[1].plot(T, v, color=col, lw=1.8, marker="o", ms=3)
ly = -1.0                                                  # the names at the right end, kept 0.07 apart (two lines can end at the same value)
for name, v, col in sorted(lines, key=lambda l: l[1][-1]):
    ly = max(v[-1], ly + 0.07)
    ax[1].annotate(name, (T[-1], v[-1]), xytext=(T[-1] + timedelta(minutes=25), ly), textcoords="data", va="center", fontsize=8, color=col)
ax[1].fill_between(T, share, color="#d95926", alpha=0.25, zorder=1)
ax[1].plot(T, share, color="#d95926", lw=2.4, label="product: the share of the full drop that is left")
ax[1].set_ylim(-0.03, 1.08); ax[1].set_ylabel("factor (1 = full drop,\n0 = none)"); ax[1].legend(loc="center left", fontsize=8, frameon=True)
ax[2].bar(T, [h["drop"] for h in H], width=0.03, color="#d95926", alpha=0.85); ax[2].set_ylabel("equation's\ndrop (F)")
ax[2].set_xlim(t0, t1); ax[2].xaxis.set_major_formatter(mdates.DateFormatter("%a %H:%M")); ax[2].xaxis.set_major_locator(mdates.HourLocator(interval=3))
ax[2].set_xlabel("local time (shaded: the night hours the equation covers; red line: now)")
fig.autofmt_xdate(); fig.tight_layout()
out = a.out or os.path.join(HERE, "log", f"low_plot_{datetime.now():%Y%m%d_%H%M}.svg")
os.makedirs(os.path.dirname(out), exist_ok=True)
fig.savefig(out, bbox_inches="tight")
if a.png:
    fig.savefig(out[:-4] + ".png", bbox_inches="tight")
print("saved", out)
