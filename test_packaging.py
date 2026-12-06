"""Smoke-test an installed wheel or sdist using the standard adapter.

Run with python -I test_packaging.py after installing the package.
"""
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import closing

import sqlite3ttl


class PackageTest(unittest.TestCase):
    def test_install_and_load(self):
        self.assertEqual(sqlite3ttl.__version__, "0.4.0")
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
                self.assertEqual(db.execute("SELECT ttl_validate()").fetchone()[0], "[]")
                db.execute("SELECT ttl_config('audit',1)")
                db.execute("SELECT ttl_config('audit_retention_seconds',0)")
                db.execute("ALTER TABLE t ADD COLUMN value TEXT")
                self.assertIn('"warning"', db.execute("SELECT ttl_validate()").fetchone()[0])
                db.execute("SELECT ttl_accept_schema('t')")
                with db:
                    db.execute("INSERT INTO t(id) VALUES (1)")
                    db.execute("SELECT ttl_set('t', 1, 60)")
                    self.assertIs(sqlite3ttl.is_alive(db, "t", 1), True)
                    self.assertIsInstance(sqlite3ttl.expires_at(db, "t", 1), int)
                    db.execute("SELECT ttl_set('t', 1, 0)")
                    self.assertIs(sqlite3ttl.is_alive(db, "t", 1), False)
                    self.assertIsInstance(sqlite3ttl.expires_at(db, "t", 1), int)
                self.assertIs(sqlite3ttl.is_alive(db, "t", 999), False)
                self.assertIsNone(sqlite3ttl.expires_at(db, "t", 999))
                with db:
                    db.execute("INSERT INTO t(id) VALUES (2)")
                    self.assertIs(sqlite3ttl.is_alive(db, "t", 2), True)
                    self.assertIsNone(sqlite3ttl.expires_at(db, "t", 2))
                    db.execute("DELETE FROM t WHERE id=2")
                db.row_factory = lambda cur, row: {"value": row[0]}
                self.assertIs(sqlite3ttl.is_alive(db, "t", 999), False)
                self.assertIsNone(sqlite3ttl.expires_at(db, "t", 999))
                db.row_factory = None
                end = time.monotonic() + 4
                while db.execute("SELECT COUNT(*) FROM t").fetchone()[0]:
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.05)
                self.assertEqual(db.execute("SELECT table_name,row_id FROM _ttl_audit").fetchall(), [('t',1)])
            finally:
                db.close()


    @unittest.skipUnless(sys.platform == "win32", "Native DLL lifecycle coverage on Windows")
    def test_native_windows_suite(self):
        # Run the native demo and lifecycle suite against the DLL from the
        # installed wheel, isolated from any source-directory package shadowing.
        source = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            for name in ("demo.py", "test_ttl.py"):
                shutil.copy2(source / name, path)
            shutil.copy2(sqlite3ttl._extension_path(), path)
            subprocess.run([sys.executable, "-m", "unittest", "-v", "test_ttl"],
                           cwd=path, check=True)


if __name__ == "__main__":
    unittest.main()
