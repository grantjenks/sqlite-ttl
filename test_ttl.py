import pathlib
import json
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from demo import connect

class TTLTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.tmp.name) / "test.db"
        self.db = connect(self.path)
        self.db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT UNIQUE)")
        self.db.execute("SELECT ttl_enable('items')")
        self.add(1, "one")
        self.add(2, "two")
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def add(self, id, value):
        self.db.execute("INSERT INTO items VALUES (?,?)", (id, value))

    def set(self, id, ttl):
        self.db.execute("SELECT ttl_set('items',?,?)", (id, ttl))

    def eventually(self, ids, db=None):
        db = db or self.db
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            actual = db.execute("SELECT id FROM items ORDER BY id").fetchall()
            if actual == [(id,) for id in ids]:
                return
            time.sleep(.05)
        self.fail(f"expected {ids}, got {actual}")

    def wait_until(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.05)
        self.fail("condition was not satisfied before timeout")

    def status(self):
        return dict(part.split("=", 1) for part in self.db.execute(
            "SELECT ttl_status()").fetchone()[0].split() if "=" in part)

    def run_child(self, script):
        # subprocess exec: do not fork and use an inherited SQLite connection.
        subprocess.run([sys.executable, "-c", script, str(self.path)],
                       cwd=pathlib.Path(__file__).resolve().parent, check=True,
                       timeout=15)

    def test_lookup_semantics(self):
        def lookup(key):
            return self.db.execute(
                "SELECT ttl_is_alive('items',?), ttl_expires_at('items',?)",
                (key, key)).fetchone()

        self.assertEqual(lookup(1), (1, None))
        self.assertEqual(lookup(999), (0, None))
        self.db.execute("BEGIN")
        self.set(1, 60)
        future = self.db.execute("SELECT expires_at FROM _ttl_entries").fetchone()[0]
        self.assertEqual(lookup(1), (1, future))
        self.set(1, 0)
        due = self.db.execute("SELECT expires_at FROM _ttl_entries").fetchone()[0]
        self.assertEqual(lookup(1), (0, due))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM items WHERE id=1").fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            "SELECT id FROM items WHERE ttl_is_alive('items',id)").fetchall(), [(2,)])
        self.db.execute("UPDATE items SET value='updated' WHERE ttl_is_alive('items',id)")
        self.assertEqual(self.db.execute(
            "SELECT value FROM items WHERE id=2").fetchone()[0], "updated")
        self.db.execute("SELECT ttl_clear('items',1)")
        self.assertEqual(lookup(1), (1, None))
        self.set(1, -1)
        self.assertEqual(lookup(1)[0], 0)
        self.db.rollback()
        self.assertEqual(lookup(1), (1, None))
        self.db.execute("SELECT ttl_set('items',1,0)")
        self.eventually([2])
        self.assertEqual(lookup(1), (0, None))

    def test_lookup_validates_identity_and_key_type(self):
        db = self.db
        db.execute("CREATE TABLE txt(id TEXT PRIMARY KEY COLLATE NOCASE)")
        db.execute("SELECT ttl_enable('txt')")
        db.execute("CREATE TABLE blobs(id BLOB PRIMARY KEY)")
        db.execute("SELECT ttl_enable('blobs')")
        with db:
            db.execute("INSERT INTO txt VALUES ('001'),('1'),('Alpha')")
            db.execute("INSERT INTO blobs VALUES (?)", (b'123',))
            db.execute("SELECT ttl_set('txt','001',60)")
            db.execute("SELECT ttl_set('txt','alpha',60)")
            db.execute("SELECT ttl_set('blobs',?,60)", (b'123',))
        self.assertIsNotNone(db.execute(
            "SELECT ttl_expires_at('txt','001')").fetchone()[0])
        self.assertIsNone(db.execute(
            "SELECT ttl_expires_at('txt',1)").fetchone()[0])
        self.assertIsNotNone(db.execute(
            "SELECT ttl_expires_at('txt','ALPHA')").fetchone()[0])
        self.assertEqual(db.execute(
            "SELECT ttl_is_alive('blobs',?), ttl_is_alive('blobs','123')",
            (b'123',)).fetchone(), (1, 0))
        self.assertIsNotNone(db.execute(
            "SELECT ttl_expires_at('blobs',?)", (b'123',)).fetchone()[0])
        db.execute("CREATE TABLE unregistered(id INTEGER PRIMARY KEY)")
        for sql in ("SELECT ttl_is_alive('unregistered',1)",
                    "SELECT ttl_expires_at('items',NULL)",
                    "SELECT ttl_is_alive('items',1.0)"):
            with self.assertRaises(sqlite3.Error):
                db.execute(sql)
        db.execute("DROP TABLE txt")
        db.execute("CREATE TABLE txt(id TEXT PRIMARY KEY)")
        for fn in ("ttl_is_alive", "ttl_expires_at"):
            with self.assertRaises(sqlite3.Error):
                db.execute(f"SELECT {fn}('txt','001')")

    def test_lookup_readonly_snapshot(self):
        # A read-only connection has no worker but retains TTL metadata and
        # row data in its own read transaction, regardless of current writes.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.set(1, 60)
        read = sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)
        read.enable_load_extension(True)
        from demo import EXTENSION
        read.load_extension(str(EXTENSION))
        try:
            read.execute("BEGIN")
            old = read.execute("SELECT ttl_expires_at('items',1)").fetchone()[0]
            self.db.execute("SELECT ttl_clear('items',1)")
            self.assertEqual(read.execute(
                "SELECT ttl_expires_at('items',1)").fetchone()[0], old)
            read.rollback()
            self.assertEqual(read.execute(
                "SELECT ttl_expires_at('items',1)").fetchone()[0],None)
        finally:
            read.close()

    def test_schema_validation_and_acceptance(self):
        self.assertEqual(json.loads(self.db.execute("SELECT ttl_validate()").fetchone()[0]), [])
        self.db.execute("ALTER TABLE items ADD COLUMN extra TEXT")
        result = json.loads(self.db.execute("SELECT ttl_validate()").fetchone()[0])
        self.assertEqual([(r["table"], r["status"]) for r in result], [("items", "warning")])
        self.set(1, 60)
        deadline = self.db.execute("SELECT expires_at FROM _ttl_entries").fetchone()
        self.db.execute("SELECT ttl_accept_schema('items')")
        self.assertEqual(self.db.execute("SELECT expires_at FROM _ttl_entries").fetchone(), deadline)
        self.assertEqual(self.db.execute("SELECT ttl_validate()").fetchone()[0], "[]")
        self.db.commit()
        token, = self.db.execute("SELECT token FROM _ttl_tables").fetchone()
        self.db.execute(f'DROP TRIGGER "{token}_d"')
        self.db.execute(f'CREATE TRIGGER "{token}_d" AFTER DELETE ON items BEGIN SELECT 1; END')
        self.db.commit()
        result = json.loads(self.db.execute("SELECT ttl_validate()").fetchone()[0])
        self.assertEqual(result[0]["status"], "error")
        with self.assertRaises(sqlite3.Error):
            self.db.execute("SELECT ttl_accept_schema('items')")

    def test_legacy_schema_requires_explicit_acceptance(self):
        self.db.execute("DROP TABLE _ttl_schema")
        result = json.loads(self.db.execute("SELECT ttl_validate()").fetchone()[0])
        self.assertEqual(result[0]["status"], "warning")
        self.db.execute("SELECT ttl_enable('items')")
        self.assertEqual(json.loads(self.db.execute("SELECT ttl_validate()").fetchone()[0])[0]["status"], "warning")
        self.db.execute("SELECT ttl_accept_schema('items')")
        self.assertEqual(self.db.execute("SELECT ttl_validate()").fetchone()[0], "[]")

    def test_audit_and_retention(self):
        self.assertEqual(self.db.execute("SELECT ttl_config('audit')").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT ttl_config('audit_retention_seconds')").fetchone()[0], 604800)
        self.db.execute("SELECT ttl_config('audit',1)")
        self.db.execute("SELECT ttl_config('audit_retention_seconds',0)")
        self.set(1, 0)
        self.db.commit()
        self.eventually([2])
        first = self.db.execute("SELECT id,table_name,row_id,typeof(row_id),expires_at,deleted_at FROM _ttl_audit").fetchone()
        self.assertEqual(first[1:4], ("items", 1, "integer"))
        self.assertLessEqual(first[4], first[5])
        with self.db:
            self.db.execute("UPDATE _ttl_audit SET deleted_at=0")
            self.db.execute("SELECT ttl_config('audit',0)")
            self.set(2,0)
        self.eventually([])
        self.assertEqual(self.db.execute("SELECT count(*) FROM _ttl_audit").fetchone()[0],1)
        with self.db:
            self.db.execute("SELECT ttl_config('audit_retention_seconds',1)")
        self.wait_until(lambda: self.db.execute("SELECT count(*) FROM _ttl_audit").fetchone()[0]==0)
        with self.db:
            self.db.execute("SELECT ttl_config('audit',1)")
            self.db.execute("SELECT ttl_config('audit_retention_seconds',0)")
            self.db.execute("CREATE TABLE txt(id TEXT PRIMARY KEY)")
            self.db.execute("SELECT ttl_enable('txt')")
            self.db.execute("INSERT INTO txt VALUES('001')")
            self.db.execute("SELECT ttl_set('txt','001',0)")
        self.wait_until(lambda: self.db.execute("SELECT count(*) FROM _ttl_audit").fetchone()[0]==1)
        record = self.db.execute("SELECT id,row_id,typeof(row_id) FROM _ttl_audit").fetchone()
        self.assertGreater(record[0],first[0])
        self.assertEqual(record[1:], ("001","text"))

    def test_audit_direct_expirations_only(self):
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("SELECT ttl_config('audit',1)")
        with self.db:
            self.db.execute("CREATE TABLE child(id INTEGER PRIMARY KEY,parent INTEGER REFERENCES items(id) ON DELETE CASCADE)")
            self.db.execute("SELECT ttl_enable('child')")
            self.db.execute("INSERT INTO child VALUES(1,1)")
            self.db.execute("SELECT ttl_set('child',1,60)")
            self.db.execute("DELETE FROM items WHERE id=2")
            self.set(1,0)
        self.eventually([])
        self.assertEqual(self.db.execute("SELECT count(*) FROM child").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT table_name,row_id FROM _ttl_audit").fetchall(),[("items",1)])

    def test_audit_failure_rolls_back_deletion(self):
        self.db.execute("SELECT ttl_config('audit',1)")
        self.db.execute("CREATE TRIGGER reject_audit BEFORE INSERT ON _ttl_audit "
                        "BEGIN SELECT RAISE(ABORT,'reject'); END")
        self.set(1,0)
        self.db.commit()
        self.wait_until(lambda: int(self.status()['consecutive_errors'])>0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM items").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM _ttl_audit").fetchone()[0],0)
        self.db.execute("DROP TRIGGER reject_audit")
        self.db.commit()
        self.eventually([2])
        self.assertEqual(self.db.execute("SELECT row_id FROM _ttl_audit").fetchone()[0],1)

    def test_idle_expiration(self):
        self.set(1, 1)
        self.db.commit()
        time.sleep(2)
        self.assertEqual(self.db.execute("SELECT id FROM items").fetchall(), [(2,)])

    def test_renewal_and_clear(self):
        self.db.execute("BEGIN")
        with self.db:
            self.set(1, 0)
            self.set(1, 60)
            self.set(2, 0)
            self.db.execute("SELECT ttl_clear('items',2)")
        time.sleep(.3)
        self.eventually([1,2])

    def test_rollback(self):
        self.db.execute("BEGIN")
        self.set(1, 0)
        self.db.rollback()
        time.sleep(.3)
        self.eventually([1,2])

    def test_key_reuse_and_replace(self):
        self.db.execute("BEGIN")
        with self.db:
            self.set(1, 0)
            self.db.execute("DELETE FROM items WHERE id=1")
            self.add(1, "new")
            self.set(2, 0)
            self.db.execute("INSERT OR REPLACE INTO items VALUES(2,'replacement')")
        time.sleep(.3)
        self.eventually([1,2])
        self.assertEqual(self.db.execute("SELECT count(*) FROM _ttl_entries").fetchone()[0],0)

    def test_key_change(self):
        self.db.execute("BEGIN")
        with self.db:
            self.set(1, 0)
            self.db.execute("UPDATE items SET id=3 WHERE id=1")
        time.sleep(.3)
        self.eventually([2,3])

    def test_close_and_reopen(self):
        # Deadlines use whole seconds. A one-second TTL can expire
        # between the commit and close when the clock ticks over.
        with self.db:
            self.set(1, 2)
        self.db.close()
        time.sleep(2.3)
        with closing(sqlite3.connect(self.path)) as raw:
            self.assertEqual(raw.execute("SELECT count(*) FROM items").fetchone()[0],2)
        self.db = connect(self.path)
        self.eventually([2])

    def test_two_connections(self):
        other = connect(self.path)
        try:
            self.db.close()
            self.db = other
            with other:
                self.set(1, 0)
            self.eventually([2])
        finally:
            pass

    def test_drop_recreate(self):
        self.db.execute("BEGIN")
        with self.db:
            self.set(1, 0)
            self.db.execute("DROP TABLE items")
            self.db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT)")
            self.add(1,"new lifetime")
        time.sleep(.3)
        self.eventually([1])
        self.assertIn("last_rc=17",self.db.execute("SELECT ttl_status()").fetchone()[0])

    def test_ignore_delete(self):
        self.db.execute("CREATE TRIGGER block_delete BEFORE DELETE ON items BEGIN SELECT RAISE(IGNORE); END")
        self.set(1,0)
        time.sleep(.3)
        self.eventually([1,2])
        self.assertEqual(self.db.execute("SELECT count(*) FROM _ttl_entries").fetchone()[0],1)
        self.db.execute("DROP TRIGGER block_delete")
        self.eventually([2])

    def test_uuid_text_and_blob(self):
        for typ, key in [("TEXT", str(uuid.uuid4())), ("BLOB", uuid.uuid4().bytes)]:
            table = "uuid_" + typ.lower()
            self.db.execute(f"CREATE TABLE {table}(id {typ} PRIMARY KEY NOT NULL, data TEXT) WITHOUT ROWID")
            self.db.execute("SELECT ttl_enable(?)", (table,))
            with self.db:
                self.db.execute(f"INSERT INTO {table} VALUES (?, 'expires')", (key,))
                self.db.execute("SELECT ttl_set(?,?,?)", (table,key,2))
            stored = self.db.execute("SELECT row_id,typeof(row_id) FROM _ttl_entries WHERE table_name=?", (table,)).fetchone()
            self.assertEqual(stored, (key,typ.lower()))
            deadline = time.monotonic()+4
            while time.monotonic() < deadline:
                if not self.db.execute(f"SELECT * FROM {table}").fetchall():
                    break
                time.sleep(.05)
            else:
                self.fail(f"{typ} UUID survived expiry")

    def test_numeric_text_keys(self):
        self.db.execute("CREATE TABLE codes(id TEXT PRIMARY KEY NOT NULL) WITHOUT ROWID")
        self.db.execute("SELECT ttl_enable('codes')")
        with self.db:
            self.db.executemany("INSERT INTO codes VALUES (?)", [("001",),("1",)])
            self.db.execute("SELECT ttl_set('codes','001',0)")
            self.db.execute("SELECT ttl_set('codes','1',60)")
        deadline = time.monotonic()+4
        while time.monotonic()<deadline:
            rows=self.db.execute("SELECT * FROM codes").fetchall()
            if rows==[("1",)]: break
            time.sleep(.05)
        else: self.fail(f"numeric-looking TEXT keys conflated: {rows}")

    def test_text_affinity_declarations(self):
        for name, dtype in [("char_ids", "CHAR(32)"), ("varchar_ids", "VARCHAR(100)"),
                            ("clob_ids", "CLOB")]:
            self.db.execute(f"CREATE TABLE {name}(id {dtype} PRIMARY KEY NOT NULL)")
            self.db.execute("SELECT ttl_enable(?)", (name,))
            with self.db:
                self.db.executemany(f"INSERT INTO {name} VALUES (?)", [("001",),("1",)])
                self.db.execute("SELECT ttl_set(?,?,?)", (name,"001",0))
            end = time.monotonic() + 4
            while time.monotonic() < end:
                rows = self.db.execute(f"SELECT id FROM {name}").fetchall()
                if rows == [("1",)]:
                    break
                time.sleep(.05)
            else:
                self.fail(f"{dtype} key did not expire: {rows}")
        # SQLite checks INT before TEXT when determining affinity.
        self.db.execute("CREATE TABLE misleading(id TEXTINT PRIMARY KEY NOT NULL)")
        with self.assertRaises(sqlite3.Error):
            self.db.execute("SELECT ttl_enable('misleading')")

    def test_text_collation_and_key_reuse(self):
        self.db.execute("CREATE TABLE names(id TEXT COLLATE NOCASE PRIMARY KEY NOT NULL) WITHOUT ROWID")
        self.db.execute("SELECT ttl_enable('names')")
        with self.db:
            self.db.execute("INSERT INTO names VALUES ('Alice')")
            self.db.execute("SELECT ttl_set('names','ALICE',60)")
            self.assertEqual(self.db.execute("SELECT row_id FROM _ttl_entries WHERE table_name='names'").fetchone(),("Alice",))
            self.db.execute("SELECT ttl_clear('names','alice')")
            self.assertEqual(self.db.execute("SELECT count(*) FROM _ttl_entries WHERE table_name='names'").fetchone()[0],0)
            self.db.execute("SELECT ttl_set('names','alice',0)")
            self.db.execute("UPDATE names SET id='ALICE' WHERE id='Alice'")
        time.sleep(.3)
        self.assertEqual(self.db.execute("SELECT * FROM names").fetchall(),[("ALICE",)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM _ttl_entries WHERE table_name='names'").fetchone()[0],0)

    def test_recovery_after_writer_contention(self):
        # A different connection holds the writer lock beyond the deadline.
        self.set(1, 2)
        blocker = sqlite3.connect(self.path, timeout=3)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            self.wait_until(lambda: self.status().get("last_rc") == str(sqlite3.SQLITE_BUSY))
            self.assertEqual(blocker.execute("SELECT id FROM items ORDER BY id").fetchall(),
                             [(1,), (2,)])
            self.assertGreaterEqual(int(self.status()["overdue_seconds"]), 0)
            blocker.rollback()
        finally:
            blocker.close()
        self.eventually([2])
        self.wait_until(lambda: self.status().get("last_rc") == "0")

    def test_concurrent_renewal_beats_old_expiry(self):
        self.set(1, 2)
        other = connect(self.path)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("SELECT ttl_set('items',1,60)")
            # The old expiry was due while the renewal remained uncommitted.
            # The worker must not use stale metadata selected before its lock.
            time.sleep(2.2)
            self.assertEqual(other.execute("SELECT id FROM items ORDER BY id").fetchall(),
                             [(1,), (2,)])
            other.commit()
        finally:
            other.close()
        self.wait_until(lambda: self.status().get("last_rc") == "0")
        time.sleep(.2)
        self.eventually([1, 2])
        self.assertGreater(self.db.execute(
            "SELECT expires_at FROM _ttl_entries WHERE table_name='items' AND row_id=1"
        ).fetchone()[0], time.time() + 30)

    def test_crash_rolls_back_inflight_ttl_and_catches_up_committed_ttl(self):
        self.db.close()
        self.run_child("""
import os, sys
from demo import connect
db = connect(sys.argv[1])
db.execute("SELECT ttl_set('items', 1, 2)")
db.execute("BEGIN IMMEDIATE")
db.execute("INSERT INTO items VALUES (3, 'uncommitted')")
db.execute("SELECT ttl_set('items', 2, 0)")
os._exit(0)
""")
        time.sleep(2.2)
        raw = sqlite3.connect(self.path)
        try:
            self.assertEqual(raw.execute("SELECT id FROM items ORDER BY id").fetchall(),
                             [(1,), (2,)])
            self.assertEqual(raw.execute(
                "SELECT row_id FROM _ttl_entries WHERE table_name='items'"
            ).fetchall(), [(1,)])
            self.assertEqual(raw.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            raw.close()
        self.db = connect(self.path)
        self.eventually([2])

    def test_process_auto_registration_and_last_close(self):
        self.db.close()
        self.run_child("""
import sqlite3, subprocess, sys, time
from demo import connect
db = connect(sys.argv[1])
db.execute("SELECT ttl_auto_register()")
db.close()
db1 = sqlite3.connect(sys.argv[1], timeout=3)
db2 = sqlite3.connect(sys.argv[1], timeout=3)
db1.close()
db2.execute("SELECT ttl_set('items', 1, 0)")
deadline = time.monotonic() + 4
while time.monotonic() < deadline:
    if db2.execute("SELECT id FROM items ORDER BY id").fetchall() == [(2,)]:
        break
    time.sleep(.05)
else:
    raise AssertionError("worker did not survive first connection closing")
db2.execute("SELECT ttl_set('items', 2, 2)")
db2.close()
# No participating connection yet, so the worker must be stopped.
time.sleep(2.3)
subprocess.run([sys.executable, "-c",
    "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); "
    "assert db.execute('SELECT id FROM items').fetchall()==[(2,)]; db.close()",
    sys.argv[1]], check=True, timeout=5)
db3 = sqlite3.connect(sys.argv[1], timeout=3)
deadline = time.monotonic() + 4
while time.monotonic() < deadline:
    if not db3.execute("SELECT id FROM items").fetchall():
        break
    time.sleep(.05)
else:
    raise AssertionError("automatic startup catch-up failed")
db3.close()
""")
        self.db = connect(self.path)
        self.eventually([])

    def test_foreign_key_cascade_removes_child_ttl_metadata(self):
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("CREATE TABLE child(id INTEGER PRIMARY KEY, parent INTEGER "
                        "REFERENCES items(id) ON DELETE CASCADE)")
        self.db.execute("SELECT ttl_enable('child')")
        with self.db:
            self.db.execute("INSERT INTO child VALUES (7, 1)")
            self.db.execute("SELECT ttl_set('child',7,60)")
            self.set(1, 0)
        self.eventually([2])
        self.assertEqual(self.db.execute("SELECT * FROM child").fetchall(), [])
        self.assertEqual(self.db.execute(
            "SELECT * FROM _ttl_entries WHERE table_name='child'").fetchall(), [])

    def test_maintenance_configuration_persistence_and_validation(self):
        self.assertEqual(self.db.execute(
            "SELECT ttl_config('poll_interval_ms')").fetchone()[0], 100)
        self.assertEqual(self.db.execute(
            "SELECT ttl_config('batch_size')").fetchone()[0], 100)
        for name, value in [("poll_interval_ms", 25), ("batch_size", 1),
                            ("max_lag_seconds", 10)]:
            self.assertEqual(self.db.execute(
                "SELECT ttl_config(?,?)", (name, value)).fetchone()[0], value)
            self.assertEqual(self.db.execute(
                "SELECT ttl_config(?)", (name,)).fetchone()[0], value)
        for name, value in [("poll_interval_ms", 9), ("batch_size", 0),
                            ("max_lag_seconds", 0), ("unknown", 10),
                            ("batch_size", "invalid")]:
            with self.assertRaises(sqlite3.Error):
                self.db.execute("SELECT ttl_config(?,?)", (name, value))
        self.db.commit()
        self.db.close()
        self.db = connect(self.path)
        self.assertEqual(self.db.execute("SELECT ttl_config('poll_interval_ms'), "
                                        "ttl_config('batch_size'), "
                                        "ttl_config('max_lag_seconds')").fetchone(),
                         (25, 1, 10))
        with self.db:
            self.set(1, 0)
            self.set(2, 0)
        self.eventually([])

    def test_close_wakes_worker_with_long_poll(self):
        self.db.execute("SELECT ttl_config('poll_interval_ms',60000)")
        # Give the worker time to enter its long timed wait, then close it.
        time.sleep(.3)
        start = time.monotonic()
        self.db.close()
        self.assertLess(time.monotonic() - start, 2)
        self.db = connect(self.path)
        self.db.execute("SELECT ttl_config('poll_interval_ms',100)")

    def test_foreign_key_restrict(self):
        self.db.execute("PRAGMA foreign_keys=ON")
        with self.db:
            self.db.execute("CREATE TABLE child(id INTEGER PRIMARY KEY, parent INTEGER REFERENCES items(id))")
            self.db.execute("INSERT INTO child VALUES(1,1)")
            self.set(1,0)
        time.sleep(.3)
        self.eventually([1,2])
        self.assertNotIn("last_rc=0",self.db.execute("SELECT ttl_status()").fetchone()[0])
        with self.db:
            self.db.execute("DELETE FROM child")
        self.eventually([2])

if __name__ == "__main__":
    unittest.main()
