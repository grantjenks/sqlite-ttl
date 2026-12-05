"""Measure native soft-TTL overhead using stock sqlite3; no third-party packages.

Run after building the extension:
    python benchmark.py --rows 2000 --reads 100000

Results are illustrative and machine-specific. The read paths use the same
indexed SQL statements; scheduling includes SQLite/API/validation/trigger
work in a single transaction, and expiration includes the worker polling
interval. All data lives in a disposable temporary directory.
"""

import argparse
from pathlib import Path
import random
import sqlite3
import statistics
import tempfile
import time

from demo import connect


def rate(count, elapsed):
    return f"{count / elapsed:,.0f}/s ({elapsed:.3f}s)"


def timed(fn):
    start = time.perf_counter()
    result = fn()
    return time.perf_counter() - start, result


def read_batch(db, name, keys):
    sql = f"SELECT value FROM {name} WHERE id = ?"
    for key in keys:
        db.execute(sql, (key,)).fetchone()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=2000)
    parser.add_argument("--reads", type=int, default=100000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if min(args.rows, args.reads, args.repeats) < 1:
        parser.error("counts must be positive")

    with tempfile.TemporaryDirectory(prefix="sqlite-ttl-bench-") as directory:
        db = connect(Path(directory) / "benchmark.db")
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE plain(id INTEGER PRIMARY KEY, value TEXT)")
            db.execute("CREATE TABLE protected(id INTEGER PRIMARY KEY, value TEXT)")
            db.execute("SELECT ttl_enable('protected')")
            rows = [(i, "value") for i in range(args.rows)]
            randomizer = random.Random(42)
            keys = [randomizer.randrange(args.rows) for _ in range(args.reads)]
            with db:
                plain_write, _ = timed(lambda: db.executemany(
                    "INSERT INTO plain VALUES (?, ?)", rows))
                protected_write, _ = timed(lambda: db.executemany(
                    "INSERT INTO protected VALUES (?, ?)", rows))
            # Warm all pages and the statement cache before timed reads.
            read_batch(db, "plain", keys[:1000])
            read_batch(db, "protected", keys[:1000])
            times = {"plain": [], "protected": []}
            for repeat in range(args.repeats):
                # Alternate to reduce bias from test ordering.
                names = ("plain", "protected") if repeat % 2 == 0 else ("protected", "plain")
                for name in names:
                    elapsed, _ = timed(lambda: read_batch(db, name, keys))
                    times[name].append(elapsed)
            plain_read = statistics.median(times["plain"])
            protected_read = statistics.median(times["protected"])
            db.execute("BEGIN IMMEDIATE")
            try:
                schedule_start = time.perf_counter()
                for i in range(args.rows):
                    db.execute("SELECT ttl_set('protected', ?, 0)", (i,)).fetchone()
                scheduling = time.perf_counter() - schedule_start
                # Expiration is visible only after the scheduling commit.
                db.commit()
                expiry_start = time.perf_counter()
            finally:
                if db.in_transaction:
                    db.rollback()
            deadline = expiry_start + max(30, args.rows / 20)
            while True:
                remaining = db.execute("SELECT count(*) FROM protected").fetchone()[0]
                if not remaining:
                    break
                if time.perf_counter() > deadline:
                    raise RuntimeError(f"{remaining} rows remain: " +
                                       str(db.execute("SELECT ttl_status()").fetchone()))
                time.sleep(.02)
            expiration = time.perf_counter() - expiry_start
            assert db.execute("SELECT count(*) FROM plain").fetchone()[0] == args.rows
            print(f"SQLite {sqlite3.sqlite_version}, {args.rows:,} rows; {args.reads:,} reads per sample")
            print(f"Ordinary inserts:       {rate(args.rows, plain_write)}")
            print(f"Registered inserts:     {rate(args.rows, protected_write)}")
            print(f"Ordinary indexed reads: {rate(args.reads, plain_read)}")
            print(f"TTL indexed reads:      {rate(args.reads, protected_read)}")
            print(f"Read time ratio (registered/plain): {protected_read / plain_read:.3f}x")
            print(f"TTL scheduling:         {rate(args.rows, scheduling)}")
            print(f"Automatic expiration:   {rate(args.rows, expiration)}")
            print(db.execute("SELECT ttl_status()").fetchone()[0])
        finally:
            db.close()


if __name__ == "__main__":
    main()
