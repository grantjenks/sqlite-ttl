"""Demonstrate the C extension with only the standard Python sqlite3 adapter."""
import pathlib
import sys
from contextlib import closing
import sqlite3
import tempfile
import time

SUFFIX = ".dll" if sys.platform == "win32" else ".dylib" if sys.platform == "darwin" else ".so"
EXTENSION = pathlib.Path(__file__).resolve().parent / ("sqlite-ttl" + SUFFIX)

def connect(path):
    db = sqlite3.connect(path, timeout=3)
    db.enable_load_extension(True)
    try:
        db.load_extension(str(EXTENSION))
    finally:
        db.enable_load_extension(False)
    return db

def main():
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory) / "demo.db"
        db = connect(path)
        db.execute("CREATE TABLE sessions(id INTEGER PRIMARY KEY, data TEXT)")
        db.execute("SELECT ttl_enable('sessions')")
        with db:
            db.executemany("INSERT INTO sessions VALUES (?, ?)", [(1, "temporary"), (2, "permanent")])
            db.execute("SELECT ttl_set('sessions', 1, 2)")
        print("Before expiry:", db.execute("SELECT * FROM sessions").fetchall())
        print("Sleeping with no SQL or Python maintenance...")
        time.sleep(3)
        rows = db.execute("SELECT * FROM sessions").fetchall()
        print("After expiry:", rows)
        print(db.execute("SELECT ttl_status()").fetchone()[0])
        assert rows == [(2, "permanent")]
        with db:
            db.execute("SELECT ttl_set('sessions', 2, 2)")
        db.close()
        time.sleep(3)
        # A nonparticipating connection shows no thread ran after close.
        with closing(sqlite3.connect(path)) as raw:
            assert raw.execute("SELECT * FROM sessions").fetchall() == [(2, "permanent")]
        # One-time opt-in makes future sqlite3.connect() calls participate.
        bootstrap = connect(pathlib.Path(directory) / "bootstrap.db")
        bootstrap.execute("SELECT ttl_auto_register()")
        bootstrap.close()
        db = sqlite3.connect(path, timeout=3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not db.execute("SELECT * FROM sessions").fetchall():
                break
            time.sleep(.05)
        else:
            raise AssertionError("startup catch-up failed")
        print("After reopening:", db.execute("SELECT * FROM sessions").fetchall())
        db.close()
        print("PASS: idle expiry, automatic shutdown, startup catch-up")

if __name__ == "__main__":
    main()
