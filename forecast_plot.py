"""
forecast_plot.py -- the PNGs of forecast_verify.py:
  python forecast_verify.py plot --station KJLN      the latest saved forecasts
  python forecast_verify.py board --station KJLN     misses so far, latest changes
  python forecast_verify.py score --png scores.png   the scores so far
  python forecast_verify.py stability --png s.png    how each date's forecast moved
"""
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
import numpy as np

import forecast_verify as fv

# A source keeps its colour and marker in every plot, whichever sources are shown.
STYLE = {"wu": ("Wunderground", "#257de0", "o"), "nws": ("NWS point", "#f47230", "s"),
         "ow": ("OpenWeather", "#7a5cc7", "P"),
         "nbm": ("NBM (guidance)", "#00b894", "^"), "google": ("Google", "#b0127b", "D")}
INK, SOFT, GRID = "#191919", "#666666", "#e6e6e6"
HALO = [pe.withStroke(linewidth=3, foreground="white")]     # keeps a number readable on a line


def _axes(ax, title):
    ax.set_title(title, loc="left", fontsize=11, fontweight="bold", color=INK)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(colors=SOFT, labelsize=9, length=0)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#bbbbbb")


def forecast_png(conn, info, out, extra=None, past_days=5):
    """The latest run's forecasts after the last few observed days. extra:
    {source: rows} drawn but not in the database. False if nothing is saved."""
    station, tz = info["station"], ZoneInfo(info["tz"])
    run = conn.execute("SELECT MAX(run_time) FROM forecast_issued WHERE station=?", (station,)).fetchone()[0]
    if run is None:
        return False
    fc = defaultdict(dict)                              # source: {(element, date): (F, PoP)}
    for r in conn.execute("SELECT * FROM forecast_issued WHERE station=? AND run_time=?", (station, run)):
        fc[r["source"]][r["element"], date.fromisoformat(r["valid_date"])] = (r["temp_f"], r["pop"])
    for source, rows in (extra or {}).items():
        fc[source] = {(e, d): (t, p) for e, d, t, p in rows}
    sources = [s for s in STYLE if s in fc]
    local = fv.parse_time(run).astimezone(tz)
    day0 = local.date()
    first, last = day0 - timedelta(days=past_days), max(d for s in sources for _, d in fc[s])
    truth = {(r["element"], date.fromisoformat(r["valid_date"])): r["value"] for r in conn.execute(
        "SELECT * FROM forecast_truth WHERE station=? AND valid_date>=?", (station, first.isoformat()))}
    normals = {r["mmdd"]: r for r in conn.execute("SELECT * FROM forecast_normals WHERE station=?", (station,))}
    x = lambda d, element="max": (d - day0).days + (0.5 if element in ("min", "wet_night") else 0)
    dodge = {s: 0.13 * (i - (len(sources) - 1) / 2) for i, s in enumerate(sources)}

    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(13, 8.6), sharex=True, height_ratios=(2.5, 1))
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    for element, column in (("max", "tmax"), ("min", "tmin")):
        line = [(x(d, element), normals[(d + timedelta(days=element == "min")).strftime("%m-%d")][column])
                for d in days if (d + timedelta(days=element == "min")).strftime("%m-%d") in normals]
        if line:
            ax.plot(*zip(*line), color="#a8a8a8", linewidth=1.2, linestyle=(0, (5, 4)), zorder=1,
                    label="1991-2020 normal" if element == "max" else None)
        above = element == "max"
        labels = {}                                     # one number a period: observed, else NWS, else the next source
        for s in [s for s in ("nws", "nbm", "wu", "ow", "google") if s in fc]:
            for (e, d), (t, _) in fc[s].items():
                if e == element and (e, d) not in truth:
                    labels.setdefault(d, []).append(t)
        for s in sources:
            pts = sorted((x(d, e) + dodge[s], t) for (e, d), (t, _) in fc[s].items() if e == element)
            name, color, marker = STYLE[s]
            ax.plot(*zip(*pts), color=color, marker=marker, markersize=8, linewidth=2, markeredgecolor="white",
                    markeredgewidth=1.2, zorder=3, label=name if above else None)
        seen = sorted((x(d, e), t) for (e, d), t in truth.items() if e == element)
        if seen:
            ax.plot(*zip(*seen), color=INK, marker="o", markersize=8, linewidth=2, markeredgecolor="white",
                    markeredgewidth=1.2, zorder=4, label="Observed (ASOS)" if above else None)
        for px, value, edge in ([(a, b, b) for a, b in seen] +
                                [(x(d, element), v[0], max(v) if above else min(v)) for d, v in labels.items()]):
            ax.annotate(f"{value:.0f}", (px, edge), xytext=(0, 9 if above else -9), textcoords="offset points",
                        ha="center", va="bottom" if above else "top", fontsize=9, color=INK, path_effects=HALO, zorder=6)
    _axes(ax, "Highs (upper) and overnight lows (lower), F")
    ax.margins(y=0.12)

    width = 0.4 / max(len(sources), 1)
    for i, s in enumerate(sources):
        bars = [(x(d, e) + (i - (len(sources) - 1) / 2) * width, p)
                for (e, d), (_, p) in fc[s].items() if p is not None]
        if bars:
            ax2.bar(*zip(*bars), width=width * 0.86, color=STYLE[s][1])
    fell = [x(d, e) for (e, d), v in truth.items() if e in fv.WET.values() and v]
    if fell:
        ax2.plot(fell, [6] * len(fell), linestyle="none", marker="v", markersize=9, color=INK,
                 label="Observed: 0.01 in or more")
        ax2.legend(loc="upper left", frameon=False, fontsize=9, labelcolor=INK)
    _axes(ax2, "Chance of precipitation, day and night, %")
    ax2.set_ylim(0, 105)
    now = (local.hour + local.minute / 60 - 13) / 24
    for a in (ax, ax2):
        a.axvline(now, color=SOFT, linewidth=1)
        for d in days:
            if d.weekday() >= 5:
                a.axvspan(x(d) - 0.25, x(d) + 0.75, color="#f6f6f6", zorder=0)
    ax.annotate("fetched", (now, 1), xycoords=("data", "axes fraction"), xytext=(4, -3),
                textcoords="offset points", va="top", fontsize=8.5, color=SOFT)
    ax2.set_xticks([x(d) + 0.25 for d in days], [f"{d:%a}\n{d.month}/{d.day}" for d in days])
    ax2.set_xlim(x(first) - 0.3, x(last) + 0.8)
    fig.text(0.045, 0.985, f"{station}  {info['name']}", va="top", fontsize=14, fontweight="bold", color=INK)
    fig.text(0.045, 0.935, f"Forecasts fetched {local:%a %b} {local.day}, {local:%H:%M %Z}. A low belongs to the "
             "night after its date. Numbers: observed, then NWS, then NBM.", fontsize=9.5, color=SOFT)
    handles, names = ax.get_legend_handles_labels()
    fig.legend(handles, names, loc="upper right", bbox_to_anchor=(0.985, 0.99), ncol=len(names), frameon=False,
               fontsize=9, labelcolor=INK, columnspacing=1.3, handletextpad=0.5)
    fig.tight_layout(rect=(0.01, 0, 1, 0.93))
    fig.savefig(out, dpi=150, facecolor="white")
    plt.close(fig)
    return True


