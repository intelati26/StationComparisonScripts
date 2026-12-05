#!/usr/bin/env python3
"""Tests for the day-note importer. Made-up notes only."""
import tempfile
import unittest
from pathlib import Path

import import_notes

NOTES = """
## 2026-12-03 13:24 -0600 | storm day 2026-12-03
d1: band split around us
d3: moved the 15% nearby
d-1: a tree fell
d4:

## 2026-12-04 03:00 -0600 | storm day 2026-12-03
d1: woken by a close strike
"""


class Notes(unittest.TestCase):
    def test_targets_and_storm_day(self):
        got = [(e["lead"], e["storm_day"], e["target"]) for e in import_notes.parse(NOTES)]
        self.assertEqual(got, [(1, "2026-12-03", "2026-12-03"),
                               (3, "2026-12-03", "2026-12-05"),
                               (-1, "2026-12-03", "2026-12-02"),
                               (1, "2026-12-03", "2026-12-03")])   # 3 AM: still the 3rd

    def test_bad_lines_are_kept(self):
        text = "stray\n## 2026-12-03 13:24 -0600\nd0: today?\nwrapped text\n## nonsense\nd1: x\n"
        got = [(e.get("error"), e.get("raw")) for e in import_notes.parse(text)]
        self.assertEqual([raw for _, raw in got],
                         ["stray", "d0: today?", "wrapped text", "## nonsense", "d1: x"])
        self.assertTrue(all(error for error, _ in got))

    def test_reimport_adds_only_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, store = Path(tmp) / "n.txt", Path(tmp) / "data/notes.jsonl"
            source.write_text(NOTES)
            self.assertEqual(len(import_notes.import_file(source, store)), 4)
            self.assertEqual(import_notes.import_file(source, store), [])
            source.write_text(NOTES.replace("a tree fell", "two trees fell"))
            self.assertEqual(len(import_notes.import_file(source, store)), 1)
            self.assertEqual(len(import_notes.load(store)), 5)   # the original stays


if __name__ == "__main__":
    unittest.main()
