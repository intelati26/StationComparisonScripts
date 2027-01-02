#!/usr/bin/env python3
"""
plotter.py — Reads weather_archive.db and generates a two-panel comparison plot:
Top: Station temperatures + cascaded unified model line with shaded SD band.
Bottom: Ambient Sensor Error Analysis with error-relative SD uncertainty band
        anchored to 0°F, 3-hour rolling average, 6-hour horizontal mean
        segments with bias badges (including avg Ambient wind speed), and summary
        annotation.

Model cascade: URMA -> RTMA -> HRRR f00 -> HRRR f01-f05 (forecast)

A vertical "URMA Analysis Frontier" line marks the most recent URMA valid_time.
Everything to the right is provisional (RTMA/HRRR fallback data).

A vertical "Now" line marks the current time. Model data to the right of
Now is HRRR forecast for hours that haven't happened yet.

Legends are placed BELOW each respective axes to avoid overlapping data.

6-hour block badges include the average Ambient STATION wind speed (mph)
for that block period — using the actual anemometer readings from
station_obs, NOT the model wind_speed.

Daily bias & SD summary uses LOCAL MIDNIGHT (not UTC) as the cutoff for
each calendar day, matching sunrise/sunset timing.

Averages (the mean, the 6-hour blocks, the daily summary) use analysis hours
only: after the last URMA/RTMA hour the bias against HRRR is drawn, dotted,
but not counted, because a forecast cannot check a sensor.

Outages: nothing is filled in across more than 2 hours without station
readings, or 3 without model hours. The bias line breaks there.

Extremes: for each station (top panel) a marker is plotted at the max and
min of each local 8am-8am period; for the bias (bottom panel), at those of
the whole window. The rows above each panel give the values and UTC times.

Usage:
    python plotter.py                     # Default: 48 hours
    python plotter.py --days 60           # 60 days
    python plotter.py --hours 144         # Fine-grained: 144 hours
    python plotter.py --days 7 --stations <ambient id>,KSGF
    python plotter.py --no-model          # URMA/RTMA only -- skip HRRR blend & forecast
    python plotter.py --start-date 2026-06-01 --end-date 2026-07-01
"""

from station_ids import AMBIENT_ID
import os
import argparse
import sqlite3
from datetime import datetime, timezone, timedelta
import math
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.ticker as mticker
from astral import Observer
from astral.sun import sun, elevation
import re

def safe_filename(station):
    """Make a station ID safe for filenames on Windows and in URLs."""
    return re.sub(r'[<>:"/\\|?*\s]+', "_", station)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import os as _os
_script_dir = _os.path.dirname(_os.path.abspath(__file__))
_db_env = _os.environ.get("WEATHER_DB_PATH", "weather_archive.db")
DB_PATH = (_db_env if _os.path.isabs(_db_env)
           else _os.path.join(_script_dir, _db_env))

# Model tier hierarchy for cascade unification (higher = better)
MODEL_TIER = {
    "urma": 7,
    "rtma": 6,
    "hrrr_f00": 5, "hrrr_f01": 4, "hrrr_f02": 3,
    "hrrr_f03": 2, "hrrr_f04": 1, "hrrr_f05": 0, "hrrr_f06": -1,
}

# Try to get location from environment, default to Kansas City area
_lat_str = _os.environ.get("WEATHER_LAT")
_lon_str = _os.environ.get("WEATHER_LON")
DEFAULT_LAT = float(_lat_str) if _lat_str else 39
DEFAULT_LON = float(_lon_str) if _lon_str else -94
DEFAULT_TZ = "America/Chicago"


