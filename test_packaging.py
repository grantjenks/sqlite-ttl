"""Smoke-test an installed wheel or sdist using the standard adapter.

Run with python -I test_packaging.py after installing the package.
"""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import closing

import sqlite3ttl


class PackageTest(unittest.TestCase):
    def test_install_and_load(self):
        self.assertEqual(sqlite3ttl.__version__, "0.1.0b0")
        with closing(sqlite3.connect(":memory:")) as unregistered:
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such function"):
                unregistered.execute("SELECT ttl_status()")
            sqlite3ttl.load(unregistered)
            self.assertEqual(unregistered.execute("SELECT ttl_status()").fetchone()[0], "not running")

        sqlite3ttl.install()
        sqlite3ttl.install()  # idempotent, not an import-time side effect
        with tempfile.TemporaryDirectory() as tmp:
            db = sqlite3.connect(Path(tmp) / "db")
            try:
                db.execute("CREATE TABLE t(id INTEGER PRIMARY KEY)")
                db.execute("SELECT ttl_enable('t')")
                with db:
                    db.execute("INSERT INTO t VALUES (1)")
                    db.execute("SELECT ttl_set('t', 1, 1)")
                end = time.monotonic() + 4
                while db.execute("SELECT COUNT(*) FROM t").fetchone()[0]:
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.05)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
