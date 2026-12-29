#!/usr/bin/env python3
"""A picture of tonight's low: the forecast temperature, the equation's adjusted temperature, the +- band around the predicted low, the wind aloft and the hourly drop. Needs matplotlib (Termux: pkg install matplotlib), nothing else; it runs low.py --json beside it, so the place, amplitude, bias and SD come from the same .env and options.
  python low_plot.py [OUT.png] [--from low.json] [any low.py options]     (--from: a file written by low.py --json-file, so no second request)        default ~/low.png (or ./low.png off Termux)"""
import json, os, subprocess, sys
from datetime import datetime, timedelta, timezone
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt, matplotlib.dates as md
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
src = None
if "--from" in args:                                   # a payload file written by low.py --json-file: no second request
    i = args.index("--from"); src = os.path.expanduser(args[i + 1]); del args[i:i + 2]
out = args.pop(0) if args and args[0].lower().endswith(".png") else os.path.join(os.path.expanduser("~") if os.path.isdir("/data/data/com.termux") else ".", "low.png")
if src:
    d = json.load(open(src))
else:
    r = subprocess.run([sys.executable, os.path.join(here, "low.py"), "--json"] + args, capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr.strip() or "low.py failed")
    d = json.loads(r.stdout)
d = d; tz = timezone(timedelta(seconds=d["utc_offset_seconds"]))
H = d["hours"]; t = [datetime.fromisoformat(h["utc"].replace("Z", "+00:00")).astimezone(tz) for h in H]
fc = [h["forecast"] for h in H]; fin = [h["final"] + d["bias"] for h in H]
low_t = datetime.fromisoformat(d["low_utc"].replace("Z", "+00:00")).astimezone(tz)
dark = "#14111f"; fg = "#e8e6f0"
fig, ax = plt.subplots(3, 1, figsize=(7.2, 7.0), dpi=130, sharex=True, gridspec_kw={"height_ratios": [3, 1.9, 1.1]}, facecolor=dark)
for a in ax:
    a.set_facecolor(dark); a.tick_params(colors=fg, labelsize=8); [s.set_color("#59546e") for s in a.spines.values()]; a.grid(alpha=0.2)
if "sunset_utc" in d:
    ss = datetime.fromisoformat(d["sunset_utc"].replace("Z", "+00:00")).astimezone(tz)
    for a in ax: a.axvline(ss, color="#ffb74d", lw=1.1, ls="--")
    ax[1].annotate(f"sunset {ss.hour % 12 or 12}:{ss:%M}", (ss, 0.02), textcoords="offset points", xytext=(4, 2), color="#ffb74d", fontsize=7.5)
a = ax[0]
a.plot(t, fc, color="#8f8aa6", lw=1.6, ls="--", label=f"{d['source']} forecast (low {d['forecast_low']:.0f} F)")
a.plot(t, [h["dewpoint"] for h in H], color="#5ec8d8", lw=1.5, ls="--", label="dewpoint the equation uses")
a.plot(t, fin, color="#3ddc97", lw=2.2, label=f"adjusted by the equation (low {d['low']:.0f} F)")
if d["sd"]:
    a.fill_between(t, [v - d["sd"] for v in fin], [v + d["sd"] for v in fin], color="#3ddc97", alpha=0.15, label=f"+-{d['sd']:g} F")
    a.fill_between(t, [v - 2 * d["sd"] for v in fin], [v + 2 * d["sd"] for v in fin], color="#3ddc97", alpha=0.07, label=f"+-{2*d['sd']:g} F")
a.scatter([low_t], [d["low"]], marker="*", s=220, color="#ffd23f", edgecolor="black", zorder=5)
a.annotate(f"{d['low']:.0f} F", (low_t, d["low"]), textcoords="offset points", xytext=(8, -14), color="#ffd23f", fontsize=10, weight="bold")
if 32 >= min(fin) - 2 * d["sd"]: a.axhline(32, color="#6ec6ff", lw=0.8, ls=":")
a.set_ylabel("temperature (F)", color=fg, fontsize=9); a.legend(fontsize=7.5, frameon=False, labelcolor=fg, loc="upper right")
asof = datetime.fromisoformat(d["as_of_utc"].replace("Z", "+00:00")).astimezone(tz) if d.get("as_of_utc") else None
head = f"Night of {datetime.strptime(d['night_date'], '%Y-%m-%d'):%m/%d/%y}, as of {asof:%m/%d/%y} {asof.hour % 12 or 12}:{asof:%M}{'am' if asof.hour < 12 else 'pm'} ({d['as_of_utc'][11:16]}Z)\n" if asof else "Tonight's "
a.set_title(f"{head}low {d['low']:.0f} F +-{d['sd']:g}  (forecast {d['forecast_low']:.0f} F)", color=fg, fontsize=11)
# each factor of the drop, 0 to 1 (drop = A x night x wind x cloud x dryness): any one near 0 removes it, the product is the share of the full drop that is left
import math
A = d["amp"]
fw = [math.exp(-(h["wind_aloft"] / 30.0) ** 3) for h in H]; fcl = [1 - 0.8 * h["cloud"] / 100 for h in H]
fd = [min(1.0, max(0.0, h["forecast"] - h["dewpoint"]) / 12.0) for h in H]
# the equation's own night ramp (0 by day, up over 2 h after sunset unless --ramp says otherwise, down over 2 h after sunrise): not darkness; older low.py output lacks it, so back it out of the drop
fn = [h["night"] if "night" in h else (min(1.0, h["drop"] / (A * w * c_ * d_)) if A * w * c_ * d_ > 1e-9 else 0.0) for h, w, c_, d_ in zip(H, fw, fcl, fd)]
share = [h["drop"] / A for h in H]
lines = (("sunset fade-in", fn, "#b39ddb"), ("wind", fw, "#6ec6ff"), ("cloud", fcl, "#b0b0b0"), ("dryness", fd, "#5ec8d8"))
for name, v, col in lines: ax[1].plot(t, v, color=col, lw=1.6)
ax[1].fill_between(t, share, color="#ff9f6e", alpha=0.3); ax[1].plot(t, share, color="#ff9f6e", lw=2.4)
ly = -1.0
for name, v, col in sorted(lines + (("= drop share", share, "#ff9f6e"),), key=lambda l: l[1][-1]):
    ly = max(v[-1], ly + 0.1)
    ax[1].annotate(name, (t[-1], v[-1]), xytext=(t[-1] + timedelta(minutes=20), ly), textcoords="data", va="center", fontsize=7, color=col)
ax[1].set_ylim(-0.03, 1.08); ax[1].set_ylabel("factors (1 = full,\n0 = none)", color=fg, fontsize=8)
ax[2].bar(t, [h["drop"] for h in H], width=0.03, color="#3ddc97"); ax[2].set_ylabel("drop (F)", color=fg, fontsize=8)
ax[2].xaxis.set_major_formatter(md.DateFormatter("%-I%p", tz=tz)); ax[2].xaxis.set_major_locator(md.HourLocator(interval=2, tz=tz))
fig.tight_layout(); fig.savefig(out, facecolor=dark); print(out)