def score_png(cases, sources, title, out):
    """Error by days ahead for each source, and the first two sources head to head."""
    rng = np.random.default_rng(0)
    present = [s for s in sources if any(s in c for g in cases.values() for c in g.values())]
    a, b = (present + [None, None])[:2]
    fig, axes = plt.subplots(2, 3, figsize=(14, 8.4), sharex="col")
    dates = {k[2] for g in cases.values() for k in g}
    for col, (element, name, unit) in enumerate((
            ("max", "Highs", "mean absolute error, F"), ("min", "Overnight lows", "mean absolute error, F"),
            ("wet", "Precipitation yes/no", "Brier score"))):
        top, low = axes[0][col], axes[1][col]
        _axes(top, f"{name}: {unit}")
        _axes(low, f"{STYLE[a][0]} minus {STYLE[b][0]}" if b else "")
        lines, night, ticks = defaultdict(list), 0.5 if element == "min" else 0, {}
        for lead in sorted(k[1] for k in cases if k[0] == element):
            group = cases[element, lead]
            here = [s for s in present if any(s in c for c in group.values())]
            blocks = fv.shared(group, here)             # OpenWeather only where it has the others' cases
            here, common = (blocks[0][0], list(blocks[0][1].values())) if blocks else ([], [])
            px = lead + night + (0.5 if lead == fv.EXTENDED else 0)
            ticks[px] = fv.tier(lead) if lead == fv.EXTENDED else f"{lead + night:g}"
            for s in here if common else []:
                err = np.array([c[s] - c["obs"] for c in common])
                lines[s].append((px, np.mean(err ** 2) if element == "wet" else np.abs(err).mean()))
            diffs = fv.paired_diffs(group, a, b, element) if b else {}
            if len(diffs) >= 5:
                mean, lo, hi, _ = fv.block_bootstrap(diffs, 10 if lead == fv.EXTENDED else lead, rng)
                enough = len(diffs) >= fv.MIN_DATES
                low.plot([px, px], [lo, hi], color=INK if enough else "#a8a8a8", linewidth=2, solid_capstyle="round")
                low.plot(px, mean, marker="o", markersize=8, color=INK if enough else "white",
                         markeredgecolor=INK if enough else "#a8a8a8", markeredgewidth=1.5)
        for s in present:
            if lines[s]:
                label, color, marker = STYLE[s]
                top.plot(*zip(*lines[s]), color=color, marker=marker, markersize=8, linewidth=2,
                         markeredgecolor="white", markeredgewidth=1.2, label=label)
        top.set_ylim(bottom=0)
        top.margins(x=0.06)
        top.tick_params(labelbottom=True)
        low.axhline(0, color=SOFT, linewidth=1)
        reach = max(map(abs, low.get_ylim()))
        low.set_ylim(-reach, reach)
        if b:
            for y, va, who in ((0.98, "top", b), (0.02, "bottom", a)):
                low.text(0.99, y, f"{STYLE[who][0]} better", transform=low.transAxes, ha="right", va=va,
                         fontsize=9, color=SOFT, path_effects=HALO)
        for ax in (top, low):
            ax.set_xticks(list(ticks), list(ticks.values()))
        low.set_xlabel("Days ahead", fontsize=9.5, color=SOFT)
    fig.text(0.02, 0.985, title, va="top", fontsize=14, fontweight="bold", color=INK)
    fig.text(0.02, 0.93, f"{len(dates)} dates, {min(dates)} to {max(dates)}. Lower is better. Bottom row: 95% interval "
             f"over dates; gray and hollow = fewer than {fv.MIN_DATES} dates, too early to say.", fontsize=9.5, color=SOFT)
    handles, names = axes[0][0].get_legend_handles_labels()
    fig.legend(handles, names, loc="upper right", bbox_to_anchor=(0.99, 0.99), ncol=4, frameon=False, fontsize=9.5,
               labelcolor=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.92), h_pad=2)
    fig.savefig(out, dpi=150, facecolor="white")
    plt.close(fig)


