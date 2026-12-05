#!/usr/bin/env python3
"""Import a day-notes text file (written by note.sh) into data/notes.jsonl.

    python3 import_notes.py            every *.txt in notes_inbox/
    python3 import_notes.py PATH       one file, or every *.txt in a folder

The file looks like:

    ## 2026-12-03 13:24 -0600 | storm day 2026-12-03
    d1: band split around us

Append-only: lines already stored are skipped, so the whole file can be given
every time. An edited line becomes a new entry. A line that does not parse is
stored with an "error" field and listed, never dropped.
"""
import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pair

HEADER = re.compile(r"^## (\d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{4})\b")
LINE = re.compile(r"^d(-?\d):\s*(.*)$")
LEADS = {-2, -1, 1, 2, 3, 4, 5, 6, 7, 8}


def parse(text):
    """One entry per filled line."""
    written = None
    for raw in text.splitlines():
        line = raw.strip()
        header = HEADER.match(line)
        if header:
            try:
                written = datetime.strptime(header[1], "%Y-%m-%d %H:%M %z")
            except ValueError:
                written = None
                yield {"error": "bad header date", "raw": line}
            continue
        if line.startswith("## "):
            written = None
        if not line or line.startswith("#") and not line.startswith("## "):
            continue
        m = LINE.match(line)
        if m and not m[2]:
            continue   # an empty day header
        if not (written and m and int(m[1]) in LEADS):
            entry = {"error": "not a note line", "raw": line}
            if written:
                entry["written"] = written.isoformat()
            yield entry
            continue
        lead = int(m[1])
        # the storm day is 12Z to 12Z, whatever the local clock says
        storm = (written.astimezone(timezone.utc) - timedelta(hours=12)).date()
        target = storm + timedelta(days=lead - 1 if lead > 0 else lead)
        yield {"written": written.isoformat(), "storm_day": storm.isoformat(),
               "lead": lead, "target": target.isoformat(), "text": m[2]}


def key(entry):
    return tuple(entry.get(k) for k in ("written", "lead", "text", "raw"))


def load(store):
    if not store.exists():
        return []
    return [json.loads(l) for l in store.read_text(encoding="utf-8").splitlines() if l]


def import_file(source, store):
    """Append the new entries of source to store and return them."""
    seen = {key(e) for e in load(store)}
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    new = []
    for entry in parse(source.read_text(encoding="utf-8")):
        if key(entry) not in seen:
            seen.add(key(entry))
            new.append({**entry, "imported": stamp})
    if new:
        store.parent.mkdir(parents=True, exist_ok=True)
        with open(store, "a", encoding="utf-8") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in new)
    return new


def sources(path):
    return sorted(path.glob("*.txt")) if path.is_dir() else [path]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", type=Path, nargs="?", default=pair.HERE / "notes_inbox")
    args = ap.parse_args()
    new = [e for source in sources(args.path)
           for e in import_file(source, pair.DATA / "notes.jsonl")]
    bad = [e for e in new if "error" in e]
    print(f"{len(new) - len(bad)} new notes, {len(bad)} lines not understood")
    for e in bad:
        print(f"  {e['error']}: {e['raw']}")


if __name__ == "__main__":
    main()
