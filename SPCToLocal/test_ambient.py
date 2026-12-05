#!/usr/bin/env python3
"""Ambient history paging across outages. No network."""
import contextlib
import io
import sqlite3
import unittest

import fetch_ambient as f

DAY = f.DAY_MS


def server(times, page=3):
    """Like an API that only answers from within a day before endDate."""
    def fetch(end):
        end = max(times) if end is None else end
        rows = [t for t in sorted(times, reverse=True) if end - DAY < t <= end]
        return [{"dateutc": t} for t in rows[:page]]
    return fetch


class Gaps(unittest.TestCase):
    def sync(self, db, times):
        with contextlib.redirect_stdout(io.StringIO()):
            f.sync(db, server(times))
        return {r[0] for r in db.execute("SELECT dateutc FROM obs")}

    def test_backfill_and_catch_up_cross_an_outage(self):
        old = [100 * DAY + i * 1000 for i in range(8)]
        new = [105 * DAY + i * 1000 for i in range(8)]
        db = sqlite3.connect(":memory:")
        self.assertEqual(self.sync(db, old + new), set(old + new))
        later = [111 * DAY + i * 1000 for i in range(8)]
        newest = [117 * DAY + i * 1000 for i in range(4)]
        self.assertEqual(self.sync(db, old + new + later + newest),
                         set(old + new + later + newest))


if __name__ == "__main__":
    unittest.main()
