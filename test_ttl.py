import pathlib
import sqlite3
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
        with self.db:
            self.set(1, 1)
        self.db.close()
        time.sleep(2)
        with sqlite3.connect(self.path) as raw:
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
