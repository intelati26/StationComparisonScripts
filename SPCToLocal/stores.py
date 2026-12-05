#!/usr/bin/env python3
"""Saved REFS stores, either as folders or packed one tar per model run.

    python3 stores.py --pack    pack every settled run still held as folders

A packed run is data/refs/YYYY/MM/DD/run_HH.tar (uncompressed, file bytes
unchanged), holding that run's NAME.zarr/ folders. The archiver packs a run once
every store in it is complete and settled. Readers use stores() and treat a
store like a folder path, packed or not.
"""
import argparse
import fcntl
import json
import shutil
import tarfile
import time
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

SETTLE = timedelta(hours=36)   # same meaning as in archive_refs.py
Stat = namedtuple("Stat", "st_size st_mtime")
_indexes = {}   # tar path: (its size and mtime, {member name: TarInfo})


def tar_for(day, store):
    """The run tar that would hold NAME.zarr (name ends _YYYYMMDD_HHMM.zarr)."""
    return day / f"run_{store[-9:-7]}.tar"


def index(path):
    try:
        found = path.stat()
    except FileNotFoundError:
        return {}
    key = (found.st_size, found.st_mtime_ns)
    if path not in _indexes or _indexes[path][0] != key:
        with tarfile.open(path, "r:") as tar:
            _indexes[path] = key, {m.name: m for m in tar if m.isfile()}
    return _indexes[path][1]


class Entry:
    """A store, or a file in one. Looks in the run tar first, then on disk."""

    def __init__(self, day, store, parts=()):
        self.day, self.store, self.parts = day, store, tuple(parts)

    def __truediv__(self, more):
        return Entry(self.day, self.store, self.parts + Path(more).parts)

    @property
    def name(self):
        return self.parts[-1] if self.parts else self.store

    @property
    def parent(self):
        return Entry(self.day, self.store, self.parts[:-1])

    @property
    def folder(self):
        return self.day.joinpath(self.store, *self.parts)

    def member(self):
        return index(tar_for(self.day, self.store)).get("/".join((self.store, *self.parts)))

    def is_file(self):
        # looked at twice: it may be packed between the first two looks
        return self.member() is not None or self.folder.is_file() or self.member() is not None

    def exists(self):
        if self.member() is not None or self.folder.exists():
            return True
        prefix = "/".join((self.store, *self.parts)) + "/"
        return (any(n.startswith(prefix) for n in index(tar_for(self.day, self.store)))
                or self.member() is not None)

    def stat(self):
        m = self.member()
        if m is None:
            try:
                found = self.folder.stat()
                return Stat(found.st_size, found.st_mtime)
            except FileNotFoundError:   # packed between the two looks
                m = self.member()
                if m is None:
                    raise
        return Stat(m.size, m.mtime)

    def read_bytes(self):
        m = self.member()
        if m is None:
            try:
                return self.folder.read_bytes()
            except FileNotFoundError:   # packed between the two looks
                m = self.member()
                if m is None:
                    raise
        with open(tar_for(self.day, self.store), "rb") as f:
            f.seek(m.offset_data)
            data = f.read(m.size)
        if len(data) != m.size:
            raise OSError(f"cut off: {tar_for(self.day, self.store)}")
        return data

    def read_text(self):
        return self.read_bytes().decode()


def stores(root):
    """Every saved store under data/refs, in date then name order."""
    found = {}
    for path in root.glob("*/*/*/*.zarr"):
        found[path.parent, path.name] = Entry(path.parent, path.name)
    for tar in root.glob("*/*/*/run_*.tar"):
        for name in index(tar):
            store = name.split("/", 1)[0]
            found[tar.parent, store] = Entry(tar.parent, store)
    return [found[k] for k in sorted(found)]


def packed(day, store):
    return (store + "/.complete") in index(tar_for(day, store))


def settled(folder, cycle):
    """Complete, nothing half written, and checked after the run could still grow."""
    done = folder / ".complete"
    if not done.is_file() or any(folder.rglob("*.part")):
        return False
    info = json.loads(done.read_text())
    return datetime.fromisoformat(info.get("checked_utc", info["fetched_utc"])) - cycle >= SETTLE


def pack_run(root, cycle):
    """Pack one run's folders. Return the number of files packed (0 if not ready).

    The folders are removed only after every file has been read back from the tar
    and compared byte for byte.
    """
    day = root / f"{cycle:%Y/%m/%d}"
    folders = sorted(day.glob(f"*_{cycle:%Y%m%d_%H}00.zarr"))
    target = day / f"run_{cycle:%H}.tar"
    if not folders or target.exists() or not all(settled(f, cycle) for f in folders):
        return 0
    files = sorted(p for f in folders for p in f.rglob("*") if p.is_file())
    part = target.with_name(target.name + ".part")
    with tarfile.open(part, "w:", format=tarfile.GNU_FORMAT) as tar:
        for p in files:
            tar.add(p, p.relative_to(day).as_posix(), recursive=False)
    with tarfile.open(part, "r:") as tar:
        members = {m.name: m for m in tar}
        if sorted(members) != sorted(p.relative_to(day).as_posix() for p in files):
            raise OSError(f"{part} does not hold the same files")
        for p in files:
            if tar.extractfile(members[p.relative_to(day).as_posix()]).read() != p.read_bytes():
                raise OSError(f"{part} differs at {p}")
    part.replace(target)
    for folder in folders:
        shutil.rmtree(folder)
    return len(files)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pack", action="store_true", required=True)
    ap.add_argument("--before", help="only runs before this date, YYYY-MM-DD, without taking the "
                    "archiver's lock: use only when no archiver is working on those dates")
    args = ap.parse_args()
    root = Path(__file__).resolve().parent / "data" / "refs"
    lock = open(root / ".lock", "w")
    cycles = {datetime.strptime(p.name[-18:-5], "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
              for p in root.glob("*/*/*/*.zarr")}
    if args.before:
        cycles = {c for c in cycles if f"{c:%Y-%m-%d}" < args.before}
    runs = files = 0
    failed = 0
    for cycle in sorted(cycles):
        if not args.before:
            fcntl.flock(lock, fcntl.LOCK_EX)   # shared with the archiver: held for one run only
        try:
            n = pack_run(root, cycle)
        except (OSError, ValueError, KeyError) as e:
            print(f"{cycle:%Y-%m-%d %H}Z not packed, folders kept: {e}", flush=True)
            n, failed = 0, failed + 1
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        runs, files = runs + bool(n), files + n
        if not args.before:
            time.sleep(0.2)   # let a waiting archiver go
    print(f"packed {runs} runs, {files} files, {failed} failed")


if __name__ == "__main__":
    main()