def get_tz(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        print(f"warning: timezone '{name}' unavailable, falling back to UTC")
        return timezone.utc


def get_astral_events(start_dt, end_dt, lat, lon):
    observer = Observer(latitude=lat, longitude=lon)
    events = []
    curr = start_dt.date() - timedelta(days=1)
    end_date = end_dt.date() + timedelta(days=1)
    while curr <= end_date:
        try:
            s = sun(observer, date=curr)
            if start_dt <= s["sunset"] <= end_dt:
                events.append((s["sunset"], "Sunset"))
            if start_dt <= s["sunrise"] <= end_dt:
                events.append((s["sunrise"], "Sunrise"))
        except Exception:
            pass
        curr += timedelta(days=1)
    return events


def get_sunrise_sunset_for_date(date_obj, lat, lon):
    observer = Observer(latitude=lat, longitude=lon)
    try:
        s = sun(observer, date=date_obj)
        return s["sunrise"], s["sunset"]
    except Exception:
        return None, None


def day_night_bounds(day_date, lat, lon):
    """(sunrise, sunset, next_sunrise) of the daylight that begins on UTC day `day_date`, as UTC datetimes (None, None, None when astral cannot say).
    Found by ORDER, not by trusting which date astral files a time under: it has put a place's sunset under its own date or under the next one,
    depending on the version and the longitude. So the events of the days around are collected and the first sunrise on or after the day's start is
    taken, then the first sunset after it, then the first sunrise after that."""
    rises, sets = [], []
    for off in (-1, 0, 1, 2):
        r, st = get_sunrise_sunset_for_date(day_date + timedelta(days=off), lat, lon)
        if r is not None and st is not None:
            rises.append(r)
            sets.append(st)
    if not rises:
        return None, None, None
    start = datetime(day_date.year, day_date.month, day_date.day, tzinfo=timezone.utc)
    sunrise = next((r for r in sorted(set(rises)) if r >= start), None)
    if sunrise is None:
        return None, None, None
    sunset = next((x for x in sorted(set(sets)) if x > sunrise), None)
    if sunset is None:
        return sunrise, None, None
    next_sunrise = next((r for r in sorted(set(rises)) if r > sunset), None)
    return sunrise, sunset, next_sunrise


def _haurwitz_from_elevation(elev_deg):
    """Raw (uncorrected) Haurwitz clear-sky GHI estimate (W/m^2) from
    solar elevation alone -- no turbidity/humidity/siting correction.
    Kept in sync with calibrate_clearsky.py's copy of this same formula
    (duplicated rather than shared so each script stays standalone --
    see that script's header)."""
    if elev_deg is None or elev_deg <= 0:
        return 0.0
    cos_z = math.cos(math.radians(90.0 - elev_deg))
    if cos_z <= 0:
        return 0.0
    return max(1098.0 * cos_z * math.exp(-0.057 / cos_z), 0.0)


def clear_sky_ghi(dt_utc, observer, calibration_points=None):
    """Clear-sky global horizontal irradiance estimate (W/m^2) for one
    moment. Starts from the raw Haurwitz formula, then applies an
    empirical, elevation-binned correction if calibration_points is
    given -- a sorted list of (elevation_mid_deg, factor) pairs, as
    loaded from the clearsky_calibration table (see
    calibrate_clearsky.py). Without calibration_points, this is just
    the uncorrected formula -- a reference curve to eyeball measured-
    vs-clear-sky cloudiness against, not a radiometric truth value."""
    try:
        elev_deg = elevation(observer, dt_utc)
    except Exception:
        return 0.0
    raw = _haurwitz_from_elevation(elev_deg)
    if not calibration_points or raw <= 0:
        return raw
    xs = [p[0] for p in calibration_points]
    ys = [p[1] for p in calibration_points]
    factor = float(np.interp(elev_deg, xs, ys))
    return raw * factor


def build_clear_sky_series(start_dt, end_dt, lat, lon, calibration_points=None,
                           step_minutes=30):
    """Hourly(ish)-resolution clear-sky reference curve across the plot
    window. Built on a coarse regular grid and later interpolated
    (method="time") onto whatever index the measured data uses, same
    pattern as the model-vs-station reindexing elsewhere in this file --
    calling astral's elevation() once per measured observation would be
    needlessly slow for minutely station data."""
    observer = Observer(latitude=lat, longitude=lon)
    idx = pd.date_range(start_dt, end_dt, freq=f"{step_minutes}min", tz="UTC")
    if len(idx) == 0:
        return pd.Series(dtype=float)
    values = [clear_sky_ghi(ts.to_pydatetime(), observer, calibration_points)
              for ts in idx]
    return pd.Series(values, index=idx)


def get_analysis_frontier(conn, lat, lon, model_name="urma", until=None):
    """Latest analysis valid time; `until` (a Timestamp) caps it, for a window that ended in the past."""
    cursor = conn.cursor()
    sql = """SELECT MAX(valid_time) FROM model_analysis
           WHERE model = ? AND ABS(latitude - ?) < 0.05 AND ABS(longitude - ?) < 0.05"""
    params = [model_name, lat, lon]
    if until is not None:
        sql += " AND valid_time <= ?"; params.append(until.isoformat())
    cursor.execute(sql, params)
    row = cursor.fetchone()
    if row and row[0]:
        return pd.to_datetime(row[0], utc=True)
    return None


def _unify_pivoted_column(pivoted):
    """Cascade-unify a single pivoted (index=valid_time, columns=model)
    DataFrame into one series, best-tier-wins per timestamp. Factored out
    of unify_model_cascade so the same logic can be reused for precip
    without a third copy-pasted copy."""
    if pivoted.empty:
        return pd.Series(dtype=float)
    available = [(MODEL_TIER.get(col, -99), col) for col in pivoted.columns
                if MODEL_TIER.get(col, -99) >= -10]
    available.sort(key=lambda x: -x[0])
    if not available:
        return pd.Series(dtype=float)
    combined = pd.Series(dtype=float)
    for _, model_name in available:
        combined = combined.combine_first(pivoted[model_name].dropna())
    combined = combined.sort_index()
    return combined[~combined.index.duplicated(keep="last")]


def unify_model_cascade(pivoted_models, pivoted_sd):
    return _unify_pivoted_column(pivoted_models), _unify_pivoted_column(pivoted_sd)


def print_sd_coverage_diagnostic(unified_sd, cutoff, plot_end, lat, lon):
    """Diagnostic for the 'is temp_sd real, and is it actually bigger at
    night' question. Reports what fraction of the plotted window has a
    real (non-NaN) temp_sd value, and -- for whatever real values exist --
    splits them into day/night buckets using the same sunrise/sunset
    logic as the daily bias summary, so this is an apples-to-apples check
    against the nt_sd/dt_sd numbers already printed there.
    """
    print("\n  --- temp_sd Coverage Diagnostic ---")
    if unified_sd.empty:
        print("  temp_sd: no data at all (column empty/missing) -- "
              "every band you've seen so far is the flat 1.5F fallback.")
        print("  ------------------------------------")
        return

    windowed = unified_sd[(unified_sd.index >= cutoff) & (unified_sd.index <= plot_end)]
    total = len(windowed)
    real = windowed.dropna()
    n_real = len(real)
    pct = (n_real / total * 100) if total else 0.0
    print(f"  Coverage: {n_real}/{total} timestamps have a real temp_sd "
          f"({pct:.1f}%) -- the rest were the 1.5F fallback.")

    if n_real == 0:
        print("  ------------------------------------")
        return

    day_vals, night_vals = [], []
    for ts, val in real.items():
        local_date = ts.date()
        sunrise, evening_sunset, _ = day_night_bounds(local_date, lat, lon)
        if sunrise is None or evening_sunset is None:
            continue
        if sunrise <= ts <= evening_sunset:
            day_vals.append(val)
        else:
            night_vals.append(val)

    if day_vals:
        print(f"  Daytime   real temp_sd: mean {sum(day_vals)/len(day_vals):.2f}F "
              f"over n={len(day_vals)}")
    else:
        print("  Daytime   real temp_sd: no real values in window")

    if night_vals:
        print(f"  Nighttime real temp_sd: mean {sum(night_vals)/len(night_vals):.2f}F "
              f"over n={len(night_vals)}")
    else:
        print("  Nighttime real temp_sd: no real values in window")

    if day_vals and night_vals:
        ratio = (sum(night_vals) / len(night_vals)) / (sum(day_vals) / len(day_vals))
        print(f"  Night/Day ratio: {ratio:.2f}x")
    print("  ------------------------------------")


def interpolate_short(series, max_gap):
    """Interpolate in time, but only between values at most `max_gap` apart.
    Plain interpolate() bridges any interior gap, so a day-long outage became a
    straight line that was then scored as if it had been measured."""
    filled = series.interpolate(method="time", limit_area="inside")
    known = pd.Series(series.index, index=series.index).where(series.notna())
    return filled.where((known.bfill() - known.ffill()) <= max_gap)


def at_location(df, lat, lon, tolerance=0.05):
    """Only the rows for the stored location nearest (lat, lon). The table is
    keyed by location too, so one that holds several would otherwise put
    another place's hours on this plot."""
    if df.empty:
        return df
    distance = (df["latitude"] - lat).abs() + (df["longitude"] - lon).abs()
    near = df.loc[distance.idxmin(), ["latitude", "longitude"]]
    keep = (((df["latitude"] - near["latitude"]).abs() < tolerance)
            & ((df["longitude"] - near["longitude"]).abs() < tolerance))
    if not keep.all():
        print(f"  Model rows for other locations left out: {int((~keep).sum())}")
    # nearest last, so that drop_duplicates(keep="last") prefers it
    return df[keep].assign(_d=distance[keep]).sort_values(["valid_time", "_d"], ascending=[True, False]).drop(columns="_d")


def compute_period_stats(error_series, period_start, period_end):
    mask = (error_series.index >= period_start) & (error_series.index < period_end)
    subset = error_series[mask]
    n = len(subset)
    if n < 2:
        if n == 1:
            bias_val = subset.iloc[0]
            sign = "+" if bias_val > 0 else ""
            return f"{sign}{bias_val:.2f}F", "  —", n
        return None, None, n
    bias_val = subset.mean()
    sd_val = subset.std()
    sign = "+" if bias_val > 0 else ""
    return f"{sign}{bias_val:.2f}F", f"{sd_val:.2f}F", n


def split_into_8am_periods(series, tz):
    """Split a series into local 8am-to-8am calendar periods. Returns a
    list of (period_start_date, sub_series) tuples in chronological order.

    Uses the standard 'shift back 8h, then take the local date' trick: a
    local timestamp of 08:00-23:59 shifts to that same calendar date, and
    00:00-07:59 shifts to the PREVIOUS date -- exactly matching a period
    that begins at that date's 8am and runs to the next date's 8am.
    """
    s = series.dropna()
    if s.empty:
        return []
    local_idx = s.index.tz_convert(tz)
    shifted = local_idx - pd.Timedelta(hours=8)
    period_key = shifted.date
    df = pd.DataFrame({"value": s.values, "period": period_key}, index=s.index)
    periods = [(period, group["value"]) for period, group in df.groupby("period")]
    periods.sort(key=lambda x: x[0])
    return periods


def compute_period_rows(rows, tz=None):
    """Compute the (label, series, color) rows add_extremes_header-style
    drawing would need, WITHOUT drawing anything -- used to get an exact
    row count before the figure's final size is known (see
    draw_extremes_header_fig for why this two-step split exists)."""
    if tz is not None:
        expanded = []
        for label, series, color in rows:
            for period_date, period_series in split_into_8am_periods(series, tz):
                if period_series.dropna().empty:
                    continue
                expanded.append(
                    (f"{label} {period_date.strftime('%m-%d')}:", period_series, color))
        return expanded
    return [(label, series, color) for label, series, color in rows
           if not series.dropna().empty]


def mark_extremes_on_graph(ax, rows):
    """Plot a plain marker dot at each row's max and min point, directly
    on the line graph -- same (label, series, color) rows already used
    for the above-graph header text, so the marker granularity always
    matches whatever the header shows (per-8am-period for ax1, overall
    for ax2). No text/labels here, just the dot: the header rows already
    say what the value is and when, this just shows where on the line it
    actually is. Deliberately no annotate()/text -- that's exactly what
    collided with 6h block badges before; a bare marker has no bounding
    box wide enough to meaningfully collide with anything.
    """
    for label, series, color in rows:
        s = series.dropna()
        if s.empty:
            continue
        max_val, max_ts = s.max(), s.idxmax()
        min_val, min_ts = s.min(), s.idxmin()
        for ts, val in ((max_ts, max_val), (min_ts, min_val)):
            ax.plot(ts, val, marker="o", markersize=6, color=color or "gray",
                    mec="black", mew=0.8, zorder=6, linestyle="none")


def draw_extremes_header_fig(fig, top_edge, rows, row_height_frac):
    """Draw pre-computed (label, series, color) rows via fig.text() at
    explicit FIGURE-fraction y positions starting just above `top_edge`
    (an axes' top edge in figure-fraction terms, read via
    ax.get_position() AFTER subplots_adjust has run).

    Deliberately fig.text()/figure-fraction, not ax.text()/ax.transAxes:
    transAxes coordinates are relative to the axes' CURRENT box, which
    changes size the moment subplots_adjust/set_size_inches runs --
    creating a circular dependency between "how much space do these rows
    need" (used to size the figure) and "how big is the box they're
    positioned relative to" (which depends on that same sizing). This
    bit first (rendered against the old default box size, then the
    figure got resized and the reserved space didn't match where the
    text actually ended up -- rows clipped off the top of the figure and
    collided with the title). Figure-fraction coordinates have no such
    loop: both the reserved space and the row positions are computed
    from the same already-known total figure height.
    """
    n = len(rows)
    for i, (label, series, color) in enumerate(rows):
        s = series.dropna()
        if s.empty:
            continue
        max_val, max_ts = s.max(), s.idxmax()
        min_val, min_ts = s.min(), s.idxmin()
        text = (f"{label}  Max {max_val:.1f}\u00b0F ({max_ts.strftime('%m-%d %H:%M')})"
               f"   |   Min {min_val:.1f}\u00b0F ({min_ts.strftime('%m-%d %H:%M')})")
        y = top_edge + row_height_frac * (n - i) - row_height_frac * 0.3
        fig.text(0.5, y, text, ha="center", va="bottom", fontsize=8,
                 fontweight="bold", color=color or "black")


def print_daily_extremes(series, tz, label_prefix="", unit="F"):
    """Console-only per-day max/min diagnostic (calendar days and times of `tz`).
    Used to plot these directly on the graph via annotate_daily_extremes,
    which collided with 6h block badges and other in-graph elements at
    wider date ranges -- the visual representation moved to
    add_extremes_header (period-level rows above each panel) instead, but
    the per-day console detail is still useful on its own, so it's kept
    here without the plotting/annotation code that's no longer used."""
    s = series.dropna()
    if s.empty:
        return
    s = s.tz_convert(tz)
    for day, group in s.groupby(s.index.date):
        if len(group) < 2:
            continue
        print(f"  {day} {label_prefix or 'series'}"
             f" Max {group.max():.1f}{unit} @ {group.idxmax().strftime('%H:%M %Z')}"
             f" | Min {group.min():.1f}{unit} @ {group.idxmin().strftime('%H:%M %Z')}")


def render_windrose(df, cutoff, end_time, out_path=None, ax=None, show_calm=False):
    """Render a wind rose (direction/speed frequency) for the given
    timeframe. df must have 'wind_speed' (mph) and 'wind_dir' (compass
    degrees, 0=N/90=E/etc.) columns already filtered to the window of
    interest.

    Two modes:
      - ax=None (default): creates its own standalone figure and saves
        it to out_path as an SVG. Returns the saved path (or None if
        there was nothing to plot).
      - ax=<a polar-projection Axes>: draws directly into that axes
        instead (for embedding as a section of a larger figure) and
        does NOT save/close anything itself -- the caller owns the
        figure's lifecycle. Returns the same ax (or None if there was
        nothing to plot, in which case a short explanatory message is
        left in the axes instead of an empty polar grid).

    By default, speeds below CALM_THRESHOLD_MPH are excluded from the
    directional bins -- a near-zero-speed reading's direction is
    essentially noise, and including it would blur every sector's
    frequency toward the calm-heavy hours instead of showing where the
    real wind actually came from. Calm is instead reported as a labeled
    circle at the plot's center (the IEM windrose convention), with the
    real bars pushed outward to start just past it; the radial % labels
    stay in terms of "% of observations" despite that offset. Pass
    show_calm=True to instead bin calm observations into their own
    low-speed wedge like the direction was trustworthy, with no center
    hole -- useful for visually matching tools that don't exclude calm,
    at the cost of that statistical caveat.
    """
    CALM_THRESHOLD_MPH = 2.0
    if show_calm:
        SPEED_BINS = [0, CALM_THRESHOLD_MPH, 5, 10, 15, 20, 25, np.inf]
        SPEED_LABELS = [f"<{CALM_THRESHOLD_MPH:g}", f"{CALM_THRESHOLD_MPH:g}-5",
                         "5-10", "10-15", "15-20", "20-25", "25+"]
        SPEED_COLORS = ["#f0f0f0", "#c6dbef", "#6baed6", "#2171b5",
                         "#f4a582", "#d6604d", "#67000d"]
    else:
        SPEED_BINS = [0, 5, 10, 15, 20, 25, np.inf]
        SPEED_LABELS = ["0-5", "5-10", "10-15", "15-20", "20-25", "25+"]
        SPEED_COLORS = ["#c6dbef", "#6baed6", "#2171b5", "#f4a582", "#d6604d", "#67000d"]
    N_SECTORS = 16
    SECTOR_WIDTH = 360.0 / N_SECTORS
    SECTOR_LABELS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
                      "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

    embedded = ax is not None
    standalone_fig = None

    def _empty(msg):
        print(f"  [windrose] {msg}")
        if embedded:
            ax.set_xticks([])
            ax.set_yticks([])
            ax.text(0.5, 0.5, msg, transform=ax.transAxes,
                    horizontalalignment="center", verticalalignment="center",
                    fontsize=9, wrap=True)
            return ax
        return None

    total_n = len(df)
    if total_n == 0:
        return _empty("No wind data in this timeframe.")

    calm_mask = df["wind_speed"] < CALM_THRESHOLD_MPH
    calm_pct = calm_mask.mean() * 100

    active = df.copy() if show_calm else df.loc[~calm_mask].copy()
    if active.empty:
        return _empty("All observations below the calm threshold -- nothing to plot.")

    # Some sources report direction on a 0-359 scale that can drift
    # slightly outside that range (e.g. a stray 360) -- normalize rather
    # than let a boundary value silently fall into the wrong sector.
    active["wind_dir"] = active["wind_dir"].astype(float) % 360
    active["sector"] = (((active["wind_dir"] + SECTOR_WIDTH / 2) // SECTOR_WIDTH)
                         % N_SECTORS).astype(int)
    active["speed_bin"] = pd.cut(active["wind_speed"], bins=SPEED_BINS,
                                  labels=SPEED_LABELS, right=False)

    freq = (active.groupby(["sector", "speed_bin"], observed=True).size()
                  .unstack(fill_value=0))
    freq = freq.reindex(index=range(N_SECTORS), fill_value=0)
    freq = freq.reindex(columns=SPEED_LABELS, fill_value=0)
    # Percent of ALL observations (calm included in the denominator), so
    # the bars honestly reflect "how often did wind blow from here at
    # this speed" out of the whole timeframe, not just the non-calm hours.
    freq_pct = freq / total_n * 100

    theta = np.deg2rad(np.arange(N_SECTORS) * SECTOR_WIDTH)

    if not embedded:
        standalone_fig = plt.figure(figsize=(7, 7))
        ax = standalone_fig.add_subplot(111, projection="polar")

    ax.set_theta_zero_location("N")
    ax.set_theta_direction(-1)

    # The center hole for "Calm" only applies when calm is excluded from
    # the bars (the default) -- with show_calm=True calm is already a
    # real wedge starting at r=0, so there's nothing left for a hole to
    # represent. Sized as a fraction of the tallest stacked bar rather
    # than a fixed percent so it stays proportionate whether this is a
    # calm week or a windy one.
    CALM_HOLE_FRAC = 0.22
    stack_max = freq_pct.sum(axis=1).max()
    stack_max = stack_max if stack_max > 0 else 1.0
    hole_r = 0.0 if show_calm else stack_max * CALM_HOLE_FRAC

    bottom = np.full(N_SECTORS, hole_r)
    bar_width = np.deg2rad(SECTOR_WIDTH * 0.9)
    for label, color in zip(SPEED_LABELS, SPEED_COLORS):
        vals = freq_pct[label].to_numpy()
        ax.bar(theta, vals, width=bar_width, bottom=bottom, color=color,
               edgecolor="white", linewidth=0.4, label=f"{label} mph")
        bottom += vals

    ax.set_xticks(theta)
    # Cardinal letter + exact degree on each tick, so the mapping between
    # a raw wind_dir value and its plotted position can be checked at a
    # glance against the actual data instead of trusting the compass
    # labels alone.
    tick_labels = [f"{label}\n{deg:g}°"
                   for label, deg in zip(SECTOR_LABELS, np.arange(N_SECTORS) * SECTOR_WIDTH)]
    ax.set_xticklabels(tick_labels, fontsize=8 if not embedded else 7)
    max_r = bottom.max() if bottom.max() > hole_r else hole_r + 1.0
    plot_ceiling = max_r * 1.15
    ax.set_ylim(0, plot_ceiling)

    # Radial ticks need to read as "% of observations" even though the
    # bars are physically pushed outward by hole_r to clear the calm
    # circle -- so tick POSITIONS are hole_r + n, but the LABELS are just
    # "n%", since the offset is a drawing choice, not part of the scale.
    # MaxNLocator picks the same kind of "nice" step (1/2/5/10...) it
    # would for a normal axis, just computed over the un-offset span so
    # it doesn't end up choosing steps based on where the hole happens to
    # push the numbers.
    span = plot_ceiling - hole_r
    raw_ticks = [t for t in mticker.MaxNLocator(nbins=5, steps=[1, 2, 5, 10]).tick_values(0, span)
                 if 0 <= t <= span]
    ax.set_yticks([hole_r + t for t in raw_ticks])
    ax.set_yticklabels([f"{t:.1f}%" for t in raw_ticks])
    ax.tick_params(axis="y", labelsize=8 if not embedded else 7)

    if not show_calm:
        # Drawn last so it sits on top of the innermost bar segments'
        # edges -- the "0.0%" gridline at r=hole_r already forms the
        # circle's boundary (it's just the first radial tick), this only
        # adds the label inside it.
        ax.text(0, 0, f"Calm\n{calm_pct:.1f}%", ha="center", va="center",
                fontsize=9 if not embedded else 8, fontweight="bold", zorder=5)

    calm_note = (f"Calm (<{CALM_THRESHOLD_MPH:.0f}mph, binned): {calm_pct:.1f}%" if show_calm
                 else f"Calm (<{CALM_THRESHOLD_MPH:.0f}mph, excluded, see center): {calm_pct:.1f}%")
    title = (f"Ambient Wind Rose  |  {cutoff.strftime('%Y-%m-%d %H:%M')} -> "
             f"{end_time.strftime('%Y-%m-%d %H:%M')} UTC\n"
             f"n={total_n}  |  {calm_note}")
    ax.set_title(title, fontsize=11 if not embedded else 9.5, pad=24 if not embedded else 18)
    ax.legend(loc="upper left", bbox_to_anchor=(1.05, 1.08),
              fontsize=8 if not embedded else 7,
              title="Speed (mph)", frameon=True)

    if embedded:
        return ax

    standalone_fig.savefig(out_path, format="svg", bbox_inches="tight")
    plt.close(standalone_fig)
    print(f"  [windrose] Saved to {out_path}")
    return out_path


def draw_cloudiness_panel(fig, ax, solar_df, sky_df, unified_cloud_cover,
                          cutoff, plot_end, lat, lon,
                          solar_col, sky_col, date_fmt, major_loc, minor_loc,
                          calibration_points=None):
    """Solar radiation (Ambient) vs. a coarse clear-sky reference curve,
    as a same-width panel stacked under the temperature/bias graphs.
    Reference curve is a rough Haurwitz estimate (see clear_sky_ghi) --
    good for eyeballing cloudy dips against a sunny baseline, not a
    calibrated radiometric comparison. solar_df/sky_df are pre-loaded
    (conn is already closed by the time this runs -- see the load site)."""

    if solar_df.empty:
        print("  [cloudiness] No solar radiation rows in this window -- "
              "skipping panel.")
        return False

    solar_series = solar_df.set_index("timestamp")["solar"]
    # Window may be narrower than what was loaded (plot_end can differ
    # slightly from the now_utc upper bound used at load time).
    solar_series = solar_series[(solar_series.index >= cutoff) & (solar_series.index <= plot_end)]
    if solar_series.empty:
        print("  [cloudiness] No solar radiation rows in this window -- "
              "skipping panel.")
        return False

    clear_sky = build_clear_sky_series(cutoff, plot_end, lat, lon, calibration_points)

    # Same reindex-then-interpolate(method="time") pattern used for the
    # model bias band above -- an exact-match reindex of the coarse
    # clear-sky grid onto the (much denser) measured index would return
    # near-total NaN.
    union_idx = solar_series.index.union(clear_sky.index)
    clear_sky_aligned = clear_sky.reindex(union_idx).sort_index()
    clear_sky_aligned = clear_sky_aligned.interpolate(method="time", limit_area="inside")
    clear_sky_aligned = clear_sky_aligned.reindex(solar_series.index)

    clear_sky_label = ("Clear-Sky Estimate (Haurwitz, calibrated)" if calibration_points
                       else "Clear-Sky Estimate (Haurwitz, uncalibrated)")
    ax.plot(clear_sky.index, clear_sky.values, color="goldenrod", linestyle="--",
           linewidth=1.1, label=clear_sky_label, zorder=2)
    ax.plot(solar_series.index, solar_series.values, color="darkorange",
           linewidth=1.3, label=f"Measured Solar Radiation ({solar_col})", zorder=3)
    # Shade the gap where measured falls short of the clear-sky curve --
    # a quick visual stand-in for "cloudier than clear-sky at that hour".
    ax.fill_between(solar_series.index, solar_series.values,
                    clear_sky_aligned.values, where=(clear_sky_aligned.values > solar_series.values),
                    color="dimgray", alpha=0.25, interpolate=True,
                    label="Below Clear-Sky (cloudier)", zorder=2)

    # --- MODEL CLOUD COVER (URMA->RTMA->HRRR cascade, same as ax1) ---
    # Independent of the solar-geometry-derived comparison above -- this
    # is the model's own TCDC (total cloud cover) field, already cascaded
    # by unify_model_cascade the same way temp/precip are.
    ax_cc = None
    if unified_cloud_cover is not None and not unified_cloud_cover.empty:
        cc = unified_cloud_cover[(unified_cloud_cover.index >= cutoff)
                                  & (unified_cloud_cover.index <= plot_end)]
        if not cc.empty:
            ax_cc = ax.twinx()
            ax_cc.plot(cc.index, cc.values, color="slategray", linewidth=1.3,
                      linestyle="-.", label="Model Cloud Cover (URMA->RTMA->HRRR)",
                      zorder=3)
            ax_cc.set_ylabel("Model Cloud Cover (%)", fontsize=10, color="slategray")
            ax_cc.set_ylim(0, 100)
            ax_cc.tick_params(axis="y", colors="slategray")

    # --- NIGHT SHADING (elevation <= 0 via sunrise/sunset) ---
    day = cutoff.date()
    end_date = plot_end.date()
    while day <= end_date:
        sunrise, sunset = get_sunrise_sunset_for_date(day, lat, lon)
        prev_sunrise, prev_sunset = get_sunrise_sunset_for_date(day - timedelta(days=1), lat, lon)
        if prev_sunset is not None and sunrise is not None:
            ax.axvspan(max(prev_sunset, cutoff), min(sunrise, plot_end),
                      color="navy", alpha=0.05, zorder=0)
        day += timedelta(days=1)

    # --- SKY COVER TICKS (METAR, if a usable column was found) ---
    if sky_col and not sky_df.empty:
        sky_df = sky_df[(sky_df["timestamp"] >= cutoff) & (sky_df["timestamp"] <= plot_end)]
        if not sky_df.empty:
            y_top = ax.get_ylim()[1]
            for _, row in sky_df.iterrows():
                # Hang DOWN from the top edge (va="top") rather than
                # growing upward past it -- growing upward collided with
                # the panel title, which sits just above the axes.
                ax.annotate(str(row["sky"]), xy=(row["timestamp"], y_top),
                           xytext=(0, -2), textcoords="offset points",
                           rotation=90, fontsize=6, ha="center", va="top",
                           color="dimgray", zorder=4)
            print(f"  [cloudiness] {len(sky_df)} sky-cover ticks plotted "
                  f"({sky_col}, KSGF/KBBG).")

    ax.set_ylabel("Solar Radiation (W/m^2)", fontsize=10)
    ax.set_xlim(cutoff, plot_end)
    ax.xaxis.set_major_formatter(mdates.DateFormatter(date_fmt))
    ax.xaxis.set_major_locator(major_loc)
    ax.xaxis.set_minor_locator(minor_loc)
    ax.set_xlabel("Time (UTC)", fontsize=10)

    # Combine legend handles from both axes -- ax.legend() alone would
    # miss the cloud_cover line, which lives on the twinned ax_cc.
    handles, labels = ax.get_legend_handles_labels()
    if ax_cc is not None:
        cc_handles, cc_labels = ax_cc.get_legend_handles_labels()
        handles += cc_handles
        labels += cc_labels
    ax.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, -0.32),
             ncol=2, frameon=True, facecolor="white", framealpha=0.9, fontsize=8)
    ax.set_title("Cloudiness: Ambient Solar Radiation vs. Clear-Sky Estimate "
                 "& Model Cloud Cover", fontsize=10)
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Generate weather station comparison and bias analysis plots."
    )
    parser.add_argument("--days", type=float, default=None,
                        help="Lookback window in DAYS. Overrides --hours.")
    parser.add_argument("--hours", type=float, default=48.0,
                        help="Lookback window in hours (default: 48).")
    parser.add_argument("--start-date", type=str, default=None,
                        help="Start date (inclusive). Flexible parsing.")
    parser.add_argument("--end-date", type=str, default=None,
                        help="End date (inclusive). Defaults to now.")
    parser.add_argument("--lat", type=float, default=DEFAULT_LAT,
                        help="Latitude for astral solar calculations")
    parser.add_argument("--lon", type=float, default=DEFAULT_LON,
                        help="Longitude for astral solar calculations")
    parser.add_argument("--stations", type=str, default=None,
                        help="Comma-separated station IDs to plot (default: all in DB).")
    parser.add_argument("--no-model", action="store_true",
                        help="Skip the HRRR blend and forecast tail on the top "
                             "panel; URMA/RTMA (observation analysis) still plots")
    parser.add_argument("--no-cloudiness", action="store_true",
                        help=("Skip the solar-radiation-vs-clear-sky cloudiness "
                              "panel added below the main two panels. On by "
                              "default whenever station_obs has a populated "
                              "solar radiation column for Ambient in the plotted "
                              "window."))
    parser.add_argument("--windrose", action="store_true",
                        help=("Also render a wind rose (direction vs speed "
                              "frequency) for Ambient station data over the "
                              "SAME timeframe as the main plot (cutoff -> "
                              "now), added as its own section below the "
                              "main two panels in the SAME output file. "
                              "The line-graph panels stay the same size; "
                              "the figure just gets taller."))
    parser.add_argument("--windrose-show-calm", action="store_true",
                        help=("Bin calm (<2mph) observations into the rose as "
                              "their own low-speed wedge instead of excluding "
                              "them and reporting calm as a title percentage. "
                              "Matches tools that don't exclude calm from the "
                              "directional bins; no effect without --windrose."))
    parser.add_argument("--tz", default=DEFAULT_TZ,
                        help=f"IANA zone for the local days and 8am-8am periods "
                             f"(default: {DEFAULT_TZ})")
    args = parser.parse_args()
    tz = get_tz(args.tz)

    now_utc = pd.Timestamp.now(tz="UTC")
    FORECAST_EXT_HOURS = 7
    # This buffer only exists to give the HRRR forecast tail somewhere to
    # render (lead-in on the left, forecast room on the right). --no-model
    # drops HRRR entirely -- URMA/RTMA (pure observation) are drawn
    # separately and need neither a lead-in nor forward room, since they're
    # just plotted straight within [cutoff, plot_end] -- so with --no-model
    # this buffer has nothing left to serve on either end.
    model_lead_hours = 0.0 if args.no_model else FORECAST_EXT_HOURS

    historical = False
    if args.start_date:
        start_time = pd.to_datetime(args.start_date, utc=True)
        end_time = pd.to_datetime(args.end_date, utc=True) if args.end_date else now_utc
        if end_time > now_utc:
            end_time = now_utc
        # A window that ended in the past: treat its end as "now", so the
        # 14-day limit, the frontier ages, the future/forecast logic and the
        # per-day cut-offs all measure from the window, not from today.
        historical = end_time < now_utc
        if historical:
            now_utc = end_time
        lookback_hours = (now_utc - start_time).total_seconds() / 3600
        print(f"Date range: {start_time.strftime('%Y-%m-%d %H:%M')} -> "
              f"{end_time.strftime('%Y-%m-%d %H:%M')} UTC")
    elif args.days is not None:
        lookback_hours = args.days * 24.0
        end_time = now_utc
        start_time = now_utc - timedelta(hours=lookback_hours + model_lead_hours)
        print(f"Lookback: {args.days} days ({lookback_hours:.0f} hours)")
    else:
        lookback_hours = args.hours
        end_time = now_utc
        start_time = now_utc - timedelta(hours=lookback_hours + model_lead_hours)
        print(f"Lookback: {lookback_hours:.0f} hours ({lookback_hours/24:.1f} days)")

    cutoff = start_time

    # The windrose deliberately shares this SAME cutoff with the station
    # observations plotted on the top panel, rather than computing its
    # own tightened window -- so "what wind directions actually occurred"
    # always matches "what temperature/humidity data is shown" for the
    # exact same stretch of time, instead of two subtly different date
    # ranges that happen to both say "Ambient" on the same page. This does
    # mean an explicit --hours N won't produce an exactly-N-hour windrose
    # (cutoff includes the +FORECAST_EXT_HOURS lead-in used by the model
    # cascade on the line graph) -- that's the accepted tradeoff for
    # consistency over precision here.

    # plotter.py is a short-range diagnostic tool -- hourly bias tracking,
    # 6h block summaries, per-day Full/Day/Night breakdown -- not a
    # calendar/monthly view. Trying to render a multi-month span here is
    # what caused a MAXTICKS locator crash and an unbounded summary-box
    # height in earlier runs. Rather than just making long ranges not
    # crash, redirect to the tool actually built for that: bymonth.py (or
    # bymonth_viz.py for the compact calendar-with-charts version).
    MAX_PLOTTER_DAYS = 14
    requested_days = lookback_hours / 24.0
    if requested_days > MAX_PLOTTER_DAYS:
        print(f"\nRequested range is {requested_days:.0f} days, but "
             f"plotter.py tops out at {MAX_PLOTTER_DAYS} days -- it's a "
             f"short-range diagnostic tool (hourly bias tracking, 6h "
             f"block summaries), not built for month-plus spans.")
        print(f"\nFor a {requested_days:.0f}-day view, use bymonth.py "
             f"instead:")
        print(f"  python bymonth.py YYYY-MM                 "
             f"# one calendar month, text/HTML matrix")
        print(f"  python bymonth_viz.py --station <ID> "
             f"--year YYYY --month MM   # compact calendar with charts")
        print(f"\n(Or pass --days {MAX_PLOTTER_DAYS} or less to stay "
             f"within plotter.py's range.)")
        return

    station_filter = None
    if args.stations:
        station_filter = [s.strip().upper() for s in args.stations.split(",")]
        print(f"Station filter: {station_filter}")

    if not os.path.exists(DB_PATH):
        print(f"Database {DB_PATH} not found. Run collector.py first.")
        return

    conn = sqlite3.connect(DB_PATH)
    cutoff_iso = cutoff.isoformat()

    # --- LOAD STATION DATA ---
    # NOTE: filtered by timestamp >= cutoff at the SQL level. Without this,
    # every run loads the ENTIRE station_obs table into memory regardless
    # of --hours/--days, which doesn't scale once IEM full-history backfills
    # make this table much larger than just the requested plot window.
    if station_filter:
        placeholders = ",".join("?" for _ in station_filter)
        query = (f"SELECT station, timestamp, temperature "
                 f"FROM station_obs WHERE station IN ({placeholders}) "
                 f"AND timestamp >= ? ORDER BY timestamp")
        df_stations = pd.read_sql(query, conn,
                                   params=station_filter + [cutoff_iso],
                                   parse_dates=["timestamp"])
    else:
        df_stations = pd.read_sql(
            "SELECT station, timestamp, temperature FROM station_obs "
            "WHERE timestamp >= ? ORDER BY timestamp",
            conn, params=[cutoff_iso], parse_dates=["timestamp"])

    if not df_stations.empty:
        df_stations["timestamp"] = pd.to_datetime(df_stations["timestamp"], utc=True)
        pivoted_stations = df_stations.pivot(index="timestamp", columns="station", values="temperature")
    else:
        pivoted_stations = pd.DataFrame()

    # --- LOAD PER-STATION HOURLY RAINFALL ---
    # Two genuinely different data sources need genuinely different
    # handling here, not one query for both:
    #
    #   - Ambient stations: rain_hourly ("hourlyrainin") is a
    #     RATE (in/hr at that instant), NOT a period-accumulated total --
    #     confirmed by bymonth_viz.py's hourly_precipitation(), which
    #     deliberately never uses rain_hourly at all and instead derives
    #     true hourly rain from the DELTA of rain_daily (a running
    #     counter that resets at local midnight) within each clock hour.
    #     Plotting rain_hourly directly, even just one reading per hour,
    #     can badly overstate actual rainfall (a brief heavy burst's
    #     instantaneous rate isn't what fell over the whole hour).
    #
    #   - ASOS stations (KSGF/KBBG): rain_hourly (p01i) genuinely IS a
    #     trailing-60-minute accumulated total, but routine+SPECI reports
    #     can put several overlapping-window readings in the same clock
    #     hour during active rain -- confirmed against real data. Fixed
    #     separately by keeping just the last report per hour.
    #
    # Distinguished by whether rain_daily has any real data for that
    # station in this window, not by hardcoding "Ambient" by name -- if a
    # future station source also reports via a Ambient-style running
    # counter, this picks up the correct method automatically.
    station_rain_series = {}  # {station: pd.Series}
    if not pivoted_stations.empty:
        stations_to_load = list(pivoted_stations.columns)
        placeholders = ",".join("?" for _ in stations_to_load)
        rain_query = (
            f"SELECT station, timestamp, rain_hourly, rain_daily FROM station_obs "
            f"WHERE station IN ({placeholders}) "
            f"AND (rain_hourly IS NOT NULL OR rain_daily IS NOT NULL) "
            f"AND timestamp >= ? ORDER BY timestamp")
        rain_df = pd.read_sql(rain_query, conn,
                              params=stations_to_load + [cutoff_iso],
                              parse_dates=["timestamp"])
        if not rain_df.empty:
            rain_df["timestamp"] = pd.to_datetime(rain_df["timestamp"], utc=True)
            rain_df = rain_df.sort_values("timestamp")
            rain_df = rain_df[~rain_df[["timestamp", "station"]].duplicated(keep="last")]
            rain_df["hour_bucket"] = rain_df["timestamp"].dt.floor("h")

            for st, grp in rain_df.groupby("station"):
                uses_running_counter = grp["rain_daily"].notna().any()

                if uses_running_counter:
                    # Ambient-style: delta of rain_daily's first vs last
                    # reading within each hour bucket. max(0, ...) guards
                    # the local-midnight reset boundary the same way
                    # bymonth_viz.py's identical logic already does --
                    # accepted existing tradeoff, not a new gap introduced
                    # here (an hour spanning the reset can understate
                    # slightly; not attempting a harder fix than what's
                    # already established elsewhere in this codebase).
                    daily = grp.dropna(subset=["rain_daily"]).sort_values("timestamp")
                    hourly_vals = {}
                    for hour, hgrp in daily.groupby("hour_bucket"):
                        delta = max(0.0, hgrp["rain_daily"].iloc[-1] - hgrp["rain_daily"].iloc[0])
                        hourly_vals[hgrp["timestamp"].iloc[-1]] = delta
                    if hourly_vals:
                        station_rain_series[st] = pd.Series(hourly_vals).sort_index()
                        print(f"  {st} station rain (derived from rain_daily "
                             f"delta, Ambient-style): "
                             f"{len(station_rain_series[st])} hour(s) loaded")
                else:
                    # ASOS-style: rain_hourly IS a real period total;
                    # collapse same-hour routine+SPECI overlap to the
                    # last (most recent) report per clock hour.
                    hourly = grp.dropna(subset=["rain_hourly"])
                    if hourly.empty:
                        continue
                    before_n = len(hourly)
                    hourly = hourly.groupby("hour_bucket", as_index=False).last()
                    deduped_n = before_n - len(hourly)
                    if deduped_n:
                        print(f"  (collapsed {deduped_n} overlapping same-hour "
                             f"rain report(s) for {st} -- ASOS routine+SPECI "
                             f"reports share overlapping 60-min precip windows)")
                    station_rain_series[st] = hourly.set_index("timestamp")["rain_hourly"]
                    print(f"  {st} station rain_hourly: "
                         f"{len(station_rain_series[st])} points loaded")

    # --- SELECT WIND SPEED+DIRECTION COLUMNS (schema-introspected, shared) ---
    # Done once, unconditionally, so every wind figure on this plot --
    # the 6h block badges AND the windrose -- reads from the SAME
    # physical quantity. station_obs commonly has raw instantaneous
    # wind_speed/wind_dir alongside 2-minute and 10-minute averaged
    # versions (and a separate, NOT interchangeable, gust direction) --
    # picking different columns for different parts of the plot would
    # have the badges quoting a gustier/noisier number than the rose's
    # own direction distribution implies, which reads as inconsistent
    # even though both would be individually "correct" in isolation.
    #
    # Existence in the schema isn't enough to pick a pair -- confirmed
    # against a real DB where wind_dir_avg10m was fully populated but
    # wind_speed_avg10m was 100% NULL (same class of bug as the earlier
    # temp_sd issue: a column that exists but was never actually written
    # for this station). Each candidate pair's ACTUAL non-null counts in
    # the plotted window are checked before committing to it.
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(station_obs)")
    existing_cols = {row[1].lower(): row[1] for row in cursor.fetchall()}
    PAIR_PRIORITY = [
        ("wind_speed_avg10m", "wind_dir_avg10m"),
        ("wind_speed_avg2m", "wind_dir_avg2m"),
        ("wind_speed", "wind_dir"),
        ("wind_speed", "winddir"),
        ("windspeed", "winddir"),
        ("wind_speed", "wind_direction"),
    ]
    wind_speed_col = None
    wind_dir_col = None
    for speed_cand, dir_cand in PAIR_PRIORITY:
        if speed_cand not in existing_cols or dir_cand not in existing_cols:
            continue
        speed_real, dir_real = existing_cols[speed_cand], existing_cols[dir_cand]
        pop_check = cursor.execute(
            f"SELECT COUNT({speed_real}), COUNT({dir_real}) FROM station_obs "
            f"WHERE station = '{AMBIENT_ID}' AND timestamp >= ?", [cutoff_iso]
        ).fetchone()
        speed_n, dir_n = pop_check
        if speed_n > 0 and dir_n > 0:
            wind_speed_col, wind_dir_col = speed_real, dir_real
            break
        else:
            print(f"  [wind] Skipping {speed_real}+{dir_real}: only "
                  f"{speed_n}/{dir_n} non-null in this window (both must "
                  f"be > 0).")
    if wind_speed_col is None and "wind_speed" in existing_cols:
        # No direction-paired column has real data in this window, but
        # raw wind_speed alone might still -- keep it for the badges
        # even though the windrose (which needs direction too) won't
        # have anything to draw from.
        speed_real = existing_cols["wind_speed"]
        speed_n = cursor.execute(
            f"SELECT COUNT({speed_real}) FROM station_obs "
            f"WHERE station = '{AMBIENT_ID}' AND timestamp >= ?", [cutoff_iso]
        ).fetchone()[0]
        if speed_n > 0:
            wind_speed_col = speed_real

    if wind_speed_col:
        pairing_note = f" (paired with {wind_dir_col} for --windrose)" if wind_dir_col else ""
        print(f"  Wind speed source: {wind_speed_col}{pairing_note}")
    else:
        print(f"  No wind_speed-like column found in station_obs. "
              f"Available columns: {sorted(existing_cols.values())}")

    # --- SELECT SOLAR RADIATION COLUMN (schema-introspected, cloudiness panel) ---
    # Same existence-isn't-enough caveat as the wind columns above: check
    # actual non-null population in the plotted window, not just presence
    # in the schema. Ambient is the only station with a light sensor.
    SOLAR_COL_PRIORITY = [
        "solar_radiation", "solarradiation", "solar_rad", "solar",
    ]
    solar_col = None
    for cand in SOLAR_COL_PRIORITY:
        if cand not in existing_cols:
            continue
        real = existing_cols[cand]
        n = cursor.execute(
            f"SELECT COUNT({real}) FROM station_obs "
            f"WHERE station = '{AMBIENT_ID}' AND timestamp >= ?", [cutoff_iso]
        ).fetchone()[0]
        if n > 0:
            solar_col = real
            break
        else:
            print(f"  [cloudiness] Skipping {real}: 0 non-null in this window.")
    if solar_col is None:
        # Broader fallback: anything with "solar" or "radiation" in the
        # name that PRIORITY missed.
        for lower_name, real in existing_cols.items():
            if "solar" in lower_name or "radiation" in lower_name:
                n = cursor.execute(
                    f"SELECT COUNT({real}) FROM station_obs "
                    f"WHERE station = '{AMBIENT_ID}' AND timestamp >= ?", [cutoff_iso]
                ).fetchone()[0]
                if n > 0:
                    solar_col = real
                    break
    if solar_col:
        print(f"  Solar radiation source: {solar_col} (Ambient)")
    else:
        print(f"  [cloudiness] No populated solar-radiation-like column "
              f"found for Ambient in this window. Cloudiness panel will be "
              f"skipped. Available columns: {sorted(existing_cols.values())}")

    # --- SELECT SKY-COVER COLUMN, IF ANY (schema-introspected, cloudiness panel) ---
    # METAR-style sky condition is categorical (station text, not
    # station_obs-wide numeric), so this is a soft best-effort match --
    # if nothing matches, the panel just skips the overlay rather than
    # failing the whole plot.
    SKY_COL_HINTS = ("sky", "cloud", "ceiling", "metar")
    sky_col = None
    for lower_name, real in existing_cols.items():
        if any(hint in lower_name for hint in SKY_COL_HINTS):
            n = cursor.execute(
                f"SELECT COUNT({real}) FROM station_obs "
                f"WHERE station IN ('KSGF', 'KBBG') AND timestamp >= ?",
                [cutoff_iso]
            ).fetchone()[0]
            if n > 0:
                sky_col = real
                break
    if sky_col:
        sample_vals = [r[0] for r in cursor.execute(
            f"SELECT DISTINCT {sky_col} FROM station_obs "
            f"WHERE station IN ('KSGF', 'KBBG') AND {sky_col} IS NOT NULL "
            f"AND timestamp >= ? LIMIT 5", [cutoff_iso]
        ).fetchall()]
        print(f"  Sky cover source: {sky_col} (KSGF/KBBG); sample values: {sample_vals}")
    else:
        print(f"  [cloudiness] No populated sky-cover-like column found "
              f"for KSGF/KBBG. Sky-cover ticks will be skipped on the "
              f"cloudiness panel (solar-vs-clear-sky still plots if "
              f"available).")

    # --- LOAD Ambient STATION WIND SPEED (6h block badges) ---
    station_wind_series = pd.Series(dtype=float)
    if not df_stations.empty and wind_speed_col:
        wind_query = (f"SELECT timestamp, {wind_speed_col} AS wind_speed FROM station_obs "
                     f"WHERE station = '{AMBIENT_ID}' AND {wind_speed_col} IS NOT NULL "
                     f"AND timestamp >= ? ORDER BY timestamp")
        wind_df = pd.read_sql(wind_query, conn, params=[cutoff_iso],
                              parse_dates=["timestamp"])
        if not wind_df.empty:
            wind_df["timestamp"] = pd.to_datetime(wind_df["timestamp"], utc=True)
            wind_df = wind_df.sort_values("timestamp")
            wind_df = wind_df[~wind_df["timestamp"].duplicated(keep="last")]
            station_wind_series = wind_df.set_index("timestamp")["wind_speed"]
            print(f"  Ambient station wind_speed ({wind_speed_col}): "
                  f"{len(station_wind_series)} points loaded")

    # --- LOAD Ambient WIND SPEED+DIRECTION FOR --windrose ---
    windrose_df = pd.DataFrame()
    if args.windrose:
        if wind_dir_col is None:
            print(f"  [windrose] No matched wind speed+direction column pair "
                  f"found in station_obs (checked "
                  f"{', '.join(f'{s}+{d}' for s, d in PAIR_PRIORITY)}). "
                  f"Available columns: {sorted(existing_cols.values())}. "
                  f"Skipping --windrose.")
        else:
            windrose_query = (
                f"SELECT timestamp, {wind_speed_col} AS wind_speed, "
                f"{wind_dir_col} AS wind_dir FROM station_obs "
                f"WHERE station = '{AMBIENT_ID}' AND {wind_speed_col} IS NOT NULL "
                f"AND {wind_dir_col} IS NOT NULL "
                f"AND timestamp >= ? AND timestamp <= ? ORDER BY timestamp")
            windrose_df = pd.read_sql(
                windrose_query, conn, params=[cutoff_iso, now_utc.isoformat()],
                parse_dates=["timestamp"])
            if not windrose_df.empty:
                windrose_df["timestamp"] = pd.to_datetime(windrose_df["timestamp"], utc=True)
                windrose_df = windrose_df.sort_values("timestamp")
                windrose_df = windrose_df[~windrose_df["timestamp"].duplicated(keep="last")]
                print(f"  [windrose] Ambient {wind_speed_col}+{wind_dir_col}: "
                      f"{len(windrose_df)} points loaded ({cutoff.strftime('%Y-%m-%d %H:%M')} "
                      f"-> {now_utc.strftime('%Y-%m-%d %H:%M')} UTC)")
            else:
                print(f"  [windrose] No overlapping {wind_speed_col}+{wind_dir_col} "
                      f"rows in this timeframe. Skipping --windrose plot.")

    # --- LOAD SOLAR RADIATION + SKY COVER FOR CLOUDINESS PANEL ---
    # Queried here (conn still open) rather than inside the drawing
    # function -- conn.close() below runs well before the figure/layout
    # code that calls draw_cloudiness_panel, same reason windrose_df is
    # already a DataFrame by the time it's drawn.
    solar_df = pd.DataFrame()
    if not args.no_cloudiness and solar_col:
        solar_df = pd.read_sql(
            f"SELECT timestamp, {solar_col} AS solar FROM station_obs "
            f"WHERE station = '{AMBIENT_ID}' AND {solar_col} IS NOT NULL "
            f"AND timestamp >= ? AND timestamp <= ? ORDER BY timestamp",
            conn, params=[cutoff_iso, now_utc.isoformat()], parse_dates=["timestamp"])
        if not solar_df.empty:
            solar_df["timestamp"] = pd.to_datetime(solar_df["timestamp"], utc=True)
            solar_df = solar_df.sort_values("timestamp")
            solar_df = solar_df[~solar_df["timestamp"].duplicated(keep="last")]

    # Empirical, elevation-binned clear-sky correction for Ambient, if
    # calibrate_clearsky.py has been run (see that script). Absent/empty
    # table just means clear_sky_ghi() falls back to raw Haurwitz.
    calibration_points = []
    if not args.no_cloudiness and solar_col:
        try:
            cal_rows = cursor.execute(
                "SELECT elevation_bin_low, elevation_bin_high, correction_factor "
                f"FROM clearsky_calibration WHERE station = '{AMBIENT_ID}' "
                "ORDER BY elevation_bin_low"
            ).fetchall()
        except sqlite3.OperationalError:          # a database that has never had calibrate_clearsky.py / init_db run: same as an empty table
            cal_rows = []
        calibration_points = [((lo + hi) / 2.0, factor) for lo, hi, factor in cal_rows]
        if calibration_points:
            print(f"  [cloudiness] Using {len(calibration_points)} empirical "
                  f"calibration bins for the clear-sky curve (Ambient).")
        else:
            print(f"  [cloudiness] No clearsky_calibration rows for Ambient -- "
                  f"clear-sky curve uses raw Haurwitz. Run "
                  f"calibrate_clearsky.py to improve this.")

    sky_df = pd.DataFrame()
    if not args.no_cloudiness and sky_col:
        sky_df = pd.read_sql(
            f"SELECT timestamp, station, {sky_col} AS sky FROM station_obs "
            f"WHERE station IN ('KSGF', 'KBBG') AND {sky_col} IS NOT NULL "
            f"AND timestamp >= ? AND timestamp <= ? ORDER BY timestamp",
            conn, params=[cutoff_iso, now_utc.isoformat()], parse_dates=["timestamp"])
        if not sky_df.empty:
            sky_df["timestamp"] = pd.to_datetime(sky_df["timestamp"], utc=True)

    # --- LOAD MODEL DATA ---
    # No upper bound here (deliberately) -- future HRRR forecast rows past
    # "now" are wanted for the forecast-extension display, only the lower
    # bound trims years of backfilled history we're not plotting.
    df_model = pd.read_sql(
        "SELECT model, valid_time, latitude, longitude, temp_f, temp_sd, precip, cloud_cover "
        "FROM model_analysis WHERE valid_time >= ? ORDER BY valid_time",
        conn, params=[cutoff_iso], parse_dates=["valid_time"])
    df_model = at_location(df_model, args.lat, args.lon)

    # Cold-pool rows (written by hyperlocal/forecast_to_db.py and adjusted_to_db.py): say what was found, so an empty plot is explained.
    cp_kinds = (("coldpool", "URMA-adjusted"), ("coldpool_fc", "adjusted forecast"), ("coldpool_bf", "backfill"))
    cp_win = {m_: int((df_model["model"] == m_).sum()) for m_, _ in cp_kinds}
    cp_db = {r_[0]: r_[1:] for r_ in conn.execute("SELECT model, COUNT(*), MIN(valid_time), MAX(valid_time) FROM model_analysis WHERE model LIKE 'coldpool%' GROUP BY model").fetchall()}
    print("\n  Cold-pool rows from the window start on: " + ", ".join(f"{lab_} {cp_win[m_]}" for m_, lab_ in cp_kinds) + f"   (database: {DB_PATH})")
    for m_, lab_ in cp_kinds:
        if m_ in cp_db and not cp_win[m_]:
            print(f"  NOTE: {cp_db[m_][0]} {lab_} rows ({m_}) are in the database ({str(cp_db[m_][1])[:16]} to {str(cp_db[m_][2])[:16]} UTC) but none at or after the start of this plot window")
    if not cp_db:
        print("  NOTE: no cold-pool rows in this database: run hyperlocal/forecast_to_db.py (--backfill N) against it")

    urma_frontier = get_analysis_frontier(conn, args.lat, args.lon, "urma", now_utc if historical else None)
    rtma_frontier = get_analysis_frontier(conn, args.lat, args.lon, "rtma", now_utc if historical else None)

    conn.close()

    if not df_model.empty:
        df_model["valid_time"] = pd.to_datetime(df_model["valid_time"], utc=True)
        df_model = df_model.drop_duplicates(subset=["valid_time", "model"], keep="last")
        pivoted_models = df_model.pivot(index="valid_time", columns="model", values="temp_f")

        if "temp_sd" in df_model.columns:
            pivoted_sd = df_model.pivot(index="valid_time", columns="model", values="temp_sd")
        else:
            pivoted_sd = pd.DataFrame()

        if "precip" in df_model.columns:
            pivoted_precip = df_model.pivot(index="valid_time", columns="model", values="precip")
        else:
            pivoted_precip = pd.DataFrame()

        if "cloud_cover" in df_model.columns:
            pivoted_cloud_cover = df_model.pivot(index="valid_time", columns="model", values="cloud_cover")
        else:
            pivoted_cloud_cover = pd.DataFrame()
    else:
        pivoted_models = pd.DataFrame()
        pivoted_sd = pd.DataFrame()
        pivoted_precip = pd.DataFrame()
        pivoted_cloud_cover = pd.DataFrame()

    # --- COLD-POOL ADJUSTED ANALYSIS (optional: model "coldpool" rows, made by hyperlocal/adjusted_to_db.py) ---
    # URMA minus the equation's drop (what a sheltered site should read on a calm, clear night). Kept out of the
    # cascade: it is drawn as its own line in the top panel and as a second bias line in the bottom one.
    coldpool_series = None
    if "coldpool" in pivoted_models.columns:
        coldpool_series = pivoted_models["coldpool"].dropna()
        coldpool_series.index = pd.to_datetime(coldpool_series.index, utc=True)
        pivoted_models = pivoted_models.drop(columns=["coldpool"])
        if "coldpool" in pivoted_sd.columns:
            pivoted_sd = pivoted_sd.drop(columns=["coldpool"])

    # --- ADJUSTED FORECAST (optional: model "coldpool_fc" rows, written by hyperlocal/forecast_to_db.py) ---
    # The forecast temperature minus the equation's drop, one row per hour of tonight; temp_sd holds the SD of the predicted low. Drawn as its own dashed line, never mixed into the cascade.
    fc_series = fc_sd = None
    if "coldpool_fc" in pivoted_models.columns:
        fc_series = pivoted_models["coldpool_fc"].dropna()
        fc_series.index = pd.to_datetime(fc_series.index, utc=True)
        pivoted_models = pivoted_models.drop(columns=["coldpool_fc"])
        if "coldpool_fc" in pivoted_sd.columns:
            fc_sd = pivoted_sd["coldpool_fc"].dropna()
            fc_sd.index = pd.to_datetime(fc_sd.index, utc=True)
            pivoted_sd = pivoted_sd.drop(columns=["coldpool_fc"])

    # Hindsight backfill (model "coldpool_bf": the same equation on Open-Meteo's stitched HRRR hours, for a first multi-day plot): its own dotted line.
    bf_series = None
    if "coldpool_bf" in pivoted_models.columns:
        bf_series = pivoted_models["coldpool_bf"].dropna()
        bf_series.index = pd.to_datetime(bf_series.index, utc=True)
        pivoted_models = pivoted_models.drop(columns=["coldpool_bf"])
        if "coldpool_bf" in pivoted_sd.columns:
            pivoted_sd = pivoted_sd.drop(columns=["coldpool_bf"])

    # --- UNIFY MODEL CASCADE ---
    unified_model, unified_sd = unify_model_cascade(pivoted_models, pivoted_sd)
    unified_precip = _unify_pivoted_column(pivoted_precip)
    # Same best-tier-wins cascade (URMA -> RTMA -> HRRR) as temp/precip
    # above -- for the cloudiness panel, plotted alongside measured solar
    # radiation as an independent (model, not solar-geometry-derived)
    # cloudiness signal.
    unified_cloud_cover = _unify_pivoted_column(pivoted_cloud_cover)

    # model_for_bias/sd_for_bias are the single source of truth for BOTH
    # the top-panel line and the bottom-panel bias math -- previously the
    # top panel switched to URMA/RTMA-only under --no-model but the bias
    # panel kept reading the full unified_model (HRRR included) regardless,
    # so the two panels disagreed once RTMA's frontier fell behind the
    # station feed: the bias line kept going past that frontier by
    # silently switching to comparing station obs against HRRR forecast
    # instead of ending there. Deriving both panels from the same series
    # makes that impossible.
    if args.no_model:
        obs_cols = [c for c in ("urma", "rtma") if c in pivoted_models.columns]
        model_for_bias = (_unify_pivoted_column(pivoted_models[obs_cols])
                           if obs_cols else pd.Series(dtype=float))
        sd_obs_cols = [c for c in ("urma", "rtma") if c in pivoted_sd.columns] if not pivoted_sd.empty else []
        sd_for_bias = (_unify_pivoted_column(pivoted_sd[sd_obs_cols])
                        if sd_obs_cols else pd.Series(dtype=float))
        if not model_for_bias.empty:
            model_for_bias.index = pd.to_datetime(model_for_bias.index, utc=True)
        if not sd_for_bias.empty:
            sd_for_bias.index = pd.to_datetime(sd_for_bias.index, utc=True)
    else:
        model_for_bias = unified_model
        sd_for_bias = unified_sd

    if not unified_model.empty:
        unified_model.index = pd.to_datetime(unified_model.index, utc=True)
    if not unified_sd.empty:
        unified_sd.index = pd.to_datetime(unified_sd.index, utc=True)
    if not unified_precip.empty:
        unified_precip.index = pd.to_datetime(unified_precip.index, utc=True)
        print(f"  Model precip (unified cascade): {len(unified_precip)} points loaded")

    # --- PRINT FRONTIER INFO ---
    if urma_frontier is not None:
        age_h = (now_utc - urma_frontier).total_seconds() / 3600
        print(f"\n  URMA Analysis Frontier: {urma_frontier.strftime('%Y-%m-%d %H:%M')} UTC "
              f"({age_h:.1f}h old)")
    else:
        print(f"\n  No URMA data in DB.")

    if rtma_frontier is not None:
        rtma_age = (now_utc - rtma_frontier).total_seconds() / 3600
        print(f"  RTMA Analysis Frontier: {rtma_frontier.strftime('%Y-%m-%d %H:%M')} UTC "
              f"({rtma_age:.1f}h old)")

    # --- ANALYSIS/MODEL REGIME BOUNDARY ---
    # The newest analysis valid_time -- NOT "now" -- is where the plotted
    # temperature stops being observation-based. RTMA for 18:00Z isn't
    # published until ~18:40Z, so at 18:45Z everything after 18:00Z is
    # HRRR in the cascade even though it's in the past. Splitting the
    # line at now_utc labeled that HRRR stretch as observation analysis.
    frontiers = [f for f in (urma_frontier, rtma_frontier) if f is not None]
    analysis_frontier = max(frontiers) if frontiers else None
    regime_split = analysis_frontier if analysis_frontier is not None else now_utc
    print(f"  Model regime begins after: {regime_split.strftime('%Y-%m-%d %H:%M')} UTC"
          + ("" if analysis_frontier is not None else " (no analysis in DB -- using now)"))

    if not pivoted_models.empty:
        print(f"\n  Model tier breakdown in DB:")
        for col in sorted(pivoted_models.columns, key=lambda c: -MODEL_TIER.get(c, -99)):
            count = pivoted_models[col].dropna().shape[0]
            max_valid = pivoted_models[col].dropna().index.max()
            hours_ahead = (max_valid - now_utc).total_seconds() / 3600 if max_valid else 0
            print(f"    {col:12s}: {count:4d} points | "
                  f"latest: {max_valid.strftime('%Y-%m-%d %H:%M')} UTC "
                  f"({hours_ahead:+.1f}h from now)")
    else:
        print(f"\n  No model data in DB.")

    # --- CHECK FOR HRRR FORECAST DATA ---
    hrrr_models = [col for col in pivoted_models.columns if col.startswith("hrrr_f")]
    if hrrr_models:
        hrrr_data = pivoted_models[hrrr_models].dropna(how="all")
        if not hrrr_data.empty:
            max_hrrr_time = hrrr_data.index.max()
            hours_future = (max_hrrr_time - now_utc).total_seconds() / 3600
            print(f"\n  HRRR forecast extends {hours_future:.1f}h into future "
                  f"(to {max_hrrr_time.strftime('%Y-%m-%d %H:%M')} UTC)")
        else:
            print(f"\n  HRRR models found in DB schema but all rows are NULL")
    else:
        print(f"\n  WARNING: No HRRR forecast data in DB. "
              f"Run 'python collect_models.py' to fetch it.")

    # --- DETERMINE PLOT END ---
    plot_end = end_time
    future_cap = now_utc + pd.Timedelta(hours=FORECAST_EXT_HOURS)

    # Same reasoning as model_lead_hours above: this only exists to leave
    # room for the HRRR forecast tail, which --no-model drops entirely
    # (URMA/RTMA are drawn separately and never need forward room). Model
    # rows are loaded from the DB unconditionally (unified_model isn't
    # gated on --no-model, only the top-panel plot call is), so without
    # this guard the window could still balloon forward even with the
    # HRRR blend turned off.
    if not args.no_model and not unified_model.empty:
        max_model_time = unified_model.index.max()
        if max_model_time > end_time:
            plot_end = min(max_model_time, future_cap)
            future_hours = (plot_end - now_utc).total_seconds() / 3600
            print(f"\n  Model forecast extends {future_hours:.1f}h into future — "
                  f"plot window extended to {plot_end.strftime('%H:%M')} UTC")

    if fc_series is not None and not historical:             # leave room for up to 24 h of the adjusted forecast after now
        fc_future = fc_series[fc_series.index > now_utc]
        if not fc_future.empty:
            plot_end = max(plot_end, min(fc_future.index.max(), now_utc + pd.Timedelta(hours=24)))
            print(f"\n  Adjusted forecast (cold-pool equation) to {fc_future.index.max().strftime('%Y-%m-%d %H:%M')} UTC; lowest {fc_future.min():.1f} F")

    print_sd_coverage_diagnostic(unified_sd, cutoff, plot_end, args.lat, args.lon)

    os.makedirs("results", exist_ok=True)

    # --- FIGURE ---
    # Keep the original compact 14" width through 72h (plotter.py's
    # primary short-range use case), only expanding beyond that. Now that
    # daily max/min moved to header rows above the graph (see
    # add_extremes_header), the only remaining in-graph crowding concern
    # is the 6h block badges bumping into each other as more days get
    # packed into the same width.
    INCHES_PER_EXTRA_DAY = 2
    plot_span_hours = (plot_end - cutoff).total_seconds() / 3600
    if plot_span_hours <= 72:
        fig_w = 16
    else:
        extra_days = (plot_span_hours - 72) / 24
        fig_w = 16 + extra_days * INCHES_PER_EXTRA_DAY

    fig, (ax1, ax2) = plt.subplots(
        nrows=2, ncols=1, figsize=(fig_w, 13.5), sharex=True,
        gridspec_kw={"height_ratios": [3.5, 1.8]},
    )

    # --- SOLAR EVENT LINES ---
    solar_events = get_astral_events(cutoff, plot_end, args.lat, args.lon)
    seen_labels = set()
    for event_time, label in solar_events:
        line_style = "--" if label == "Sunset" else ":"
        line_color = "dimgray" if label == "Sunset" else "goldenrod"
        lbl = label if label not in seen_labels else ""
        if lbl:
            seen_labels.add(lbl)
        ax1.axvline(event_time, color=line_color, linestyle=line_style,
                    linewidth=1.0, alpha=0.8, label=lbl)
        ax2.axvline(event_time, color=line_color, linestyle=line_style,
                    linewidth=1.0, alpha=0.8, zorder=11)

    # --- ANALYSIS FRONTIER LINES ---
    if urma_frontier is not None and cutoff <= urma_frontier <= plot_end:
        ax1.axvline(urma_frontier, color="darkgreen", linestyle="-", linewidth=2.0,
                    alpha=0.7, label=f"URMA Frontier ({urma_frontier.strftime('%H:%M')} UTC)")
        ax2.axvline(urma_frontier, color="darkgreen", linestyle="-", linewidth=2.0,
                    alpha=0.7, zorder=11)
        ax1.axvspan(urma_frontier, plot_end, color="orange", alpha=0.04, zorder=0)
        ax2.axvspan(urma_frontier, plot_end, color="orange", alpha=0.04, zorder=0)

    if rtma_frontier is not None and cutoff <= rtma_frontier <= plot_end:
        if urma_frontier is None or rtma_frontier > urma_frontier:
            ax1.axvline(rtma_frontier, color="teal", linestyle="--", linewidth=1.5,
                        alpha=0.6, label=f"RTMA Frontier ({rtma_frontier.strftime('%H:%M')} UTC)")
            ax2.axvline(rtma_frontier, color="teal", linestyle="--", linewidth=1.5,
                        alpha=0.6, zorder=11)

    # --- "NOW" VERTICAL LINE ---
    if cutoff <= now_utc <= plot_end:
        ax1.axvline(now_utc, color="red", linestyle="-", linewidth=1.5,
                    alpha=0.6, label=f"Now ({now_utc.strftime('%H:%M')} UTC)")
        ax2.axvline(now_utc, color="red", linestyle="-", linewidth=1.5, alpha=0.6, zorder=11)

    # --- MODEL-REGIME SHADING ---
    # Starts at the last analysis point (regime_split), not "now": between
    # the RTMA frontier and now the cascade is already HRRR.
    if regime_split <= plot_end:
        shade_start = max(regime_split, cutoff)
        ax1.axvspan(shade_start, plot_end, color="purple", alpha=0.06, zorder=0)
        ax2.axvspan(shade_start, plot_end, color="purple", alpha=0.06, zorder=0)
        ax2.axvspan(shade_start, plot_end, hatch="///", facecolor="none",
                    edgecolor="purple", alpha=0.3, zorder=0)

    # --- TOP PANEL: TEMPERATURE TIME SERIES ---
    station_colors = {
        AMBIENT_ID: "crimson", "KSGF": "darkorange", "KBBG": "forestgreen",
    }

    STATION_GAP_THRESHOLD = pd.Timedelta(hours=2)

    plotted_stations = []
    station_series_for_summary = {}
    for col in pivoted_stations.columns:
        sub = pivoted_stations[[col]].dropna()
        sub = sub[(sub.index >= cutoff) & (sub.index <= end_time)]
        if not sub.empty:
            color = station_colors.get(col, None)

            time_diffs = sub.index.to_series().diff()
            gap_mask = time_diffs > STATION_GAP_THRESHOLD

            if gap_mask.any():
                segments = []
                for idx, (ts, val) in enumerate(sub[col].items()):
                    if idx > 0 and gap_mask.iloc[idx]:
                        prev_ts = sub.index[idx - 1]
                        midpoint = prev_ts + (ts - prev_ts) / 2
                        segments.append(pd.Series([np.nan], index=[midpoint]))
                    segments.append(pd.Series([val], index=[ts]))
                plot_series = pd.concat(segments).sort_index()
            else:
                plot_series = sub[col]

            ax1.plot(plot_series.index, plot_series.values, linestyle="-",
                     linewidth=1.2, alpha=0.9, color=color, label=f"Station: {col}")
            plotted_stations.append(col)
            # Daily max/min used to be annotated directly on the graph
            # here -- moved to a summary row above the plot instead (see
            # add_extremes_header below), since in-graph annotations
            # collided with 6h block badges and other elements at wider
            # date ranges with no clean fix within the plot area itself.
            station_series_for_summary[col] = (sub[col], color or "gray")
            print_daily_extremes(sub[col], tz, label_prefix=f"{col}: ")

    # --- TOP PANEL: MODEL LINE(S) ---
    # URMA/RTMA are observation-quality analysis, not a forecast -- they
    # stay visible even under --no-model. --no-model only turns off HRRR
    # (the forecast tier) and its forward-looking tail; it does not mean
    # "hide everything model-derived." Uses model_for_bias/sd_for_bias so
    # this panel and the bias panel below always agree on which series
    # they're drawing from.
    if args.no_model:
        obs_series = model_for_bias[(model_for_bias.index >= cutoff) & (model_for_bias.index <= plot_end)]
        if not obs_series.empty:
            ax1.plot(obs_series.index, obs_series.values, linestyle="--",
                     linewidth=1.8, color="purple",
                     label="URMA/RTMA (observation analysis)")
    elif not model_for_bias.empty:
        sub_unified = model_for_bias.dropna()
        sub_unified = sub_unified[(sub_unified.index >= cutoff) & (sub_unified.index <= plot_end)]
        if not sub_unified.empty:
            # Split at the analysis frontier, not now_utc (see regime_split).
            # The frontier point is in both masks so the two segments join.
            observed_mask = sub_unified.index <= regime_split
            future_mask = sub_unified.index >= regime_split

            if observed_mask.any():
                ax1.plot(sub_unified.index[observed_mask], sub_unified[observed_mask],
                         linestyle="--", linewidth=1.8,
                         color="purple", label="Analysis (URMA->RTMA)")

            if future_mask.any():
                ax1.plot(sub_unified.index[future_mask], sub_unified[future_mask],
                         linestyle=":", linewidth=1.8, marker="o", markersize=4,
                         color="purple", alpha=0.7,
                         label="HRRR model (after analysis frontier)")

            if not sd_for_bias.empty:
                sub_sd = sd_for_bias.reindex(sub_unified.index)
                if sub_sd.notna().any():
                    # Only fill_between where temp_sd is real; NaN stretches
                    # render as gaps in the band instead of a fabricated
                    # flat value, so what you see is what the DB actually
                    # knows.
                    ax1.fill_between(sub_unified.index, sub_unified - sub_sd, sub_unified + sub_sd,
                                     color="purple", alpha=0.12, linewidth=0,
                                     label="Model Spatial Stencil SD (+/-1sigma, real values only)")

    # The URMA-adjusted line and tonight's adjusted forecast (own model rows) are drawn whatever --no-model says.
    if coldpool_series is not None:
        cp = coldpool_series[(coldpool_series.index >= cutoff) & (coldpool_series.index <= plot_end)].resample("1h").mean()
        if cp.notna().any():                      # hourly, so the line breaks across the daytime hours it has no values for
            ax1.plot(cp.index, cp.values, linestyle="-", linewidth=1.6, marker="o", markersize=3,
                     color="seagreen", label="URMA adjusted (cold-pool equation, night)")

    if fc_series is not None:
        fc = fc_series[(fc_series.index >= cutoff) & (fc_series.index <= plot_end)].resample("1h").mean()
        if fc.notna().any():                      # dashed, with the +- SD of the predicted low and a star at the lowest hour
            ax1.plot(fc.index, fc.values, linestyle="--", linewidth=1.8, marker="o", markersize=3, color="seagreen",
                     label="adjusted forecast (HRRR + cold-pool equation)")
            if fc_sd is not None:
                sdf = fc_sd[(fc_sd.index >= cutoff) & (fc_sd.index <= plot_end)].resample("1h").mean().reindex(fc.index)
                if sdf.notna().any():
                    ax1.fill_between(fc.index, (fc - sdf).values, (fc + sdf).values, color="seagreen", alpha=0.15,
                                     label=f"+-{sdf.dropna().iloc[0]:g} F (SD of the predicted low)")
            low_t = fc.idxmin()
            ax1.scatter([low_t], [fc.min()], marker="*", s=200, color="gold", edgecolor="black", zorder=12)
            ax1.annotate(f"{fc.min():.0f} F", (low_t, fc.min()), textcoords="offset points", xytext=(8, -14),
                         color="darkgoldenrod", fontsize=9, fontweight="bold")

    if bf_series is not None:
        bf = bf_series[(bf_series.index >= cutoff) & (bf_series.index <= plot_end)].resample("1h").mean()
        if bf.notna().any():                          # dotted: a hindsight reconstruction, not a forecast as issued
            ax1.plot(bf.index, bf.values, linestyle=":", linewidth=1.7, marker="o", markersize=2.5, color="seagreen", alpha=0.85,
                     label="adjusted, backfilled from HRRR hours (hindsight)")

    # --- HOURLY RAINFALL (twin y-axis): station(s) vs model ---
    # Separate y-axis since rain (inches) and temperature (F) are
    # different units/scales entirely -- twinx() shares the same x-axis
    # (time) so the two stay time-aligned without forcing a shared scale.
    # One bar series per plotted station (reusing that station's own line
    # color for visual consistency) plus one for the model, generalized
    # from an earlier Ambient-only version now that KSGF/KBBG also populate
    # rain_hourly.
    ax1_rain = ax1.twinx()
    rain_max_seen = 0.01  # floor avoids a degenerate ylim when there's no rain

    for st, rain_series in station_rain_series.items():
        sub_rain = rain_series[(rain_series.index >= cutoff) &
                               (rain_series.index <= end_time)]
        if not sub_rain.empty:
            color = station_colors.get(st, "steelblue")
            ax1_rain.bar(sub_rain.index, sub_rain.values, width=0.03,
                         color=color, alpha=0.5, zorder=1,
                         label=f"{st} Rain (hourly, in)")
            rain_max_seen = max(rain_max_seen, sub_rain.max())

    if not unified_precip.empty:
        sub_precip = unified_precip[(unified_precip.index >= cutoff) &
                                    (unified_precip.index <= plot_end)]
        if not sub_precip.empty:
            ax1_rain.bar(sub_precip.index, sub_precip.values, width=0.03,
                         color="darkorange", alpha=0.4, zorder=0,
                         label="Model Precip (hourly, in)")
            rain_max_seen = max(rain_max_seen, sub_precip.max())

    # Confine bars to roughly the bottom third of the panel so they read
    # as a subtle accent under the temperature lines, not a competing
    # full-height chart occupying the same visual space.
    ax1_rain.set_ylim(0, rain_max_seen * 3.3)
    ax1_rain.set_ylabel("Rain (in)", fontsize=9, color="steelblue")
    ax1_rain.tick_params(axis="y", labelcolor="steelblue", labelsize=8)
    ax1_rain.grid(False)  # ax1's own grid is enough; a second grid would clutter

    ax1.set_title(
        f"Temperature Comparison & Ambient Sensor Bias (Solar Marked)",
        fontsize=12, fontweight="bold",
    )
    ax1.set_ylabel("Temperature (F)", fontsize=11)
    ax1.grid(True, linestyle=":", alpha=0.5)
    ax1.set_zorder(ax1_rain.get_zorder() + 1)  # keep temp lines/legend clickable above the rain bars
    ax1.patch.set_visible(False)  # ax1's background would otherwise hide ax1_rain's bars
    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax1_rain.get_legend_handles_labels()
    ax1_legend = ax1.legend(
        h1 + h2, l1 + l2,
        loc="upper center", bbox_to_anchor=(0.5, -0.025),
        ncol=3, frameon=True, facecolor="white", framealpha=0.9, fontsize=8.5,
    )
    ax1_period_rows = compute_period_rows(
        [(f"{col}:", series, color)
         for col, (series, color) in station_series_for_summary.items()],
        tz=tz)
    ax1_header_rows = len(ax1_period_rows)
    mark_extremes_on_graph(ax1, ax1_period_rows)

    # --- BOTTOM PANEL: Ambient BIAS ---
    daily_lines = []
    box_bottom = 0.0  # safe default if the daily summary box below never gets drawn
    summary_txt = None

    if (not pivoted_stations.empty and AMBIENT_ID in pivoted_stations.columns
            and not model_for_bias.empty):
        station_df = pivoted_stations[[AMBIENT_ID]].dropna().reset_index()
        station_df.columns = ["timestamp", "station_val"]
        station_df = station_df.dropna(subset=["timestamp"])
        station_df.set_index("timestamp", inplace=True)

        model_df = model_for_bias.dropna().reset_index()
        model_df.columns = ["timestamp", "model_val"]
        model_df = model_df.dropna(subset=["timestamp"])
        model_df = model_df.sort_values("timestamp")
        model_df = model_df[~model_df["timestamp"].duplicated(keep="last")]
        model_df.set_index("timestamp", inplace=True)

        combined_df = pd.concat([model_df, station_df], axis=1, sort=False)
        combined_df = combined_df[combined_df.index.notnull()]
        combined_df = combined_df.sort_index()
        # interpolate_short's limit_area="inside" is load-bearing: plain interpolate(method="time")
        # doesn't just fill interior gaps, it also forward-fills trailing
        # NaNs with the last real value (and would back-fill leading ones
        # too). Without this, once either the model cascade or the station
        # feed stops updating, that column goes flat instead of ending --
        # and error_series/rolling_bias below would keep computing off that
        # fabricated flat tail instead of stopping where the real data does.
        # Note model_df is already restricted to model_for_bias -- under
        # --no-model that's URMA/RTMA only, so this interpolation can't
        # smuggle HRRR forecast values in past the RTMA frontier either;
        # the model column simply has nothing beyond it to interpolate from.
        combined_df["model_interpolated"] = interpolate_short(
            combined_df["model_val"], pd.Timedelta(hours=3))
        combined_df["station_interpolated"] = interpolate_short(
            combined_df["station_val"], STATION_GAP_THRESHOLD)

        # temp_sd needs the same treatment as model_val: it's only known
        # at the model's native hourly valid_times, but error_df's index
        # is the union of those hours WITH the station's much denser
        # sampling. An exact reindex() against that union index would
        # miss almost every station-only timestamp and come back NaN.
        # Interpolate it onto the union index the same way model_val is,
        # so the bias-panel band tracks the same real values the top
        # panel already shows correctly. Same limit_area="inside" reasoning
        # as above -- the SD band shouldn't extend flat past its own real
        # range either.
        if not sd_for_bias.empty:
            sd_df = sd_for_bias.reindex(combined_df.index.union(sd_for_bias.index))
            sd_df = interpolate_short(sd_df.sort_index(), pd.Timedelta(hours=3))
            combined_df["sd_interpolated"] = sd_df.reindex(combined_df.index)
        else:
            combined_df["sd_interpolated"] = np.nan

        error_df = combined_df.dropna(subset=["station_interpolated", "model_interpolated"]).copy()
        error_df = error_df[(error_df.index >= cutoff) & (error_df.index <= now_utc)]
        # Past the last analysis hour the model is HRRR: drawn below, but in no average.
        after_df = error_df[error_df.index >= regime_split]
        error_df = error_df[error_df.index <= regime_split]

        if not error_df.empty:
            error_series = error_df["model_interpolated"] - error_df["station_interpolated"]
            # For drawing: an empty point in each outage, so that lines and shading break there.
            holes = error_df.index[1:][np.diff(error_df.index) > STATION_GAP_THRESHOLD]
            timestamps = error_df.index.union(holes - pd.Timedelta(seconds=1))
            error_drawn = error_series.reindex(timestamps)

            n_total = len(error_df)
            bias_sum = error_series.sum()
            bias_mean = error_series.mean()

            rolling_bias = error_series.rolling(window="3h", center=True).mean()
            block_bias = error_series.resample("6h", closed="right", label="right").mean().dropna()

            # --- DAILY BIAS & SD SUMMARY (LOCAL MIDNIGHT CUTOFF) ---
            # Capped to the most recent MAX_SUMMARY_DAYS days: this box is
            # a fixed-size annotation, not a scrolling report, so an
            # unbounded per-day listing over a long --days/--start-date
            # range both (a) becomes unreadable well before it becomes a
            # crash, and (b) WAS a crash -- extra_bottom below had no
            # upper cap, so a long enough range pushed it past 1.0 and
            # matplotlib's subplots_adjust raised "bottom cannot be >= top".
            MAX_SUMMARY_DAYS = 21
            daily_groups = list(error_series.groupby(error_series.index.tz_convert(tz).date))
            truncated_days = 0
            if len(daily_groups) > MAX_SUMMARY_DAYS:
                truncated_days = len(daily_groups) - MAX_SUMMARY_DAYS
                daily_groups = daily_groups[-MAX_SUMMARY_DAYS:]
            def nothing(end):
                """More can only come for a stretch that the analysis has not passed yet."""
                return "no data yet" if pd.Timestamp(end) > regime_split else "no data"
            for day_date, day_errors in daily_groups:
                # local midnight to local midnight: 23 or 25 hours when the clocks change
                day_start = pd.Timestamp(day_date).tz_localize(tz)
                day_end = pd.Timestamp(day_date + timedelta(days=1)).tz_localize(tz)
                is_in_progress = day_start <= now_utc < day_end

                fd_end = min(day_end, now_utc)
                fd_bias, fd_sd, fd_n = compute_period_stats(error_series, day_start, fd_end)

                date_str = day_start.strftime("%m-%d")
                if is_in_progress:
                    date_str += " (in progress)"

                if fd_bias is not None:
                    daily_lines.append(f"  {date_str}  Full Day     Bias {fd_bias}  SD {fd_sd}  n={fd_n}")
                elif fd_n > 0:
                    daily_lines.append(f"  {date_str}  Full Day     Bias —  SD —  n={fd_n}")
                else:
                    daily_lines.append(f"  {date_str}  Full Day     no data")

                # astral's sun(date=D) hands back sunrise correctly within
                # UTC calendar day D, but at this longitude (~6h of solar
                # time behind the UTC day boundary), the "sunset" it
                # returns for date=D is actually the trailing edge of the
                # PREVIOUS night bleeding into D's early hours -- not the
                # sunset that ends D's own daylight. That real evening
                # sunset for day D shows up when you query date=D+1
                # instead. Confirmed via debug tracing: sunset(D) was
                # consistently earlier in the clock than sunrise(D),
                # which is what silently broke both the daytime window
                # (impossible span -> "not yet started" on EVERY day, not
                # just today) and the nighttime window (used the wrong,
                # too-early sunset as its start, stretching "night" to
                # ~35h instead of ~12h and inflating its n far past the
                # Full Day bucket).
                sunrise, evening_sunset, next_sunrise = day_night_bounds(day_date, args.lat, args.lon)

                if sunrise is not None and evening_sunset is not None:
                    dt_start = max(pd.Timestamp(sunrise), day_start)
                    dt_end = min(pd.Timestamp(evening_sunset), now_utc)
                    if dt_end > dt_start:
                        dt_bias, dt_sd, dt_n = compute_period_stats(error_series, dt_start, dt_end)
                        if dt_bias is not None:
                            daily_lines.append(f"           Daytime      Bias {dt_bias}  SD {dt_sd}  n={dt_n}")
                        elif dt_n > 0:
                            daily_lines.append(f"           Daytime      Bias —  SD —  n={dt_n}")
                        else:
                            daily_lines.append(f"           Daytime      {nothing(evening_sunset)}")
                    else:
                        daily_lines.append(f"           Daytime      not yet started")
                else:
                    daily_lines.append(f"           Daytime      no sunrise/sunset")

                # The night is reported as its own line: "Night of 11-24 into 11-25" runs from the sunset that ends day D to the next sunrise, so it is not cut at midnight into two days' halves.
                night_label = f"Night of {day_date:%m-%d} into {(day_date + timedelta(days=1)):%m-%d}"
                if evening_sunset is not None and next_sunrise is not None:
                    nt_start = max(pd.Timestamp(evening_sunset), day_start)
                    nt_end = min(pd.Timestamp(next_sunrise), now_utc)
                    in_progress_night = nt_start <= now_utc < pd.Timestamp(next_sunrise)
                    tag = " (in progress)" if in_progress_night else ""
                    if nt_end > nt_start:
                        nt_bias, nt_sd, nt_n = compute_period_stats(error_series, nt_start, nt_end)
                        if nt_bias is not None:
                            daily_lines.append(f"           {night_label}{tag}  Bias {nt_bias}  SD {nt_sd}  n={nt_n}")
                        elif nt_n > 0:
                            daily_lines.append(f"           {night_label}{tag}  Bias —  SD —  n={nt_n}")
                        else:
                            daily_lines.append(f"           {night_label}{tag}  {nothing(next_sunrise)}")
                    else:
                        daily_lines.append(f"           {night_label}  not yet started")
                elif evening_sunset is None:
                    daily_lines.append(f"           {night_label}  no sunset data")
                else:
                    daily_lines.append(f"           {night_label}  no sunrise data")
                daily_lines.append("")

            if daily_lines and daily_lines[-1] == "":
                daily_lines.pop()
            if truncated_days:
                daily_lines.insert(
                    0, f"  (showing most recent {MAX_SUMMARY_DAYS} of "
                       f"{MAX_SUMMARY_DAYS + truncated_days} days -- "
                       f"{truncated_days} earlier day(s) omitted)")
                daily_lines.insert(1, "")
            daily_summary_text = "\n".join(daily_lines)

            print(f"\n--- Daily Bias & SD (Full / Day / Night) ---")
            for line in daily_lines:
                if line:
                    print(f"  {line}")
                else:
                    print()
            print("-------------------------------------------")

            ax2.plot(timestamps, error_drawn, linestyle="-", linewidth=0.8, color="crimson",
                     alpha=0.6, zorder=2, label="Bias (Interp. Ambient)")
            if len(after_df) > 1:
                ax2.plot(after_df.index, after_df["model_interpolated"] - after_df["station_interpolated"],
                         linestyle=":", linewidth=1.8, color="purple", alpha=0.7, zorder=2,
                         label="Bias against HRRR (in no average)")
            # Daily max/min moved to a summary row above the plot (see
            # add_extremes_header) -- same reasoning as ax1 above.
            print_daily_extremes(error_series, tz, label_prefix="Bias ")

            ax2.plot(timestamps, rolling_bias.reindex(timestamps), linestyle="-", linewidth=2.0, color="darkred",
                     zorder=3, label="3-Hr Rolling Average Bias")

            if coldpool_series is not None:
                cp = coldpool_series[(coldpool_series.index >= cutoff) & (coldpool_series.index <= now_utc)].resample("1h").mean()
                st_at = combined_df["station_interpolated"].reindex(cp.index)
                cp_err = (cp - st_at).dropna()
                if not cp_err.empty:
                    cp_err = cp_err.reindex(cp.index)         # NaN between the nights, so the line breaks there
                    ax2.plot(cp_err.index, cp_err.values, linestyle="-", linewidth=1.6, marker="o", markersize=3,
                             color="seagreen", zorder=4, label="Bias after cold-pool adjustment")
                    print(f"  Cold-pool adjusted: mean error {cp_err.mean():+.2f} F, mean abs {cp_err.abs().mean():.2f} F over {cp_err.notna().sum()} night hours "
                          f"(URMA alone on the same hours: {(model_df['model_val'].reindex(cp.index) - st_at).dropna().reindex(cp_err.dropna().index).mean():+.2f} F)")

            for fc_ser, fc_ls, fc_label, fc_tag in ((fc_series, "--", "Bias of the adjusted forecast (as issued)", "as issued"),
                                                    (bf_series, ":", "Bias of the backfilled adjusted forecast (hindsight)", "backfill")):
                if fc_ser is None:
                    continue
                fc_b = fc_ser[(fc_ser.index >= cutoff) & (fc_ser.index <= now_utc)].resample("1h").mean()
                st_f = combined_df["station_interpolated"].reindex(fc_b.index)
                fc_err = (fc_b - st_f).dropna()
                if not fc_err.empty:
                    ax2.plot(fc_err.reindex(fc_b.index).index, fc_err.reindex(fc_b.index).values, linestyle=fc_ls, linewidth=1.6, marker="o", markersize=3,
                             color="seagreen", zorder=4, label=fc_label)
                    print(f"  Adjusted forecast ({fc_tag}): mean error {fc_err.mean():+.2f} F, mean abs {fc_err.abs().mean():.2f} F over {len(fc_err)} hours")
                    nights = (fc_err.index.tz_convert(tz) - pd.Timedelta(hours=12)).date            # an evening and the morning after count as one night
                    for night in sorted(set(nights)):
                        idx_n = fc_err.index[nights == night]
                        if len(idx_n) >= 6:
                            pred, act = fc_b.reindex(idx_n).min(), st_f.reindex(idx_n).min()
                            print(f"    night of {night}: predicted low {pred:5.1f} F, station low {act:5.1f} F  ({pred - act:+.1f} F)  [{len(idx_n)} hours, {fc_tag}]")

            ax2.axhline(0, color="black", linestyle="-", linewidth=0.8, alpha=0.7, zorder=1)

            ax2.fill_between(timestamps, error_drawn, 0, where=(error_drawn > 0),
                             color="royalblue", alpha=0.2, interpolate=True, zorder=1)
            ax2.fill_between(timestamps, error_drawn, 0, where=(error_drawn < 0),
                             color="crimson", alpha=0.2, interpolate=True, zorder=1)

            if not sd_for_bias.empty:
                error_sd = error_df["sd_interpolated"].reindex(timestamps)
                if error_sd.notna().any():
                    # Drawn UNDER the data lines (zorder=1, below the
                    # crimson/darkred zorder=2/3) so the actual line shape
                    # and its endpoint at the observation boundary stay
                    # fully visible. De-emphasis of in-range noise comes
                    # from the band's own visual weight (darker/more
                    # opaque than the original placeholder) competing for
                    # attention, not from literally painting over the
                    # line -- an earlier version put this on top and it
                    # ended up erasing exactly the "where does the bias
                    # line stop" cue this is meant to preserve.
                    ax2.fill_between(timestamps, -error_sd, error_sd, color="gray", alpha=0.30,
                                     linewidth=0, zorder=1,
                                     label="Model Stencil Uncertainty (+/-1sigma, real values only)")

            # --- 6-HOUR BLOCK MEAN SEGMENTS WITH BADGES ---
            # The mean wind of the same blocks; looking the raw series up at the block's end gave that one reading instead.
            block_wind = (station_wind_series.resample("6h", closed="right", label="right").mean()
                          if not station_wind_series.empty else station_wind_series)
            y_min, y_max = ax2.get_ylim()
            # Badges were at 10% up from the bottom -- but a daily MINIMUM
            # is, by definition, also near the bottom of the range, so
            # annotate_daily_extremes' Min labels and these badges were
            # competing for the same narrow zone. Moved up to 24% to
            # create real separation without pushing Min labels down into
            # clipping territory (tried that first -- see git history/
            # conversation; it didn't actually resolve the collision and
            # pushed labels off the visible axes instead).
            badge_y = y_min + (y_max - y_min) * 0.24
            label_y = y_min + (y_max - y_min) * 0.14

            first_hline = True
            for t, bias_val in block_bias.items():
                # .items() on a Series with a DatetimeIndex can hand back
                # a raw numpy.datetime64 rather than a pandas Timestamp
                # depending on pandas/numpy version -- Timestamp-Timedelta
                # arithmetic is fully unit-aware, but numpy's own
                # datetime64/timedelta64 arithmetic can fall back to a
                # "generic" unit that's now deprecated. Wrapping
                # explicitly sidesteps the ambiguity regardless of what
                # .items() happened to yield.
                t = pd.Timestamp(t)
                start_t = t - pd.Timedelta(hours=6)
                center_t = t - pd.Timedelta(hours=3)

                if t < cutoff or start_t > now_utc:
                    continue

                ax2.hlines(bias_val, xmin=start_t, xmax=t, colors="darkblue",
                           linestyles="-.", linewidth=2.0, zorder=12,
                           label="6-Hour Block Mean Segment" if first_hline else "")
                first_hline = False

                time_range_str = f"{start_t.strftime('%H:%M')}-{t.strftime('%H:%M')}"
                sign_str = "+" if bias_val > 0 else ""
                badge_text = f"{sign_str}{bias_val:.1f}F"

                if t in block_wind.index:
                    wind_val = block_wind[t]
                    if not pd.isna(wind_val):
                        badge_text += f"\n{wind_val:.0f}mph"

                bg_color = "royalblue" if bias_val > 0 else "crimson"

                ax2.text(center_t, badge_y, badge_text,
                         horizontalalignment="center", verticalalignment="bottom",
                         fontsize=8, fontweight="bold", color="white", zorder=13,
                         bbox=dict(boxstyle="round,pad=0.2", facecolor=bg_color,
                                   alpha=0.85, edgecolor="none"))

            stats_text = (
                f"Sum: {bias_sum:+.1f}F  |  "
                f"Mean: {bias_mean:+.2f}F  |  "
                f"n={n_total}"
            )
            ax2.text(0.98, 0.95, stats_text,
                     transform=ax2.transAxes, fontsize=9, zorder=13,
                     verticalalignment="top", horizontalalignment="right",
                     bbox=dict(boxstyle="round,pad=0.3", facecolor="wheat", alpha=0.8))

            ax2.set_ylabel("Error (F)\n(Model - Station)", fontsize=10)
            ax2.grid(True, linestyle=":", alpha=0.5)
            ax2_period_rows = compute_period_rows([("Bias:", error_series, "crimson")])
            ax2_header_rows = len(ax2_period_rows)
            mark_extremes_on_graph(ax2, ax2_period_rows)
        else:
            ax2.text(0.5, 0.5, "No overlapping interpolated data within window",
                     horizontalalignment="center", verticalalignment="center",
                     transform=ax2.transAxes)
            ax2_period_rows = []
            ax2_header_rows = 0
    else:
        if (station_filter and AMBIENT_ID not in station_filter):
            msg = "Ambient not in station filter -- bias panel requires Ambient data"
        else:
            msg = "Model or Ambient station data missing from database"
        ax2.text(0.5, 0.5, msg,
                 horizontalalignment="center", verticalalignment="center",
                 transform=ax2.transAxes)
        ax2_period_rows = []
        ax2_header_rows = 0

    ax2.legend(
        loc="upper center", bbox_to_anchor=(0.5, -0.18),
        ncol=2, frameon=True, facecolor="white", framealpha=0.9, fontsize=9,
    )

    # --- DAILY BIAS & SD SUMMARY BOX ---
    if daily_lines:
        n_lines = len(daily_lines)
        box_height_frac = n_lines * 0.012 + 0.01
        box_top = 0.04
        box_bottom = box_top - box_height_frac

        summary_txt = fig.text(
            0.5, box_bottom, daily_summary_text,
            horizontalalignment="center", verticalalignment="bottom",
            fontsize=7.5, fontfamily="monospace",
            bbox=dict(boxstyle="round,pad=0.4", facecolor="lightyellow",
                      edgecolor="dimgray", alpha=0.9),
        )
        # Hard cap regardless of box_height_frac's formula -- belt-and-
        # suspenders against exactly the "bottom cannot be >= top" crash
        # this box previously caused on a wide date range, even though
        # MAX_SUMMARY_DAYS above should already keep n_lines bounded.
        # The summary box, the x-axis legend and the tick labels hang BELOW the bottom axes and are positioned from measurements after the layout
        # (further down); savefig's tight bounding box includes them, so no empty margin is reserved for them here.
        extra_bottom = 0.02
    else:
        extra_bottom = 0.02

    ax1.set_xlim(cutoff, plot_end)
    ax2.set_xlim(cutoff, plot_end)

    # Tick locators scaled to the actual plotted range -- the previous
    # hardcoded HourLocator(interval=1) minor ticks is exactly what
    # crashed: for a several-month range that's thousands of hourly
    # ticks, blowing past matplotlib's Locator.MAXTICKS (1000). A 48h
    # default run never hit this (only ~48 ticks), which is why it went
    # unnoticed until a wider --days/--start-date run.
    plot_span_days = (plot_end - cutoff).total_seconds() / 86400

    if plot_span_days <= 3:
        major_loc, minor_loc = mdates.HourLocator(interval=6), mdates.HourLocator(interval=1)
        date_fmt = "%m-%d %H:%M"
    elif plot_span_days <= 14:
        major_loc, minor_loc = mdates.DayLocator(interval=1), mdates.HourLocator(interval=6)
        date_fmt = "%m-%d %H:%M"
    elif plot_span_days <= 60:
        major_loc, minor_loc = mdates.DayLocator(interval=7), mdates.DayLocator(interval=1)
        date_fmt = "%Y-%m-%d"
    elif plot_span_days <= 400:
        major_loc, minor_loc = mdates.MonthLocator(), mdates.DayLocator(interval=7)
        date_fmt = "%Y-%m-%d"
    else:
        major_loc, minor_loc = mdates.MonthLocator(interval=3), mdates.MonthLocator()
        date_fmt = "%Y-%m"

    ax2.xaxis.set_major_formatter(mdates.DateFormatter(date_fmt))
    ax2.xaxis.set_major_locator(major_loc)
    ax2.xaxis.set_minor_locator(minor_loc)
    ax2.set_xlabel("Time (UTC)", fontsize=10)

    fig.autofmt_xdate()

    # Header row counts can now be much larger than the original design
    # (up to ~stations x days with per-8am-period rows), so this needs
    # actual added INCHES, not a shrinking fraction of a fixed figure
    # height -- a fraction-only approach is exactly what caused the
    # earlier overlap once row counts grew past a handful.
    ROW_HEIGHT_INCHES = 0.16
    fig_h_base = 13.5
    extra_h_ax1 = ax1_header_rows * ROW_HEIGHT_INCHES
    extra_h_ax2 = ax2_header_rows * ROW_HEIGHT_INCHES

    # ax1's legend lives in the gap between the two panels and grows with its number of entries (more stations, the cold-pool
    # lines...). Its height is measured (inches do not depend on the figure height) so the gap can be sized to hold it,
    # instead of the legend running into ax2's header rows and the bias title.
    try:
        from matplotlib.backends.backend_agg import RendererAgg
        _r = RendererAgg(int(fig_w * fig.dpi), int(fig_h_base * fig.dpi), fig.dpi)
        ax1_legend_h_in = ax1_legend.get_window_extent(_r).height / fig.dpi
    except Exception:
        ax1_legend_h_in = 0.0
    LEGEND_PAD_INCHES = 0.2

    for _pass in range(4):
        new_fig_h = fig_h_base + extra_h_ax1 + extra_h_ax2
        fig.set_size_inches(fig_w, new_fig_h)

        # Reserve room for the header rows as fractions of the CORRECTED
        # total figure height: ax1's rows eat into the figure's top margin
        # (nothing above ax1 except the figure edge), ax2's rows eat into the
        # hspace gap between the two panels (ax1's legend already lives below
        # ax1, so ax2's header rows share that same gap). hspace is a
        # fraction of the AVERAGE axes height (matplotlib's own definition),
        # not of the figure directly, so it's derived from the actual
        # height_ratios split rather than a guessed multiplier.
        top_margin = 1.0 - (extra_h_ax1 + 0.35 + 0.12) / new_fig_h
        avg_axes_height_frac = top_margin * (3.5 / 5.3 + 1.8 / 5.3) / 2
        hspace = 0.03 + ((extra_h_ax2 + 0.15) / new_fig_h) / max(avg_axes_height_frac, 0.01)       # the gap = the measured legend + the header rows (the loop below adds what is missing), not a fixed 0.35
        fig.subplots_adjust(bottom=extra_bottom * fig_h_base / new_fig_h,
                            top=top_margin, hspace=hspace)
        if ax1_legend_h_in <= 0:
            break
        # Where does the legend's bottom edge land, against the top of ax2's header rows?
        p1, p2 = ax1.get_position(), ax2.get_position()
        legend_bottom = p1.y0 - 0.025 * p1.height - ax1_legend_h_in / new_fig_h
        ax2_top_with_header = p2.y1 + (ax2_header_rows * ROW_HEIGHT_INCHES) / new_fig_h
        deficit_in = (ax2_top_with_header + LEGEND_PAD_INCHES / new_fig_h - legend_bottom) * new_fig_h
        if deficit_in <= 0.02:
            break
        extra_h_ax2 += deficit_in

    # Draw the header rows now that layout is finalized, using each
    # axes' REAL position (read back via get_position(), not a
    # hand-derived value) -- self-correcting against any small mismatch
    # between the margin math above and what subplots_adjust actually
    # produced, rather than compounding two independent approximations.
    #
    # ax1 specifically needs an explicit gap here: matplotlib positions
    # set_title() with a small FIXED offset right above
    # ax1.get_position().y1, not near the top of the whole reserved
    # margin as originally assumed -- the lowest header row (closest to
    # the axis) was landing almost exactly on top of the title because
    # both sit right at that same boundary. ax2 has no title, so it
    # doesn't need this extra buffer.
    row_height_frac = ROW_HEIGHT_INCHES / new_fig_h
    title_buffer_frac = 0.35 / new_fig_h
    draw_extremes_header_fig(fig, ax1.get_position().y1 + title_buffer_frac,
                             ax1_period_rows, row_height_frac)
    draw_extremes_header_fig(fig, ax2.get_position().y1, ax2_period_rows, row_height_frac)

    # Stack what hangs below the bias panel from measured extents: tick labels + axis label, then the legend, then the daily summary box, each a small gap under the last
    # (a fixed anchor left the legend on top of the axis label and a wide empty band above the box).
    try:
        from matplotlib.backends.backend_agg import RendererAgg
        _r2 = RendererAgg(int(fig_w * fig.dpi), int(new_fig_h * fig.dpi), fig.dpi)
        _to_fig = fig.transFigure.inverted()
        _ymin = lambda bb: _to_fig.transform(bb.get_points())[0][1]
        _p2 = ax2.get_position()
        _axis_bottom = _ymin(ax2.xaxis.get_tightbbox(_r2))
        _leg2 = ax2.get_legend()
        if _leg2 is not None:
            _leg2.set_bbox_to_anchor((0.5, (_axis_bottom - 0.008 - _p2.y0) / _p2.height), transform=ax2.transAxes)
            _lowest = _ymin(_leg2.get_window_extent(_r2))
        else:
            _lowest = _axis_bottom
        if summary_txt is not None:
            summary_txt.set_va("top")
            summary_txt.set_position((0.5, _lowest - 0.014))
            _bp = summary_txt.get_bbox_patch()
            if _bp is not None:
                summary_txt.update_bbox_position_size(_r2)          # the box's patch is only refreshed on draw: refresh it before reading its edge
            _lowest = _ymin((_bp if _bp is not None else summary_txt).get_window_extent(_r2))
        box_bottom = _lowest
        _stacked = True
    except Exception as _e:
        print(f"  (layout of the legend and summary box fell back to fixed positions: {_e})")
        _stacked = False

    chain_bottom_frac = box_bottom if _stacked else (min(box_bottom, 0.0) - 0.06)

    def _place_below(axx, top_frac, pad=0.010):
        """Move `axx` down so that its tight bounding box (title, tick labels, axis label, legend) starts `pad` under `top_frac`; returns its new bottom edge.
        Measured, so no fixed clearances: whatever a block carries with it is accounted for."""
        # Titles, aspect boxes and the like are only settled by a draw, so run a layout-only draw first and measure with ITS renderer.
        fig.draw_without_rendering()
        _rr = fig._get_renderer()
        bb = axx.get_tightbbox(_rr)
        from matplotlib.transforms import Bbox
        _lg = axx.get_legend()                                   # an axes' tight bbox leaves its legend out: add it
        if _lg is not None and _lg.get_visible():
            bb = Bbox.union([bb, _lg.get_window_extent(_rr)])
        (_x0, _y0), (_x1, _y1) = _to_fig.transform(bb.get_points())
        dy = (top_frac - pad) - _y1
        p = axx.get_position()
        axx.set_position([p.x0, p.y0 + dy, p.width, p.height])
        return _y0 + dy

    # --- OPTIONAL CLOUDINESS PANEL (solar radiation vs. clear-sky) ---
    # Appended below the bias panel's stack as its own axes (figure-fraction below y=0; savefig's tight bbox extends the canvas), then moved
    # into place by its measured extents so its title, labels and legend are all accounted for.
    cloudiness_drawn = False
    if not args.no_cloudiness and solar_col:
        CLOUD_HEIGHT_INCHES = 2.4
        pos2 = ax2.get_position()
        cloud_height_frac = CLOUD_HEIGHT_INCHES / new_fig_h
        if _stacked:
            cloud_ax = fig.add_axes([pos2.x0, chain_bottom_frac - 0.3 - cloud_height_frac, pos2.width, cloud_height_frac])
        else:
            cloud_top_frac = chain_bottom_frac - 0.6 / new_fig_h
            cloud_ax = fig.add_axes([pos2.x0, cloud_top_frac - cloud_height_frac, pos2.width, cloud_height_frac])
        cloudiness_drawn = draw_cloudiness_panel(
            fig, cloud_ax, solar_df, sky_df, unified_cloud_cover,
            cutoff, plot_end, args.lat, args.lon,
            solar_col, sky_col, date_fmt, major_loc, minor_loc,
            calibration_points)

        if cloudiness_drawn:
            if _stacked:
                # the panel's legend is anchored by a fixed fraction below its axis; tuck it right under the measured axis label instead
                fig.draw_without_rendering()
                _rrc = fig._get_renderer()
                _lgc = cloud_ax.get_legend()
                if _lgc is not None:
                    _pc = cloud_ax.get_position()
                    _abc = _to_fig.transform(cloud_ax.xaxis.get_tightbbox(_rrc).get_points())[0][1]
                    _lgc.set_bbox_to_anchor((0.5, (_abc - 0.008 - _pc.y0) / _pc.height), transform=cloud_ax.transAxes)
                chain_bottom_frac = _place_below(cloud_ax, chain_bottom_frac)
            else:
                chain_bottom_frac = cloud_top_frac - cloud_height_frac - 0.09
        else:
            fig.delaxes(cloud_ax)

    # --- OPTIONAL WINDROSE SECTION (--windrose) ---
    # Added as its own axes positioned BELOW the figure's nominal y=0
    # (figure-fraction coordinates, same trick the daily summary box
    # above already relies on) rather than by growing fig_h_base and
    # recomputing ax1/ax2's positions. That would mean re-deriving the
    # whole top_margin/hspace/extra_bottom relationship above against a
    # new total height, which is exactly the kind of two-independent-
    # approximations situation the get_position()-readback comment above
    # warns about. Since savefig already uses bbox_inches="tight", any
    # content below y=0 just extends the exported canvas -- ax1/ax2 stay
    # completely untouched, same absolute size as without this section.
    if args.windrose:
        if not windrose_df.empty:
            # Station observations don't exist in the future, so bound by
            # now_utc regardless of whether plot_end was extended further
            # out for the HRRR forecast continuation on the main plot.
            windrose_end = min(now_utc, plot_end)

            WINDROSE_HEIGHT_INCHES = 4.4
            WINDROSE_GAP_INCHES = 0.5
            # chain_bottom_frac is the bottom of everything stacked so far (bias panel's axis, legend, summary box, cloudiness panel), measured
            # when the measurement worked; the rose is then moved by its own measured extents (title, labels, legend) below.
            windrose_top_frac = chain_bottom_frac - (0.0 if _stacked else WINDROSE_GAP_INCHES / new_fig_h)
            # A polar axes forces itself square; a box that is not exactly square gets shrunk at draw time, and differently in savefig's tight-bbox pass than in the first one, which moved its title
            # (and made it overlap the panel above). An exactly square box is never adjusted, so every pass agrees.
            windrose_side_inches = min(WINDROSE_HEIGHT_INCHES, fig_w * 0.42)
            windrose_height_frac = windrose_side_inches / new_fig_h
            windrose_bottom_frac = windrose_top_frac - windrose_height_frac

            # Keep it roughly square rather than stretching it across the
            # full figure width, which would just leave the compass rose
            # small in the middle of a lot of empty horizontal space.
            windrose_width_frac = windrose_side_inches / fig_w
            windrose_left_frac = (1.0 - windrose_width_frac) / 2.0

            windrose_ax = fig.add_axes(
                [windrose_left_frac, windrose_bottom_frac,
                 windrose_width_frac, windrose_height_frac],
                projection="polar")
            render_windrose(windrose_df, cutoff, windrose_end, ax=windrose_ax,
                            show_calm=args.windrose_show_calm)
            if _stacked:
                chain_bottom_frac = _place_below(windrose_ax, chain_bottom_frac, pad=0.010 + (24.0 / 72.0) / new_fig_h)       # the rose's title sits 24 pt above its axes; savefig's tight pass places it that much higher than the first layout measures
        else:
            print("  [windrose] Skipped -- no wind_speed+direction data in this timeframe.")

    timestamp_str = now_utc.strftime("%Y-%m-%d-%H-%M-%S")
    if station_filter:
        out_path = f"results/{timestamp_str}_{'_'.join(safe_filename(s) for s in station_filter)}.svg"
    else:
        out_path = f"results/{timestamp_str}.svg"

    plt.savefig(out_path, format="svg", bbox_inches="tight")
    print(f"\nSaved diagnostic plot to {out_path}")
    print(f"Plotted stations: {plotted_stations}")



if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        traceback.print_exc()