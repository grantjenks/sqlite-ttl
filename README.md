# SQLite TTL: Automatic Row Expiration

SQLite TTL is an Apache-2.0 licensed extension for SQLite that supports
time-to-live (TTL) on rows in ordinary tables. The extension is written in C
and has bindings for Python's standard SQLite adapter.

SQLite is an excellent database for applications with limited lifetimes for
some of their data. But expiring that data requires remembering to delete it
or filtering it from every query. Wouldn't it be nice if SQLite took care
of it for you?

Like SQLite's auto-vacuum, SQLite TTL manages its own maintenance. Existing
tables and indexes remain unchanged, and the application need not run another
process to expire rows.

## Features

- Automatic, per-row expiration (soft TTL)
- Ordinary SQLite tables, indexes, and queries
- Integer, text, and binary primary keys (including UUIDs)
- Transactional expiration scheduling and renewal
- Native background maintenance with no Python cleanup code
- Configurable maintenance, status reporting, and optional guarded connections
- Schema validation and optional transactional expiration audit log
- Optional Django integration
- Tested on Linux, macOS, and Windows (x64 and ARM64)
- Apache-2.0 licensed

**Note:** Expiration is eventual. A row remains visible until the worker
deletes it. SQLite TTL is in its early releases and is not intended to
enforce security deadlines or production-critical retention policies.

## Quickstart

### SQLite Extension

Build from source (on Linux and macOS, with a C compiler installed):

```sh
git clone https://github.com/grantjenks/sqlite-ttl.git
cd sqlite-ttl
make CPPFLAGS=-Ivendor
sqlite3 sessions.db
```

In the SQLite shell:

```sql
.load ./sqlite-ttl
CREATE TABLE sessions (id INTEGER PRIMARY KEY, data TEXT);
SELECT ttl_enable('sessions');
BEGIN;
INSERT INTO sessions VALUES (1, 'temporary');
SELECT ttl_set('sessions', 1, 5);
COMMIT;
SELECT * FROM sessions;
-- 1|temporary

-- Wait five seconds or so, leaving this shell open.
SELECT * FROM sessions;
-- No rows.
```

No additional predicate is required. See the [Tutorial](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/tutorial.md)
for Windows builds and other ways of loading the extension.

### Python Bindings

Installing SQLite TTL is simple with pip:

```sh
pip install sqlite3ttl
```

```python
>>> import sqlite3
>>> import sqlite3ttl
>>> import time
>>> sqlite3ttl.install()
>>> db = sqlite3.connect('example.db')
>>> _ = db.execute('CREATE TABLE sessions (id INTEGER PRIMARY KEY, data TEXT)')
>>> _ = db.execute("SELECT ttl_enable('sessions')")
>>> with db:
...     _ = db.execute("INSERT INTO sessions VALUES (1, 'temporary')")
...     _ = db.execute("SELECT ttl_set('sessions', 1, 5)")
...
>>> db.execute('SELECT * FROM sessions').fetchall()
[(1, 'temporary')]
>>> sqlite3ttl.is_alive(db, "sessions", 1)
True
>>> time.sleep(6)
>>> sqlite3ttl.is_alive(db, "sessions", 1)
False
>>> db.execute('SELECT * FROM sessions').fetchall()
[]
>>> db.close()
```

The Python bindings register the C extension with SQLite. The same standard
`sqlite3` connection is used for the rest of the application. There are no
Python cleanup threads or additional runtime dependencies.

The bindings require Python 3.11 or newer, SQLite 3.31 or newer, and an
adapter compiled with extension loading enabled. We test CPython 3.11
through 3.15 on Linux, macOS, and Windows.

## Documentation

- [Tutorial](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/tutorial.md): Installation, row expiration, UUIDs, and maintenance.
- [API Reference](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/api.md): SQL functions and Python bindings.
- [Implementation Details](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/implementation.md): Metadata, background worker, and transactions.
- [Performance](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/performance.md): Benchmarks and tradeoffs.
- [Development](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/development.md): Building, testing, and releasing.
- [Django Integration (Experimental)](https://github.com/grantjenks/sqlite-ttl/blob/main/docs/django.md): Optional connection setup, model bindings, and migration validation.

SQLite TTL is actively developed on [GitHub](https://github.com/grantjenks/sqlite-ttl).
Please report bugs and suggestions in the [Issue Tracker](https://github.com/grantjenks/sqlite-ttl/issues).

## License

Apache License, Version 2.0. See [LICENSE](https://github.com/grantjenks/sqlite-ttl/blob/main/LICENSE).
