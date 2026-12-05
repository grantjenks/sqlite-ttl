"""Tests of Python opt-in guarded query admission and native-worker CLI."""
import contextlib
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import sqlite3ttl
from sqlite3ttl.guard import GuardedCursor, TTLUnavailableError, guarded_connect


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError("condition was not met within timeout")


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.tmp.name) / "guard.db"
        with contextlib.closing(sqlite3.connect(self.path)) as setup:
            sqlite3ttl.load(setup)
            setup.execute("CREATE TABLE records (id INTEGER PRIMARY KEY)")
            setup.execute("SELECT ttl_enable('records')")
            with setup:
                setup.execute("INSERT INTO records VALUES (1)")

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def healthy_status():
        return {"worker": "running", "last_check": str(int(time.time())),
                "last_rc": "0", "next_expiry": "none", "overdue_seconds": "0"}

    def test_query_admission_and_cursor(self):
        with contextlib.closing(guarded_connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT * FROM records").fetchall(), [(1,)])
            self.assertIsInstance(db.cursor(), GuardedCursor)
            with self.assertRaises(TypeError):
                db.cursor(sqlite3.Cursor)
            with patch.object(db, "maintenance_status", return_value={"worker": "stopped"}):
                for run in (
                    lambda: db.execute("SELECT * FROM records"),
                    lambda: db.execute("BEGIN"),
                    lambda: db.executemany("INSERT INTO records VALUES (?)", [(2,)]),
                    lambda: db.executescript("INSERT INTO records VALUES (3);"),
                    lambda: db.cursor().execute("SELECT * FROM records"),
                ):
                    with self.assertRaises(TTLUnavailableError):
                        run()
                # Never prevent explicit recovery or releasing locks.
                db.rollback()
                db.commit()
            self.assertEqual(db.execute("SELECT * FROM records").fetchall(), [(1,)])

    def test_incomplete_stale_and_overdue(self):
        with contextlib.closing(guarded_connect(self.path, max_lag_seconds=0)) as db:
            for updates in (
                {"last_check": "0"}, {"last_check": str(int(time.time()) - 30)},
                {"last_rc": "19"}, {"overdue_seconds": "2"}, {"metadata_rc": "1"},
                {"overdue_seconds": "not a number"},
            ):
                status = self.healthy_status()
                status.update(updates)
                with patch.object(db, "maintenance_status", return_value=status):
                    with self.assertRaises(TTLUnavailableError):
                        db.execute("SELECT * FROM records")

    def test_wait_then_continue(self):
        with contextlib.closing(guarded_connect(self.path, on_stale="wait")) as db:
            with patch.object(db, "maintenance_status",
                              side_effect=[{"worker": "not-running"}, self.healthy_status()]):
                self.assertEqual(db.execute("SELECT * FROM records").fetchone(), (1,))

    def test_wait_never_inside_transaction(self):
        with contextlib.closing(guarded_connect(self.path, on_stale="wait")) as db:
            db.execute("BEGIN")
            with patch.object(db, "maintenance_status", return_value={"worker": "stopped"}):
                started = time.monotonic()
                with self.assertRaises(TTLUnavailableError):
                    db.execute("SELECT * FROM records")
                self.assertLess(time.monotonic() - started, .5)
            db.rollback()

    def test_real_worker_failure_and_recovery(self):
        with contextlib.closing(guarded_connect(self.path, max_lag_seconds=0)) as guard:
            with contextlib.closing(sqlite3.connect(self.path)) as raw:
                sqlite3ttl.load(raw)
                raw.execute("CREATE TRIGGER prevent_delete BEFORE DELETE ON records "
                            "BEGIN SELECT RAISE(IGNORE); END")
                raw.execute("SELECT ttl_set('records', 1, 0)")
                wait_until(lambda: int(guard.maintenance_status().get("last_rc", 0)) != 0)
                with self.assertRaises(TTLUnavailableError):
                    guard.execute("SELECT * FROM records")
                raw.execute("DROP TRIGGER prevent_delete")
                wait_until(lambda: guard.maintenance_status().get("next_expiry") == "none"
                           and guard.maintenance_status().get("last_rc") == "0")
                self.assertEqual(guard.execute("SELECT * FROM records").fetchall(), [])

    def test_standalone_worker_and_shutdown(self):
        with contextlib.closing(sqlite3.connect(self.path)) as raw:
            sqlite3ttl.load(raw)
            # Set an expiry well enough into the future that closing the native
            # connection is guaranteed to precede expiration.
            raw.execute("SELECT ttl_set('records',1,2)")
        # Let the deadline pass with no participating connection; no cleanup.
        time.sleep(3)
        with contextlib.closing(sqlite3.connect(self.path)) as raw:
            self.assertEqual(raw.execute("SELECT * FROM records").fetchall(), [(1,)])
            proc = subprocess.Popen(
                [sys.executable, "-I", "-m", "sqlite3ttl", str(self.path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                wait_until(lambda: raw.execute("SELECT * FROM records").fetchall() == [])
            finally:
                proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            # TerminateProcess is abrupt on Windows (unlike POSIX SIGTERM).
            # Ctrl+C/Ctrl+Break in a real console uses the CLI signal handler.
            if sys.platform != "win32":
                self.assertEqual(proc.returncode, 0, stderr)
            self.assertIn("Maintaining", stdout)


if __name__ == "__main__":
    unittest.main()
