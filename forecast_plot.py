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


def forecast_png(conn, info, out, extra=None, past_days=4):
    """A column a day with the sources side by side: their final forecasts and the
    observation (black bar) on past days, their newest forecasts on the days to come.
    extra: {source: rows} drawn but not in the database. False if nothing is saved."""
    station, tz = info["station"], ZoneInfo(info["tz"])
    run = conn.execute("SELECT MAX(run_time) FROM forecast_issued WHERE station=?", (station,)).fetchone()[0]
    if run is None:
        return False
    local = fv.parse_time(run).astimezone(tz)
    today = local.date()
    first = today - timedelta(days=past_days)
    runs = defaultdict(lambda: defaultdict(dict))       # (period, date): {source: {run time: value}}
    for r in conn.execute("SELECT * FROM forecast_issued WHERE station=? AND valid_date>=?", (station, first.isoformat())):
        t, d = fv.parse_time(r["run_time"]), date.fromisoformat(r["valid_date"])
        runs[r["element"], d][r["source"]][t] = r["temp_f"]
        if r["pop"] is not None:
            runs[fv.WET[r["element"]], d][r["source"]][t] = r["pop"]
    fc = {(p, d): fv.final_forecasts(had, fv.window(info["tz"], p, d)[0]) for (p, d), had in runs.items()}
    for source, rows in (extra or {}).items():
        for element, d, temp, pop in rows:
            for p, value in ((element, temp), (fv.WET[element], pop)):
                if value is not None and fv.window(info["tz"], p, d)[0] > fv.parse_time(run):
                    fc.setdefault((p, d), {})[source] = value
    truth = {(r["element"], date.fromisoformat(r["valid_date"])): r["value"] for r in conn.execute(
        "SELECT * FROM forecast_truth WHERE station=? AND valid_date>=?", (station, first.isoformat()))}
    normals = {r["mmdd"]: r for r in conn.execute("SELECT * FROM forecast_normals WHERE station=?", (station,))}
    sources = [s for s in STYLE if any(s in v for v in fc.values())]
    if not sources:
        return False
    last = max(d for (_, d), v in fc.items() if v)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    slot = 0.84 / len(sources)
    at = lambda i, s: i + (sources.index(s) - (len(sources) - 1) / 2) * slot

    fig, axes = plt.subplots(4, 1, figsize=(max(9, 1.12 * len(days) + 0.8), 12), sharex=True,
                             height_ratios=(3, 3, 1.25, 1.25))
    for ax, (period, title) in zip(axes, (("max", "High, F"), ("min", "Overnight low, F (the night after the date)"),
                                          ("wet_day", "Chance of rain by day, %"),
                                          ("wet_night", "Chance of rain by night, %"))):
        _axes(ax, title)
        rain = period in fv.WET.values()
        ax.tick_params(length=0)
        for i, d in enumerate(days):
            if i % 2:
                ax.axvspan(i - 0.5, i + 0.5, color="#f5f5f5", zorder=0)
            obs = truth.get((period, d))
            if rain and obs is not None:
                ax.text(i, 143, "wet" if obs else "dry", ha="center", va="center", fontsize=10.5, fontweight="bold", color=INK)
            elif obs is not None:
                ax.plot([i - 0.46, i + 0.46], [obs, obs], color=INK, linewidth=2.5, solid_capstyle="butt", zorder=2)
                ax.text(i, 1.0, f"{obs:.0f}", transform=ax.get_xaxis_transform(), ha="center", va="top",
                        fontsize=11.5, fontweight="bold", color=INK)
            normal = normals.get((d + timedelta(days=period == "min")).strftime("%m-%d"))
            if normal and not rain:
                v = normal["tmax" if period == "max" else "tmin"]
                ax.plot([i - 0.5, i + 0.5], [v, v], color="#a8a8a8", linewidth=1.2, linestyle=(0, (4, 3)), zorder=1)
            for s, value in fc.get((period, d), {}).items():
                _, color, marker = STYLE[s]
                if rain:
                    ax.bar(at(i, s), value, width=slot * 0.8, color=color, zorder=3)
                else:
                    ax.plot(at(i, s), value, marker=marker, markersize=9, color=color, markeredgecolor="white",
                            markeredgewidth=0.8, zorder=4)
                under = not rain and obs is not None and value < obs        # keep clear of the bar
                ax.annotate(f"{value:.0f}", (at(i, s), value), xytext=(0, -8 if under else 2 if rain else 8),
                            textcoords="offset points", ha="center", va="top" if under else "bottom",
                            fontsize=8 if rain else 9.5, color=INK, path_effects=HALO, zorder=5)
        if rain:
            ax.set_ylim(0, 160)
            ax.set_yticks([0, 50, 100])
        else:
            lo, hi = ax.get_ylim()
            ax.set_ylim(lo - 0.10 * (hi - lo), hi + 0.16 * (hi - lo))       # room for the observed row
        ax.axvline(past_days + 0.5, color=SOFT, linewidth=1)
        ax.set_xticks(range(len(days)), [f"{'Today' if d == today else f'{d:%a}'}\n{d.month}/{d.day}" for d in days])
        ax.tick_params(labelbottom=True, labelsize=9.5)
    axes[0].set_xlim(-0.5, len(days) - 0.5)
    fig.text(0.02, 0.99, f"{station}  {info['name']}", va="top", fontsize=14, fontweight="bold", color=INK)
    fig.text(0.02, 0.965, f"Forecasts of {local:%a %b} {local.day}, {local:%H:%M %Z}. Days gone by show each source's "
             "final forecast, the last before the day or night began.", va="top", fontsize=9.5, color=SOFT)
    from matplotlib.lines import Line2D
    handles = [Line2D([], [], color=STYLE[s][1], marker=STYLE[s][2], markersize=9, linestyle="none", label=STYLE[s][0])
               for s in sources]
    handles += [Line2D([], [], color=INK, linewidth=2.5, label="Observed (bold number)"),
                Line2D([], [], color="#a8a8a8", linewidth=1.2, linestyle=(0, (4, 3)), label="1991-2020 normal")]
    fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(0.013, 0.95), ncol=len(handles), frameon=False,
               fontsize=10, labelcolor=INK, columnspacing=1.4, handletextpad=0.4)
    fig.tight_layout(rect=(0.005, 0, 1, 0.925), h_pad=1.2)
    fig.savefig(out, dpi=140, facecolor="white")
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
    """A sheet. Past days: each source's forecast and how far off it was. Coming days:
    its newest forecast and the change since the run before. Today is in the middle."""
    cells, observed, newest, before = fv.board_cells(conn, info, now, ahead, past_days, next_days)
    today = now.astimezone(ZoneInfo(info["tz"])).date()
    days = [today + timedelta(days=i) for i in range(-past_days, next_days + 1)]
    normals = {r["mmdd"]: r for r in conn.execute("SELECT * FROM forecast_normals WHERE station=?", (info["station"],))}
    sources = [s for s in fv.SOURCES if s != "ow" or any(k[0] == s for k in cells)]
    step = len(sources) + 1.6
    heat, water = ("#7fb2ee", "#f3a08c"), ("#d9b98a", "#7fd0c0")      # cooler/warmer, drier/wetter
    blocks = (("High, F", ("max",), heat, 8), ("Overnight low, F", ("min",), heat, 8),
              ("Rain by day, %", ("wet_day",), water, 60), ("Rain by night, %", ("wet_night",), water, 60))
    left, mean_past, mean_next = 2.5, 2.5, 2.5 + 1.25 + len(days)       # columns: labels, mean miss, days, mean change
    col = {d: left + 1.25 + i for i, d in enumerate(days)}
    height = 1.9 + len(blocks) * step
    fig = plt.figure(figsize=(14, 0.42 * height + 1.0))
    ax = fig.add_axes((0.01, 0.01, 0.98, 0.98))
    ax.set_xlim(0, mean_next + 1.3)
    ax.set_ylim(height, -1.9)
    ax.axis("off")

    def text(x, y, t, **kw):
        ax.text(x, y, t, **{"ha": "center", "va": "center", "fontsize": 11, "color": INK, **kw})

    def box(x, y, color, edge="#c9c9c9", w=1.0):
        inset = 0 if edge == "#c9c9c9" else 0.04        # an outline stays clear of its neighbours
        ax.add_patch(plt.Rectangle((x + inset, y - 0.5 + inset), w - 2 * inset, 1 - 2 * inset, facecolor=color,
                                   edgecolor=edge, linewidth=1.5 if inset else 0.8, zorder=2 if inset else 1))

    def pair(x, y, value, delta):
        if delta is None:
            text(x + 0.5, y, f"{value:.0f}")
        else:
            text(x + 0.31, y, f"{value:.0f}")
            text(x + 0.74, y, f"{delta:+.0f}" if delta else "0", fontsize=9,
                 fontweight="bold" if delta else "normal", color=INK if delta else SOFT)

    stamp = now.astimezone(ZoneInfo(info["tz"]))
    text(0.05, -1.45, f"{info['station']}  {info['name']}", ha="left", fontsize=15, fontweight="bold")
    when = "the day before" if ahead == 1 else "the same day" if ahead == 0 else f"{ahead} days before"
    gaps = {round((newest[s] - before[s]).total_seconds() / 3600) for s in newest if before[s]}
    since = f"{min(gaps)} h earlier" if len(gaps) == 1 else "at least 6 h earlier"
    text(0.05, -0.75, f"{stamp:%a %b} {stamp.day}, {stamp:%H:%M %Z}", ha="left", fontsize=10, color=SOFT)
    text(col[days[0]], -0.75, "PAST: final forecast, and its miss (forecast - observed)" if ahead is None else
         f"PAST: forecast made {when}, and its miss", ha="left", fontsize=10, fontweight="bold")
    text(col[today] + 1.08, -0.75, f"COMING: newest forecast, and change from the run {since}" if gaps else
         "COMING: newest forecast (changes appear after the next run)", ha="left", fontsize=10, fontweight="bold")
    ax.add_patch(plt.Rectangle((col[today], -0.3), 1, 1.45, facecolor="#dedede", edgecolor="none", zorder=0))
    for d in days:
        text(col[d] + 0.5, 0.15, "Today" if d == today else f"{d:%a}", fontweight="bold")
        text(col[d] + 0.5, 0.72, f"{d.month}/{d.day}", fontsize=9, color=SOFT)
    text(mean_past + 0.6, 0.45, "average\nmiss", fontsize=9, color=SOFT)
    text(mean_next + 0.6, 0.45, "average\nchange", fontsize=9, color=SOFT)

    y = 1.9
    for title, (period,), colors, full in blocks:
        rain = period in fv.WET.values()
        for i in range(len(sources) + 1):               # the sheet's cells
            shade = "#ececec" if i == 0 else "white"
            box(0, y + i, shade, w=mean_past)
            box(mean_past, y + i, shade, w=col[days[0]] - mean_past)
            for d in days:
                box(col[d], y + i, "#dedede" if i == 0 and d == today else shade)
            box(mean_next, y + i, shade, w=1.25)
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
                    pair(x, y + i, value, delta)
                elif kind == "running":
                    box(x, y + i, "white", edge="#8c8c8c")
                    text(x + 0.5, y + i, f"{value:.0f}")
                elif kind == "waiting":
                    text(x + 0.5, y + i, f"{value:.0f}", color=SOFT)
                elif kind == "next":
                    box(x, y + i, _tint(delta, full, colors))
                    pair(x, y + i, value, delta)
            misses = [abs(c[2]) for c in row.values() if c[0] == "miss"]
            changes = [c[2] for c in row.values() if c[0] == "next" and c[2] is not None]
            if misses:
                text(mean_past + 0.6, y + i, f"{np.mean(misses):.1f}", fontsize=10.5)
            if changes:
                text(mean_next + 0.6, y + i, f"{np.mean(changes):+.1f}", fontsize=10.5)
        y += step
    text(0.05, height - 0.45, "Small number: past, the miss; coming, the change.  Red: too warm, or raised.  Blue: too cold, or lowered.  Teal: too wet, or raised.  Tan: too dry, "
         "or lowered.  Outlined: happening now.  ?: not known (yet).  ( ) = 1991-2020 normal.", ha="left", fontsize=9, color=SOFT)
    fig.savefig(out, dpi=140, facecolor="white")
    plt.close(fig)
