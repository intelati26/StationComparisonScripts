#!/usr/bin/env python3
"""GLM backfill waits and retries. No network."""
import contextlib
import io
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import glm_backfill as b


class Backoff(unittest.TestCase):
    def run_main(self, failing):
        """Run one day where the first `failing` saves raise. Return (waits, hours saved, exit)."""
        waits, saved, calls = [], [], []

        def save(hour, started):
            calls.append(hour)
            if len(calls) <= failing:
                raise OSError("network")
            saved.append(hour)
            return 1

        with tempfile.TemporaryDirectory() as folder, \
             mock.patch.object(b.pair, "DATA", Path(folder)), \
             mock.patch.object(b, "HOURS", Path(folder) / "hours"), \
             mock.patch.object(b, "queue", return_value=[(3, date(2026, 1, 1))]), \
             mock.patch.object(b, "start_hour", return_value=[]), \
             mock.patch.object(b, "save_hour", side_effect=save), \
             mock.patch.object(b, "summarize"), \
             mock.patch.object(b.shutil, "disk_usage", return_value=mock.Mock(free=1e12)), \
             mock.patch.object(b.time, "sleep", side_effect=waits.append), \
             mock.patch.object(sys, "argv", ["glm_backfill.py", "--all"]), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                b.main()
                stopped = None
            except SystemExit as e:
                stopped = str(e)
        return waits, saved, stopped

    def test_waits_grow_and_the_same_hour_is_retried(self):
        waits, saved, stopped = self.run_main(failing=7)
        self.assertEqual(waits, [30, 60, 120, 240, 480, 900, 900])
        self.assertEqual((len(saved), saved[0].hour, stopped), (24, 12, None))

    def test_gives_up_when_the_waits_run_out(self):
        waits, saved, stopped = self.run_main(failing=100)
        self.assertEqual((waits, saved), (list(b.WAITS), []))
        self.assertIn("repeated failures", stopped)


if __name__ == "__main__":
    unittest.main()
