#!/usr/bin/env python3
"""Tests for packing runs into tars. Synthetic data only."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import archive_refs
import stores

CYCLE = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
NAME = "refsct-1hr_20260601_1200.zarr"


class Packing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.day = self.root / "2026/06/01"

    def make(self, name=NAME, age=timedelta(days=3), done=True):
        store = self.day / name
        (store / "thunder_prob").mkdir(parents=True)
        (store / "thunder_prob/0.0.0").write_bytes(b"x" * 700)
        (store / "thunder_prob/1.0.0").write_bytes(b"")
        if done:
            (store / ".complete").write_text(json.dumps(
                {"fetched_utc": (CYCLE + age).isoformat(), "missing": []}))
        return store

    def test_packed_run_reads_the_same_and_folders_go(self):
        self.make()
        self.make("grefs-4hr_20260601_1200.zarr")
        before = stores.stores(self.root)
        self.assertEqual(stores.pack_run(self.root, CYCLE), 6)
        self.assertEqual(list(self.day.iterdir()), [self.day / "run_12.tar"])
        after = stores.stores(self.root)
        self.assertEqual([s.name for s in after], [s.name for s in before])
        for store in (before[1], after[1]):   # a handle taken before packing still works
            field = store / "thunder_prob" / "0.0.0"
            self.assertEqual((field.read_bytes(), field.stat().st_size), (b"x" * 700, 700))
            self.assertTrue((store / "thunder_prob/1.0.0").is_file())
            self.assertTrue((store / "thunder_prob").exists())
            self.assertFalse((store / "thunder_prob/9.0.0").exists())
        with self.assertRaises(FileNotFoundError):
            (after[1] / "nothing").read_bytes()

    def test_unsettled_unfinished_or_half_written_runs_stay_folders(self):
        for kwargs, extra in (({"age": timedelta(hours=10)}, None), ({"done": False}, None),
                              ({}, "thunder_prob/2.0.0.part")):
            with self.subTest(kwargs=kwargs, extra=extra):
                self.setUp()
                self.make("refsct-4hr_20260601_1200.zarr")
                store = self.make(**kwargs)
                if extra:
                    (store / extra).write_bytes(b"half")
                self.assertEqual(stores.pack_run(self.root, CYCLE), 0)
                self.assertTrue(store.is_dir())

    def test_a_bad_tar_keeps_the_folders(self):
        store = self.make()
        with mock.patch("tarfile.TarFile.extractfile") as read:
            read.return_value.read.return_value = b"wrong"
            with self.assertRaises(OSError):
                stores.pack_run(self.root, CYCLE)
        self.assertTrue(store.is_dir())
        self.assertFalse((self.day / "run_12.tar").exists())

    def test_the_archiver_asks_nothing_for_a_packed_store(self):
        self.make()
        stores.pack_run(self.root, CYCLE)
        with mock.patch.object(archive_refs, "ROOT", self.root), \
             mock.patch.object(archive_refs, "get", side_effect=AssertionError("asked")):
            self.assertEqual(archive_refs.mirror("refsct-1hr", CYCLE, None), "have")


if __name__ == "__main__":
    unittest.main()
