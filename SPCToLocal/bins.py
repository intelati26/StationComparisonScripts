#!/usr/bin/env python3
"""Hourly, 4-hour and day bins from whatever data is on disk (local only).

Runs pair.py first, then writes BINS.md with
  1. how often the detector saw lightning, per window length and month
  2. forecast >= 10% (yes/no) against strike events
  3. reliability: forecast probability against how often an event happened

A day is 12Z to 12Z. Forecast day 1 and day 2 are defined in pair.py. The day
forecast from 1-hour or 4-hour files is the highest value of the 00Z cycle for
windows inside that day; full-period files give their own value for the day.
"""
import bisect
import contextlib
import csv
import io
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import pair

def table(header, rows):
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header),
            *("| " + " | ".join(map(str, r)) + " |" for r in rows)]


def share(hits, total):
    return f"{hits} of {total} ({hits / total:.1%})" if total else "-"


BINS = [0, 5, 10, 20, 40, 70, 100]   # reliability groups, percent; 10 is the threshold


def reliability(samples):
    """Rows of the reliability table from (probability, observed, window) samples."""
    for low, high in zip(BINS, BINS[1:]):
        group = [x for x in samples if low <= x[0] < high or high == x[0] == BINS[-1]]
        if group:
            yield [f"{low}-{high}%", len(group), len({x[2] for x in group}),
                   f"{sum(x[0] for x in group) / len(group):.0f}%",
                   f"{sum(x[1] for x in group) / len(group):.0%}"]


def observed():
    """Detector only: lightning windows by month for each window length."""
    times, near = pair.strikes()
    rainy = pair.rainy_strikes()
    result = {}
    for name, hours, offset in (("hour", 1, 0), ("4-hour", 4, 0), ("day", 24, 12)):
        size, shift = hours * 3600, offset * 3600
        windows = defaultdict(lambda: [0, 0, False])   # rows, strikes, rainy strike
        for t, n in zip(times, near):
            start = (t - 1 - shift) // size * size + shift
            windows[start][0] += 1
            windows[start][1] += n
            windows[start][2] |= t in rainy
        months = defaultdict(lambda: [0, 0])
        for start, (rows, count, wet) in windows.items():
            if rows >= pair.MIN_COVERAGE * size / pair.STEP:
                month = f"{datetime.fromtimestamp(start, timezone.utc):%Y-%m}"
                months[month][0] += pair.is_event(count, wet)
                months[month][1] += 1
        result[name] = months
    return result