def stability_png(histories, truth, station, out, panels=6):
    """One panel a date: each source's forecast of it, run by run, and what happened."""
    days = {p: sorted({k[2] for k, runs in histories.items() if k[:2] == (station, p) and len(runs) >= fv.MIN_RUNS})
            for p in ("max", "min")}
    known = [d for d in days["max"] if (station, "max", d) in truth]
    # the latest dates already observed; before there are any, the first ones coming
    show = known[-panels:] if known else days["max"][:panels]
    if not show:
        return False
    fig, axes = plt.subplots(3, len(show), figsize=(2.5 * len(show) + 1.5, 8.6), sharex=True, sharey="row", squeeze=False)
    names = {}
    for row, (period, title) in enumerate((("max", "High, F"), ("min", "Overnight low, F"),
                                           ("wet_day", "Chance of rain by day, %"))):
        for col, day in enumerate(show):
            ax, d = axes[row][col], date.fromisoformat(day)
            _axes(ax, f"{d:%a} {d.month}/{d.day}" if row == 0 else "")
            runs = histories.get((station, period, day), {})
            start = datetime(d.year, d.month, d.day, 12, tzinfo=fv.UTC)
            for s, (name, color, marker) in STYLE.items():
                pts = [((t - start).total_seconds() / 86400, runs[t][s]) for t in sorted(runs) if s in runs[t]]
                if pts:
                    names[name], = ax.plot(*zip(*pts), color=color, marker=marker, markersize=5, linewidth=2,
                                           markeredgecolor="white", markeredgewidth=0.6)
            obs = truth.get((station, period, day))
            if obs is not None and period != "wet_day":
                names["Observed"] = ax.axhline(obs, color=INK, linewidth=1.3, linestyle=(0, (5, 3)))
                ax.annotate(f"{obs:.0f}", (0.02, obs), xycoords=("axes fraction", "data"), xytext=(0, 3),
                            textcoords="offset points", fontsize=9, color=INK, path_effects=HALO)
            elif obs is not None:
                ax.text(0.03, 0.96, "0.01 in or more" if obs else "none, or a trace", transform=ax.transAxes, va="top", fontsize=9, color=INK)
            if period == "wet_day":
                ax.set_ylim(0, 105)
                ax.set_xlabel("days before", fontsize=9, color=SOFT)
                ax.xaxis.set_major_formatter(lambda v, _: f"{abs(v):g}")
        axes[row][0].set_ylabel(title, fontsize=10, color=INK)
    fig.text(0.02, 0.985, f"{station}: how the forecast for each date moved", va="top", fontsize=14,
             fontweight="bold", color=INK)
    fig.text(0.02, 0.93, "Each panel is one date; time runs left to right, up to the date itself. "
             "A useful forecast settles early and stays put.", fontsize=9.5, color=SOFT)
    fig.legend(names.values(), names.keys(), loc="upper right", bbox_to_anchor=(0.99, 0.99), ncol=len(names),
               frameon=False, fontsize=9.5, labelcolor=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    fig.savefig(out, dpi=150, facecolor="white")
    plt.close(fig)
    return True


def _tint(value, full, colors):
    """White to one of two colours (below zero, above zero), full strength at +-full."""
    if not value:
        return "white"
    rgb = np.array(matplotlib.colors.to_rgb(colors[value > 0]))
    return tuple(1 - (1 - rgb) * (0.18 + 0.82 * min(abs(value) / full, 1)))


def board_png(conn, info, now, ahead, out, past_days=4, next_days=6):
    """Past days: how far off each source was. Coming days: its newest forecast
    and the change since the run before. Today is in the middle."""
    cells, observed, newest, before = fv.board_cells(conn, info, now, ahead, past_days, next_days)
    today = now.astimezone(ZoneInfo(info["tz"])).date()
    days = [today + timedelta(days=i) for i in range(-past_days, next_days + 1)]
    normals = {r["mmdd"]: r for r in conn.execute("SELECT * FROM forecast_normals WHERE station=?", (info["station"],))}
    sources = [s for s in fv.SOURCES if s != "ow" or any(k[0] == s for k in cells)]
    step = len(sources) + 2.0
    heat, water = ("#7fb2ee", "#f3a08c"), ("#d9b98a", "#7fd0c0")      # cooler/warmer, drier/wetter
    blocks = (("High, F", ("max",), heat, 8), ("Overnight low, F", ("min",), heat, 8),
              ("Rain by day, %", ("wet_day",), water, 60), ("Rain by night, %", ("wet_night",), water, 60))
    left, mean_past, mean_next = 2.5, 2.5, 2.5 + 1.25 + len(days)       # columns: labels, mean miss, days, mean change
    col = {d: left + 1.25 + i for i, d in enumerate(days)}
    height = 1.3 + len(blocks) * step
    fig = plt.figure(figsize=(14, 0.42 * height + 1.0))
    ax = fig.add_axes((0.01, 0.01, 0.98, 0.98))
    ax.set_xlim(0, mean_next + 1.3)
    ax.set_ylim(height, -1.9)
    ax.axis("off")

    def text(x, y, t, **kw):
        ax.text(x, y, t, **{"ha": "center", "va": "center", "fontsize": 11, "color": INK, **kw})

    def box(x, y, color, edge="white", w=1.0):
        inset = 0 if edge == "white" else 0.04          # an outline stays clear of its neighbours
        ax.add_patch(plt.Rectangle((x + inset, y - 0.5 + inset), w - 2 * inset, 1 - 2 * inset, facecolor=color,
                                   edgecolor=edge, linewidth=1.5))

    stamp = now.astimezone(ZoneInfo(info["tz"]))
    text(0.05, -1.45, f"{info['station']}  {info['name']}", ha="left", fontsize=15, fontweight="bold")
    when = "the day before" if ahead == 1 else "the same day" if ahead == 0 else f"{ahead} days before"
    gaps = {round((newest[s] - before[s]).total_seconds() / 3600) for s in newest if before[s]}
    since = f"{min(gaps)} h earlier" if len(gaps) == 1 else "at least 6 h earlier"
    text(0.05, -0.75, f"{stamp:%a %b} {stamp.day}, {stamp:%H:%M %Z}", ha="left", fontsize=10, color=SOFT)
    text(col[days[0]], -0.75, f"MISSED BY: forecast made {when}, minus observed", ha="left", fontsize=10, fontweight="bold")
    text(col[today] + 1.08, -0.75, f"COMING: newest forecast, and change from the run {since}" if gaps else
         "COMING: newest forecast (changes appear after the next run)", ha="left", fontsize=10, fontweight="bold")
    ax.add_patch(plt.Rectangle((col[today], -0.3), 1, height - 0.75, facecolor="#f3f3f3", edgecolor="none", zorder=0))
    for d in days:
        text(col[d] + 0.5, 0.15, "Today" if d == today else f"{d:%a}", fontweight="bold")
        text(col[d] + 0.5, 0.72, f"{d.month}/{d.day}", fontsize=9, color=SOFT)
    text(mean_past + 0.6, 0.45, "average\nmiss", fontsize=9, color=SOFT)
    text(mean_next + 0.6, 0.45, "average\nchange", fontsize=9, color=SOFT)

    y = 1.9
    for title, (period,), colors, full in blocks:
        rain = period in fv.WET.values()
        text(0.05, y, title, ha="left", fontsize=11.5, fontweight="bold")
        for d in days:                                  # the observed row; normals for the days to come
            if (period, d) in observed:
                v = observed[period, d]
                text(col[d] + 0.5, y, ("wet" if v else "dry") if rain else f"{v:.0f}", fontweight="bold")
            elif fv.window(info["tz"], period, d)[0] <= now:
                over = fv.window(info["tz"], period, d)[1] <= now       # over, but not settled (yet)
                v = None if over else fv.so_far(conn, info, period, d, now)
                now_text = "?" if v is None else ("wet already" if v else "dry so far") if rain else f"{v:.0f} so far"
                text(col[d] + 0.5, y, now_text, fontsize=9.5, fontweight="bold")
            elif not rain:
                n = normals.get((d + timedelta(days=period == "min")).strftime("%m-%d"))
                if n:
                    text(col[d] + 0.5, y, f"({n['tmax' if period == 'max' else 'tmin']:.0f})", fontsize=9, color=SOFT)
        for i, s in enumerate(sources, 1):
            name, color, marker = STYLE[s]
            ax.plot(0.2, y + i, marker=marker, color=color, markersize=8)
            text(0.42, y + i, name, ha="left", fontsize=10.5)
            row = {d: cells[s, period, d] for d in days if (s, period, d) in cells}
            for d in days:
                kind, value, delta = row.get(d, (None, None, None))
                x = col[d]
                if kind == "miss":
                    box(x, y + i, _tint(delta, full, colors))
                    text(x + 0.5, y + i, f"{delta:+.0f}" if delta else "0")
                elif kind == "running":
                    box(x, y + i, "white", edge="#8c8c8c")
                    text(x + 0.5, y + i, f"{value:.0f}")
                elif kind == "waiting":
                    text(x + 0.5, y + i, f"{value:.0f}", color=SOFT)
                elif kind == "next":
                    box(x, y + i, _tint(delta, full, colors))
                    if delta is not None:
                        text(x + 0.33, y + i, f"{value:.0f}")
                        text(x + 0.74, y + i, f"{delta:+.0f}" if delta else "0", fontsize=9,
                             fontweight="bold" if delta else "normal", color=INK if delta else SOFT)
                    else:
                        text(x + 0.5, y + i, f"{value:.0f}")
                else:
                    text(x + 0.5, y + i, "\u00b7", color="#b5b5b5")
            misses = [abs(c[2]) for c in row.values() if c[0] == "miss"]
            changes = [c[2] for c in row.values() if c[0] == "next" and c[2] is not None]
            if misses:
                text(mean_past + 0.6, y + i, f"{np.mean(misses):.1f}", fontsize=10.5)
            if changes:
                text(mean_next + 0.6, y + i, f"{np.mean(changes):+.1f}", fontsize=10.5)
        y += step
    text(0.05, height - 0.55, "Red: too warm, or raised.  Blue: too cold, or lowered.  Teal: too wet, or raised.  Tan: too dry, "
         "or lowered.  Outlined: happening now.  ?: not known (yet).  ( ) = 1991-2020 normal.", ha="left", fontsize=9, color=SOFT)
    fig.savefig(out, dpi=140, facecolor="white")
    plt.close(fig)
