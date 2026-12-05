#!/usr/bin/env python3
"""Copy hyperlocal's older station rows into data/station.db (safe to re-run).

They go in their own table, obs_hyperlocal, under their original field names, so
the source stays visible. The source database is opened read-only.
"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "hyperlocal" / "export" / "weather_archive_restored.db"
DB = HERE / "data" / "station.db"


def main():
    src = sqlite3.connect(f"file:{SOURCE}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    db = sqlite3.connect(DB)
    db.execute("CREATE TABLE IF NOT EXISTS obs_hyperlocal "
               "(dateutc INTEGER PRIMARY KEY, record TEXT NOT NULL)")
    before = db.total_changes
    db.executemany(
        "INSERT OR IGNORE INTO obs_hyperlocal VALUES (?, ?)",
        ((int(datetime.fromisoformat(r["timestamp"]).timestamp() * 1000),
          json.dumps(dict(r), sort_keys=True))
         for r in src.execute("SELECT * FROM station_obs")))
    db.commit()
    total = db.execute("SELECT COUNT(*) FROM obs_hyperlocal").fetchone()[0]
    print(f"imported {db.total_changes - before}; obs_hyperlocal holds {total}")


if __name__ == "__main__":
    main()