def day_rows(pairs):
    """One row per product, 12Z day and forecast day, from the 00Z cycle."""
    groups = defaultdict(list)
    for r in pairs:
        cycle = datetime.strptime(r["cycle"], "%Y-%m-%dT%HZ")
        start = datetime.strptime(r["start"], "%Y-%m-%dT%H:%MZ")
        end = datetime.strptime(r["end"], "%Y-%m-%dT%H:%MZ")
        if cycle.hour or r["product"] == "refsct-full":
            continue
        for number in (1, 2):
            day = cycle + timedelta(hours=24 * number - 12)
            if start >= day and end <= day + timedelta(hours=24):
                groups[(r["product"], day, number, r["period"])].append(r)
    times, near = pair.strikes()
    rainy = pair.rainy_strikes()
    for (product, day, number, period), rows in groups.items():
        if len(rows) < (24 if product == "refsct-1hr" else 21):
            continue   # some windows missing: not scored
        a = day.replace(tzinfo=timezone.utc).timestamp()
        i, j = bisect.bisect_right(times, a), bisect.bisect_right(times, a + 86400)
        yield (product, day, number, period, max(float(r["probability"]) for r in rows),
               pair.is_event(sum(near[i:j]), any(t in rainy for t in times[i:j])))


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        pair.main()
    with open(pair.DATA / "pairs.csv") as f:
        pairs = list(csv.DictReader(f))

    # (window, forecast day, period) -> [(probability, observed, window id)]
    samples, nearby = defaultdict(list), Counter()
    names = {"refsct-1hr": "hour", "refsct-4hr": "4-hour", "refsct-full": "full-period"}
    for r in pairs:
        if r["forecast_day"]:
            key = (names[r["product"]], int(r["forecast_day"]), r["period"])
            probability = float(r["probability"])
            samples[key].append((probability, r["observed"] == "1", r["end"]))
            if r["nearby"] == "1":
                nearby[(key, probability >= pair.THRESHOLD)] += 1
    for product, day, number, period, probability, seen in day_rows(pairs):
        window = "day (max 1-hour)" if product == "refsct-1hr" else "day (max 4-hour)"
        samples[(window, number, period)].append((probability, seen, day))

    out = ["# Lightning bins", "",
           f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%MZ} by `bins.py`. "
           "Lightning = 2 or more strikes within 20 km, or a one-strike day with rain within an hour of it.", "",
           "Forecast runs that are not on disk and windows without enough detector data "
           "are left out, not counted as quiet.", "",
           "## Detector only: windows with lightning", ""]
    seen = observed()
    months = sorted(set().union(*seen.values()))
    rows = [[m, *(share(*seen[w][m]) for w in seen)] for m in months]
    rows.append(["**all**", *(share(sum(v[0] for v in seen[w].values()),
                                    sum(v[1] for v in seen[w].values())) for w in seen)])
    out += table(["month (UTC)", *seen], rows)

    out += ["", "## Forecast at or above 10% versus strike events", "",
            "Cycles overlap, so these counts are not independent. \"Nearby\" counts the "
            "false alarms and quiet windows where the detector still had 2+ strikes at "
            "any distance."]
    rows = []
    for key, found in sorted(samples.items()):
        tally = Counter(pair.score(p, o) for p, o, _ in found)
        hit, miss, false = tally["hit"], tally["miss"], tally["false alarm"]
        daymax = key[0].startswith("day")
        rows.append([*key, hit, miss, false, tally["correct quiet"],
                     share(hit, hit + miss), share(hit, hit + false),
                     "-" if daymax else nearby[(key, True)],
                     "-" if daymax else nearby[(key, False)]])
    out += [""] + table(["window", "forecast day", "period", "hit", "miss", "false alarm",
                         "correct quiet", "events that had >=10%", ">=10% that had an event",
                         "nearby false alarms", "nearby quiet"], rows)

    out += ["", "## All-day check", "",
            "Full-period >= 40% with no 1-hour value >= 20% inside the day, same cycle "
            "(thresholds in BOUNDS.md)."]
    hourly = defaultdict(list)
    for r in pairs:
        if r["product"] == "refsct-1hr":
            end = datetime.strptime(r["end"], "%Y-%m-%dT%H:%MZ")
            hourly[(r["cycle"], (end - timedelta(hours=12, seconds=1)).date())].append(
                float(r["probability"]))
    counts = defaultdict(lambda: [0, 0])
    for r in pairs:
        if r["product"] != "refsct-full" or not r["forecast_day"]:
            continue
        values = hourly[(r["cycle"], datetime.strptime(r["start"], "%Y-%m-%dT%H:%MZ").date())]
        if len(values) == 24 and float(r["probability"]) >= 40 and max(values) < 20:
            found = counts[(int(r["forecast_day"]), r["period"])]
            found[0] += r["observed"] == "1"
            found[1] += 1
    out += [""] + (table(["forecast day", "period", "times flagged, with an event"],
                         [[*k, share(*v)] for k, v in sorted(counts.items())])
                   if counts else ["No forecast has met the check yet."])

    out += ["", "## Reliability: forecast probability against actual rate", "",
            "A calibrated forecast has the two percentages match. Several cycles forecast "
            "the same window, so judge a row by its separate windows, not its forecasts."]
    for key, found in sorted(samples.items()):
        if key[0].startswith("day"):
            continue   # one maximum per day is not a probability for the day
        out += ["", f"### {key[0]}, forecast day {key[1]}, {key[2]}", ""]
        out += table(["forecast range", "forecasts", "separate windows",
                      "mean forecast", "actual rate"], reliability(found))

    text = "\n".join(out) + "\n"
    (pair.HERE / "BINS.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
