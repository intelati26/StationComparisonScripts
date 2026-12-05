#!/usr/bin/env python3
"""Tests for the scoring rules in BOUNDS.md. Synthetic data only.

    python3 -m unittest -v
"""
import array
import contextlib
import csv
import ctypes
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import bins
import pair

NOON = int(datetime(2026, 6, 1, 12, tzinfo=timezone.utc).timestamp())


class Station(unittest.TestCase):
    """Each test gets its own empty data folder and station database."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        patch = mock.patch.object(pair, "DATA", self.data)
        patch.start()
        self.addCleanup(patch.stop)
        with contextlib.closing(sqlite3.connect(self.data / "station.db")) as db, db:
            for table in ("obs_hyperlocal", "obs"):
                db.execute(f"CREATE TABLE {table} (dateutc INTEGER PRIMARY KEY, record TEXT)")

    def add(self, rows, table="obs"):
        """rows: [(seconds, record)]"""
        with contextlib.closing(sqlite3.connect(self.data / "station.db")) as db, db:
            db.executemany(f"INSERT OR REPLACE INTO {table} VALUES (?, ?)",
                           [(t * 1000, json.dumps(r)) for t, r in rows])

    def series(self, counts, start=NOON, miles=5.0, rain=None):
        """5-minute rows from a list of daily lightning counter values."""
        self.add([(start + i * 300, {"lightning_day": n, "lightning_distance": miles,
                                     "dailyrainin": (rain or {}).get(i, 0.0)})
                  for i, n in enumerate(counts)])


class Rules(unittest.TestCase):
    def test_event_needs_two_strikes_or_a_rainy_one(self):
        self.assertTrue(pair.is_event(2, False))
        self.assertTrue(pair.is_event(1, True))
        self.assertFalse(pair.is_event(1, False))
        self.assertFalse(pair.is_event(0, True))

    def test_threshold_is_inclusive(self):
        self.assertEqual(pair.score(10.0, True), "hit")
        self.assertEqual(pair.score(10.0, False), "false alarm")
        self.assertEqual(pair.score(9.9, True), "miss")
        self.assertEqual(pair.score(9.9, False), "correct quiet")

    def test_reliability_groups(self):
        samples = [(9.9, False, "a"), (10.0, True, "a"), (19.0, False, "a"), (100.0, True, "b")]
        rows = {r[0]: r[1:] for r in bins.reliability(samples)}
        self.assertEqual(rows["5-10%"][0], 1)
        self.assertEqual(rows["10-20%"], [2, 1, "14%", "50%"])
        self.assertEqual(rows["70-100%"][0], 1)


class Strikes(Station):
    def test_counter_increase_and_midnight_reset(self):
        self.series([4, 6, 6, 1])
        self.assertEqual(pair.strikes()[1], [0, 2, 0, 1])

    def test_change_across_a_gap_is_not_placed(self):
        self.series([0])
        self.series([5, 6], start=NOON + 3600)
        self.assertEqual(pair.strikes()[1], [0, 0, 1])

    def test_distance_limit_is_20_km_in_miles(self):
        for i, miles in enumerate((12.43, 12.5, None)):
            self.series([0, 3], start=NOON + i * 3600, miles=miles)
        self.assertEqual([n for n in pair.strikes()[1] if n], [3])

    def test_direct_download_wins_over_import(self):
        self.add([(NOON, {"lightning_day": 0}), (NOON + 300, {"lightning_day": 9,
                  "lightning_distance": 1})], "obs_hyperlocal")
        self.series([0, 2])
        self.assertEqual(pair.strikes()[1], [0, 2])


class RainRule(Station):
    def test_lone_strike_with_rain_within_an_hour(self):
        self.series([0, 1] + [1] * 12, rain={13: 0.02})      # rain 60 min later
        self.assertEqual(pair.rainy_strikes(), {NOON + 300})

    def test_rain_too_late(self):
        self.series([0, 1] + [1] * 13, rain={14: 0.02})      # 65 min later
        self.assertEqual(pair.rainy_strikes(), set())

    def test_not_applied_when_the_day_has_more_strikes(self):
        self.series([0, 1, 1, 2], rain={1: 0.02})
        self.assertEqual(pair.rainy_strikes(), set())

    def test_convective_day_splits_at_12z(self):
        # one strike either side of 12Z: two one-strike days, so both qualify
        self.series([0, 1, 1, 2], start=NOON - 600, rain={1: 0.02})
        self.assertEqual(pair.rainy_strikes(), {NOON - 300, NOON + 300})


def blosc_pack(values, typecode):
    raw = array.array(typecode, values).tobytes()
    out = ctypes.create_string_buffer(len(raw) + 64)
    n = pair.blosc.blosc_compress(5, 1, array.array(typecode).itemsize,
                                  ctypes.c_size_t(len(raw)), raw, out, ctypes.c_size_t(len(out)))
    assert n > 0
    return out.raw[:n]


def make_store(root, ends, probabilities, chunk_size=1):
    """A one-cell refsct-1hr store; chunk_size > 1 mimics the April layout."""
    store = root / "refs/2026/06/01/refsct-1hr_20260601_1200.zarr"
    (store / "valid_time").mkdir(parents=True)
    (store / "thunder_prob").mkdir()
    (store / ".complete").write_text("{}")
    (store / "valid_time/.zarray").write_text(
        json.dumps({"shape": [len(ends)], "chunks": [chunk_size]}))
    for n in range(0, len(ends), chunk_size):
        part = ends[n:n + chunk_size]
        part += [0] * (chunk_size - len(part))
        (store / f"valid_time/{n // chunk_size}").write_bytes(blosc_pack(part, "d"))
    for i, p in enumerate(probabilities):
        (store / f"thunder_prob/{i}.0.0").write_bytes(blosc_pack([p], "f"))
    return store


class Pairing(Station):
    def test_both_valid_time_layouts(self):
        ends = [NOON + 3600, NOON + 7200, NOON + 10800]
        for size in (1, 60):
            store = make_store(self.data / str(size), list(ends), [1, 2, 3], size)
            self.assertEqual(pair.end_times(store), ends)

    def run_pairs(self):
        with mock.patch.object(pair, "station_point", return_value=(0, 0)), \
             mock.patch.object(pair, "nearest_cell", return_value=0), \
             contextlib.redirect_stdout(io.StringIO()):
            pair.main()
        with open(self.data / "pairs.csv") as f:
            return list(csv.DictReader(f))

    def test_empty_forecast_chunk_is_skipped(self):
        self.series([0] * 25)
        store = make_store(self.data, [NOON + 3600, NOON + 7200], [40, 40])
        (store / "thunder_prob/0.0.0").write_bytes(b"")
        self.assertEqual([r["end"][-6:] for r in self.run_pairs()], ["14:00Z"])

    def test_window_excludes_its_start_and_includes_its_end(self):
        counts = [0] * 25            # 12:00 to 14:00
        counts[12:] = [2] * 13       # two strikes in the row stamped 13:00
        self.series(counts)
        make_store(self.data, [NOON + 3600, NOON + 7200], [40, 40])
        first, second = self.run_pairs()
        self.assertEqual((first["strikes_20km"], first["result"]), ("2", "hit"))
        self.assertEqual((second["strikes_20km"], second["result"]), ("0", "false alarm"))
        self.assertEqual(first["lead_h"], "1")

    def test_full_period_runs_from_a_12z_start_to_the_next_12z(self):
        self.assertEqual(pair.window("refsct-full", NOON), (NOON, NOON + 86400))
        self.assertIsNone(pair.window("refsct-full", NOON + 3600))
        self.assertEqual(pair.window("refsct-4hr", NOON), (NOON - 14400, NOON))

    def test_forecast_days(self):
        day = lambda kind, a, b: pair.forecast_day(kind, 0, a * 3600, b * 3600)
        self.assertEqual([day("refsct-1hr", h - 1, h) for h in (3, 4, 27, 28, 51, 52)],
                         ["", 1, 1, 2, 2, ""])
        self.assertEqual((day("refsct-full", 12, 36), day("refsct-full", 36, 60)), (1, 2))

    def test_distant_strikes_mark_nearby_without_changing_the_result(self):
        self.series([0] + [3] * 12, miles=20.0)
        make_store(self.data, [NOON + 3600], [5])
        row = self.run_pairs()[0]
        self.assertEqual((row["result"], row["nearby"]), ("correct quiet", "1"))

    def test_window_with_missing_data_is_not_scored(self):
        self.series([0] * 13)        # first hour complete
        self.series([0] * 5, start=NOON + 3900)
        make_store(self.data, [NOON + 3600, NOON + 7200], [5, 5])
        self.assertEqual([r["end"][-6:] for r in self.run_pairs()], ["13:00Z"])


if __name__ == "__main__":
    unittest.main()
