# SQLite TTL Tutorial

## Installation

The recommended way to install the Python bindings is with pip:

```sh
python -m pip install sqlite3ttl
```

Wheels are available for Linux (glibc and musl), macOS 11+, and Windows,
on x64 and ARM64. The bindings require Python 3.11+, SQLite 3.31+, and a
SQLite adapter with loadable extensions enabled. Official Windows CPython
3.11+ supports extension loading. Some Python builds on macOS and Linux
omit it. Check your interpreter:

```python
>>> import sqlite3
>>> sqlite3.sqlite_version
>>> hasattr(sqlite3.Connection, 'load_extension')
```

A build of Python with extension loading enabled is required if the second
expression returns False. Python distributions managed by uv are one option.

### Get the Code

The native SQLite extension may be built without Python:

```sh
git clone https://github.com/grantjenks/sqlite-ttl.git
cd sqlite-ttl
make CPPFLAGS=-Ivendor
```

This produces `sqlite-ttl.so` on Linux and `sqlite-ttl.dylib` on macOS.
On Windows, use a Visual Studio Developer Command Prompt and compile the DLL:

```bat
cl /std:c11 /LD /Ivendor sqlite_ttl.c /link /OUT:sqlite-ttl.dll
```

From the SQLite shell, `.load ./sqlite-ttl` loads the appropriate library
without the filename suffix. The shell must have support for loadable
extensions.

To build and install the Python bindings from the same checkout instead:

```sh
python -m pip install .
```

See [Development](development.md) for tests and release builds.

## Connections

For most users the easiest way to configure the standard adapter is to
register the extension before connecting to a database:

```python
import sqlite3
import sqlite3ttl

sqlite3ttl.install()
db = sqlite3.connect('example.db')
```

Calling `install()` once is enough for all future SQLite connections in the
same process. Already-open connections can be configured individually:

```python
db = sqlite3.connect('example.db')
sqlite3ttl.load(db)
```

The extension only starts a worker on writable, configured file databases.
In-memory databases are not supported for TTL. Importing the Python package
alone has no side effects on SQLite.

## Row Expiration

Tables are ordinary SQLite tables. Register a table before setting expiration
times on its rows:

```python
db.execute('CREATE TABLE jobs (id INTEGER PRIMARY KEY, payload TEXT)')
db.execute("SELECT ttl_enable('jobs')")
```

The TTL is measured in whole seconds. Set the expiration for an existing row
in the same transaction as its insertion:

```python
with db:
    db.execute('INSERT INTO jobs VALUES (?, ?)', (1, 'job'))
    db.execute("SELECT ttl_set('jobs', ?, ?)", (1, 60))
```

An expiration of zero makes the row eligible for deletion immediately.
An expiration is not committed until the enclosing transaction commits.
Rows without an expiration do not expire.

Schedule a new expiration to renew a row:

```python
db.execute("SELECT ttl_set('jobs', ?, ?)", (1, 120))
```

Remove the expiration without removing the row:

```python
db.execute("SELECT ttl_clear('jobs', ?)", (1,))
```

The row may already have been removed if renewal occurs after its expiration.
Use transactions and handle that case in the application.

#### Check Expiration

Maintenance deletes rows asynchronously. For a point-in-time check of a
particular row, use the same primary key as when scheduling expiration:

```python
sqlite3ttl.is_alive(db, 'jobs', 1)  # True or False
sqlite3ttl.expires_at(db, 'jobs', 1)  # Unix seconds or None
```

The corresponding SQL functions are `ttl_is_alive('jobs', 1)` and
`ttl_expires_at('jobs', 1)`. An expired row is not alive even if it is still
visible to a normal query. The latter function returns None both for
missing rows and rows with no expiration. Both observe the current
connection's snapshot and do not change or delete anything.

## UUID Primary Keys

In addition to integer keys, a table can use text or binary keys. UUIDs work
nicely as 16-byte blobs:

```python
import uuid

db.execute("""
    CREATE TABLE sessions (
        id BLOB PRIMARY KEY NOT NULL,
        payload TEXT
    ) WITHOUT ROWID
""")
db.execute("SELECT ttl_enable('sessions')")
key = uuid.uuid4().bytes
with db:
    db.execute("INSERT INTO sessions VALUES (?, ?)", (key, "session data"))
    db.execute("SELECT ttl_set('sessions', ?, 60)", (key,))
```

A textual UUID may be stored in a `TEXT PRIMARY KEY NOT NULL` column with
`str(uuid.uuid4())`. The metadata stores the actual SQLite key, including
its type. The strings `'001'` and `'1'` remain distinct.

## Maintenance

The first participating connection to a configured database starts the
background worker in its process, and the last participating connection
stops it. Close connections explicitly when done. Python's connection context
manager commits or rolls back transactions but does not close connections.
Configure TTL before opening multiple participating connections.

If the application is stopped, there's no background thread to delete rows.
On reopening, the worker catches up.

### Configuration

The default interval between maintenance checks is 100 milliseconds and the
default batch size is 100 rows. Both are persisted per database and can be
changed after enabling TTL on a table:

```sql
SELECT ttl_config('poll_interval_ms', 1000);
SELECT ttl_config('batch_size', 500);
SELECT ttl_status();
```

The oldest outstanding expiration is a useful measure of maintenance lag.
See the [API Reference](api.md) for the status fields.

### Standalone Maintenance

To expire rows while no application is running, run the included command
with one or more configured databases:

```sh
sqlite3ttl example.db
# or: python -m sqlite3ttl example.db
```

This keeps connections open and logs maintenance failures. Expiration still
happens in native code. Stop it with Ctrl+C (or Ctrl+Break on Windows).
The `--status-interval` option controls how often it checks for errors.

### Guarded Connections

The default SQLite adapter doesn't restrict queries when TTL maintenance
is overdue or has failed. An optional guarded connection checks maintenance
health before each new SQL operation:

```python
from sqlite3ttl.guard import guarded_connect, TTLUnavailableError

db = guarded_connect('example.db', max_lag_seconds=60,
                     max_check_age_seconds=5, on_stale='error')
try:
    rows = db.execute('SELECT * FROM jobs').fetchall()
except TTLUnavailableError:
    # Handle unavailable maintenance, e.g. retry later.
    raise
finally:
    db.close()
```

Use `on_stale='wait'` to wait briefly for maintenance instead. A guard does
not hide expired rows, enforce a deadline during an existing read
transaction, or affect other connections. Commit and rollback remain
available so they can release locks. An ordinary connection can be used for
diagnostics and repairs.

## Limitations

SQLite TTL provides soft TTL. Deletion may be delayed by long transactions,
constraints, triggers, application downtime, or errors. Do not depend on TTL
for exact authorization deadlines. The worker executes ordinary database
DELETE statements, including SQL trigger and foreign-key behavior, but does
not run application-level callbacks.

Use trusted, normal writable file databases with a single explicitly
declared INTEGER, TEXT or BLOB primary key. Connection-local custom
functions/collations, composite primary keys and schema migrations of
registered tables require more work. Do not modify internal TTL metadata or
triggers, rename or replace live database files, or fork an application after
installing TTL. On Unix, start fresh interpreters with spawn or exec instead.
