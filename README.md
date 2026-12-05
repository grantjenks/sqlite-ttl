# SQLite TTL

Automatic expiration for rows in ordinary SQLite tables.

SQLite is an excellent embedded database. I'd like to be able to take any existing table, specify a time to live (TTL) for some of its rows, and have SQLite delete them when they expire. I don't want to change how I query the table, rebuild its indexes, or remember to run a cleanup job.

The idea is to make expiration work more like auto-vacuum: configure it once and let maintenance happen automatically.

**Status:** v0.2.0 beta. Native C maintenance, Python installation helpers, a guarded connection and a standalone maintenance command. The extension is not intended for production-critical data or hard security deadlines yet.

## Quickstart

Install the beta package containing the native SQLite extension:

```sh
pip install sqlite3ttl
```

Then register the extension once in the Python process:

```python
import sqlite3
import sqlite3ttl
import time

sqlite3ttl.install()

db = sqlite3.connect("example.db")
db.execute("CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, data TEXT)")
db.execute("SELECT ttl_enable('sessions')")

with db:
    db.execute("INSERT OR REPLACE INTO sessions (id, data) VALUES (42, 'temporary')")
    db.execute("SELECT ttl_set('sessions', 42, 2)")

print(db.execute("SELECT * FROM sessions").fetchall())
# [(42, 'temporary')]

time.sleep(3)

print(db.execute("SELECT * FROM sessions").fetchall())
# []

db.close()
```

The Python code never runs a cleanup job. The native extension does that automatically, even while Python sleeps. There is no replacement SQLite adapter and no changes to ordinary SQL queries.

This is an early beta-quality release distributed as the normal package version `0.2.0`. If the PyPI upload is still pending, download a wheel or source distribution from the [GitHub release](https://github.com/grantjenks/sqlite-ttl/releases).

## UUID Primary Keys

A TTL table can use an INTEGER, TEXT, or BLOB primary key. For example, use a compact UUID:

```python
import uuid

db.execute("""
    CREATE TABLE jobs (
        id BLOB PRIMARY KEY NOT NULL,
        payload TEXT
    ) WITHOUT ROWID
""")
db.execute("SELECT ttl_enable('jobs')")

id = uuid.uuid4().bytes

with db:
    db.execute("INSERT INTO jobs VALUES (?, ?)", (id, "temporary job"))
    db.execute("SELECT ttl_set('jobs', ?, 60)", (id,))
```

For a textual UUID, declare `id TEXT PRIMARY KEY NOT NULL` and use `str(uuid.uuid4())`. The extension stores the actual SQLite primary-key value, including the storage class. Numeric-looking strings such as `"001"` and `"1"` remain distinct. TTL scheduling resolves the actual key using the target table's collation, and deletion or a change of key clears its expiration.

## Working Python Demo

You can also build the shared library and load it directly using Python's standard SQLite adapter. This is the same behavior with the installation steps exposed:

```python
import sqlite3
import tempfile
import time
from pathlib import Path

extension = Path("sqlite-ttl.dylib").resolve()  # .so on Linux, .dll on Windows

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "example.db"
    db = sqlite3.connect(path)

    db.enable_load_extension(True)
    try:
        db.load_extension(str(extension))
    finally:
        db.enable_load_extension(False)

    db.execute("SELECT ttl_auto_register()")
    db.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, data TEXT)")
    db.execute("SELECT ttl_enable('sessions')")

    with db:
        db.executemany(
            "INSERT INTO sessions VALUES (?, ?)",
            [(1, "temporary"), (2, "permanent")],
        )
        db.execute("SELECT ttl_set('sessions', 1, 2)")

    print(db.execute("SELECT * FROM sessions").fetchall())
    # [(1, 'temporary'), (2, 'permanent')]

    time.sleep(3)

    print(db.execute("SELECT * FROM sessions").fetchall())
    # [(2, 'permanent')]

    db.close()

    # Registered automatically: no need to load the extension again.
    db = sqlite3.connect(path)
    print(db.execute("SELECT ttl_status()").fetchone())
    db.close()
```

See [demo.py](demo.py) for the tested demonstration, which also verifies shutdown on the last connection close and automatic catch-up on reopening.

## Python Packaging

I'd like `sqlite3ttl` to be primarily distributed as a Python package, while keeping the extension itself usable independently of Python.

The package:

- Ship precompiled native SQLite loadable extensions in platform-specific wheels for Linux, macOS, and Windows.
- Build the extension from C when installing from source.
- Locate the bundled shared library using Python's package resources.
- Offer `sqlite3ttl.install()` to register the native extension once for all future connections opened by the standard `sqlite3` module. Internally, it can load the bundled library on a temporary bootstrap connection, invoke `ttl_auto_register()`, then close that connection.
- Offer `sqlite3ttl.load(connection)` for applications that want to enable TTL on an existing connection without process-wide registration.
- Keep loading explicit rather than silently modifying process-wide SQLite behavior on import. An import alone can expose the helpers; one call to `install()` opts in automatically for future connections.
- Disable native extension loading after loading the bundled library (the Python adapter has no getter for the previous policy). Report a clear error if the installed adapter does not support native extension loading.

No Python maintenance thread, Python callbacks, monkey-patching, or custom connection wrapper should be necessary for ordinary maintenance. The Python package is a small distribution and initialization layer, not the implementation. The native extension should use SQLite's extension API rather than linking a second copy of SQLite into the application.

## Build and Run

On Linux, install a C compiler, pthreads, and SQLite development headers:

```sh
make
make demo
make test
```

On macOS, the SDK SQLite header disables extension loading. Use the vendored upstream SQLite development headers and a Python build that supports SQLite extensions. Tested on Apple Silicon with MacPorts headers and CPython 3.14 managed by uv:

```sh
make CPPFLAGS=-Ivendor
make demo test PYTHON='uv run --no-project --python 3.14 python'
```

On Windows, build from source with a Visual Studio C/C++ compiler toolchain using `python -m pip install .` (the package builds the native DLL).

The beta polls every 100 ms and deletes at most 100 rows per transaction by default; both are configurable. Time is whole Unix seconds. Implemented SQL APIs: `ttl_enable(table)`, `ttl_set(table, id, integer_seconds)`, `ttl_clear(table, id)`, `ttl_status()`, `ttl_auto_register()`, and `ttl_config(name[, value])`.

This is soft TTL: an expired row remains visible until maintenance deletes it. The beta supports ordinary writable file databases, a single explicit INTEGER, TEXT, or BLOB PRIMARY KEY, native platform threads, schemas without connection-specific custom functions or collations, and trusted application-managed databases. Python ≥3.9 with SQLite ≥3.31 and extension loading enabled is required; the Windows wheel matrix tests CPython 3.11–3.14. Linux, macOS, and Windows are supported targets; Windows normally requires official CPython 3.11 or later for loadable SQLite extension support. On Unix, do not fork after loading the extension; use spawn or exec and fresh connections in the child. Do not rename or replace a live database file, and configure TTL before opening multiple participating connections. Connection-specific custom functions and collations are not supported. An expired row blocked by a constraint or trigger retains its deadline and may delay later expirations; health status reports the failure.

## Why Not Virtual Tables?

My original idea was a virtual table backed by a normal SQLite table with an expiration predicate implicitly added to every query. That would provide hard TTL semantics, but we'd need to recreate a fair amount of SQLite's table interface, including index selection and conflict handling. Virtual tables also don't support some ordinary SQL features, such as UPSERT.

I think soft TTL is a useful alternative in its own right:

- Existing tables and indexes stay as they are.
- Normal reads use SQLite's normal query planner, without an extra predicate or join.
- Foreign keys, triggers, constraints, and UPSERT retain their ordinary semantics.
- Rows without TTL need no expiration metadata.
- The application doesn't need to schedule cleanup itself.

The cost is that an expired row remains a real row until it is deleted. For many caches and retention policies, that's a reasonable tradeoff. This is not suitable for enforcing an exact authorization or security deadline.

## Expiration Metadata

Keep a separate ordinary table of scheduled expirations, managed by the extension.

```sql
CREATE TABLE _ttl_entries (
    table_id INTEGER NOT NULL,
    row_id BLOB NOT NULL,
    set_at INTEGER NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (table_id, row_id)
);

CREATE INDEX _ttl_due ON _ttl_entries (expires_at, table_id, row_id);
```

A separate registry maps table IDs to registered table names and primary-key columns. Initially, require an explicitly declared INTEGER, TEXT, or BLOB PRIMARY KEY, rather than an anonymous rowid or arbitrary composite key.

The metadata key uses BLOB affinity (no coercion) regardless of the target primary key type. Databases created by the initial integer-only prototype keep working for integer keys; for non-integer keys, create a fresh prototype database until a metadata migration is implemented.

The indexed absolute deadline makes finding the next expiration cheap. The original time and TTL are useful for inspection. A later version could use a generated column for the deadline.

`ttl_set(table, id, seconds)` sets or replaces a deadline for an existing row. `ttl_clear(table, id)` removes it. No TTL entry means the row never expires. Setting an expiration in the past makes it immediately eligible for cleanup. The metadata is part of the enclosing transaction, including rollback and savepoints.

## Automatic Maintenance

Maintenance is the interesting part of the project. I'd like to make it difficult for a user to accidentally stop expiring rows.

### A Background Worker

The extension automatically starts a worker thread inside the application process, using its own SQLite connection to the same database file. It checks the indexed expiration queue on a configurable interval without taking the write lock when nothing is due.

When there are due rows, it runs a small write transaction:

1. Acquire the write transaction before selecting due entries.
2. Select a bounded batch in deadline order.
3. Revalidate the current metadata and registered table identity.
4. Delete the corresponding rows using parameterized primary-key lookups.
5. Remove the corresponding expiration entries and commit.

The actual deletion and metadata changes must be atomic. A crash or rollback should leave both unchanged. Expiration renewal and clearing must serialize with cleanup through SQLite's normal write locking.

Keep transactions short and use bounded busy handling and retry with backoff. If there's a backlog, process additional batches without monopolizing the database. Report foreign-key restrictions or trigger failures rather than silently discarding scheduled expirations.

A worker connection must enable foreign-key enforcement and any other required connection settings, functions or collations. If it cannot reproduce the database's required behavior, it must report an error rather than deleting unsafely.

### Startup and Shutdown

The desired lifecycle is automatic: opening the first participating connection to a configured database starts maintenance, and closing the last participating connection stops it.

- Register the extension once in the application process with [sqlite3_auto_extension()](https://sqlite.org/c3ref/auto_extension.html), or load it explicitly on each connection. Dynamic automatic registration requires keeping the extension library resident (see [persistent loadable extensions](https://sqlite.org/loadext.html)).
- On initialization, inspect the database for persisted TTL configuration. Start maintenance when TTL is enabled; enabling it for the first time on an existing connection should also start maintenance.
- Share one worker per supported database file per process, with a reference count of participating application connections. Exclude internal worker connections from automatic worker registration to prevent recursive startup.
- Tie each participating connection's reference to an extension-owned SQL function registered using [sqlite3_create_function_v2()](https://sqlite.org/c3ref/create_function.html), whose destructor releases that reference when the connection is destroyed. Account for function replacement, initialization failures and deferred destruction with sqlite3_close_v2().
- When the final reference is released, cancel pending waits and stop the worker promptly. Ensure shutdown cannot deadlock on locks held by a closing connection; verify worker lifetime, cancellation and library unload behavior before relying on this mechanism.
- Catch up after downtime or application restart. Coordinate competing processes with ordinary SQLite write transactions.
- A standalone maintenance executable is optional for databases that must expire rows even while the application is stopped.

The database file cannot load native code by itself; applications must explicitly load or register the extension. Once registered, no user-installed timer, cleanup hook, or repeated start call should be necessary. SQLite must support threaded use. The worker uses pthreads on Unix and native Windows threads, SRW locks and condition variables on Windows. Initially limit support to normal writable file databases.

### Why Not a Commit Hook?

SQLite's full [auto-vacuum](https://sqlite.org/pragma.html#pragma_auto_vacuum) runs at commit. That is the experience I'd like, but SQLite's [commit hook](https://sqlite.org/c3ref/commit_hook.html) cannot execute changes on the connection that invoked it. The progress handler has similar restrictions.

A WAL hook can perform post-commit maintenance, but that introduces callback ownership, recursion and checkpoint coordination, and misses idle databases. An auto-vacuum callback only controls page reclamation. Neither is needed for the initial design if the worker lifecycle is automatic.

## Fail-Safe Maintenance

Could we block queries when maintenance has fallen too far behind? I think that's worth exploring.

The important measurement is not merely whether a worker is alive. It's whether maintenance is actually keeping up with expirations.

Record and expose:

- The last successful maintenance check, including checks that found nothing due.
- The earliest outstanding expiration and its age.
- The number of overdue entries (optionally measured on demand).
- The last maintenance error, retry count, and whether the worker is running.
- The time through which the worker has verified that all due entries have been processed.

A heartbeat alone is insufficient. A worker could be checking the database every second while repeatedly failing to delete an overdue row. Conversely, an idle database with no pending expirations is not necessarily unhealthy.

### Maintenance Policies

The following native settings are persisted per database after registering a TTL table:

```sql
SELECT ttl_config('poll_interval_ms', 100);
SELECT ttl_config('batch_size', 100);
SELECT ttl_config('max_lag_seconds', 60);
SELECT ttl_status();
```

The first two govern worker polling and batch size. The third is a stored application policy hint (the optional Python guard uses its own explicit settings). Status reports the last successful maintenance check, last SQLite result code, earliest expiry, overdue age and consecutive errors.

Ordinary SQLite queries continue regardless of maintenance health. To opt into fail-closed query admission, use the guard:

```python
from sqlite3ttl.guard import guarded_connect, TTLUnavailableError

db = guarded_connect(
    "example.db",
    max_lag_seconds=60,
    max_check_age_seconds=5,
    on_stale="error",  # or "wait"
)
try:
    rows = db.execute("SELECT * FROM sessions").fetchall()
except TTLUnavailableError:
    # Handle stale or failed maintenance explicitly.
    raise
finally:
    db.close()
```

Use a configured database. The guard checks before connection/cursor execute, executemany and executescript (once per script). Wait mode has a bounded timeout and will not wait while a transaction holds locks. Commit, rollback, and close remain available. An ordinary connection can be used for diagnostics or repairs.

### Where To Enforce the Policy

SQLite's [authorizer](https://sqlite.org/c3ref/set_authorizer.html) can reject access during statement preparation. This is worth investigating for a best-effort extension-only guard, but it is not sufficient for reliable enforcement: already-prepared statements may execute again without authorization, callbacks must not perform SQL on the invoking connection, and an application can open the database without loading the extension.

For stronger enforcement, use the optional connection wrapper that checks maintenance health before executing or reusing prepared statements, and before admitting a new transaction. It can wait for the worker outside transactions or fail with a specific error. It must not wait for a worker while holding a lock the worker needs.

A wrapper protects only clients using it. Long-running queries and read transactions can retain older SQLite snapshots after cleanup commits; a strict lag policy would also need to bound or reject stale snapshots and long-running operations. Do not claim hard TTL or a global availability guarantee.

The beta guard implements this cooperating-client admission check, not hard TTL or a security boundary.

## Standalone Maintenance

To keep the native worker running even when no other application has the database open:

```sh
sqlite3ttl example.db
# Or: python -m sqlite3ttl example.db
```

The command accepts one or more existing configured databases, reports maintenance errors, and stops cleanly on SIGINT/SIGTERM (Ctrl+C or Ctrl+Break on Windows). The process only holds SQLite connections; expiry is still performed by C.

## Row Identity and Schema Changes

An expiration belongs to a particular row's lifetime, not simply to a numeric key. If row 42 is deleted and reinserted, it should not inherit row 42's previous expiration.

Install ordinary triggers on registered tables to clear metadata when a row is deleted or its key changes. Account for SQLite's REPLACE behavior: its implicit delete triggers depend on recursive triggers being enabled. Test replacement, key reuse and foreign-key cascades; if necessary, add insert-side metadata cleanup to ensure a replacement cannot inherit the previous deadline. Require supported trigger settings and validate invariants before trusting metadata.

Table registration should persist a stable identity and validate the schema. A dropped and recreated table with the same name must not inherit old expiration entries. Schema changes should go through explicit unregister/re-register operations initially, and maintenance should stop on a registration mismatch rather than risk deleting from the wrong table.

Automatic maintenance must be safe under crash recovery, concurrent writes, restore from backup, clock changes, expired-row renewal, and disk-full or read-only errors. Physical deletion is separate from reclaiming file space; SQLite's normal vacuum options continue to work.

## Beta Checklist

- [x] Python package, source distribution, native platform wheel and installation/loading helpers.
- [x] Native C extension with persistent metadata, INTEGER/TEXT/BLOB keys and transactional set/clear.
- [x] Indexed, bounded expiration batches and automatic worker lifecycle.
- [x] Startup catch-up, clean shutdown, contention handling and retry.
- [x] Maintenance configuration, last check, last error, next expiry and overdue age.
- [x] Integration coverage for crash/rollback, concurrent renewal, replacement/key reuse, schema changes, foreign keys, worker failure and recovery.
- [x] Benchmark ordinary reads, scheduled writes and expiration throughput.
- [x] Optional fail-closed connection guard and standalone maintenance command.

## Benchmark

Run `python benchmark.py --rows 2000 --reads 100000` against a built extension. An initial Apple Silicon/macOS run (CPython 3.14, SQLite 3.50.4) measured roughly 741k ordinary indexed reads/s and 737k TTL-table reads/s, 59k scheduled expirations/s and 899 automatic expirations/s with the default batch size and polling interval. These are preliminary local measurements, not cross-platform guarantees. Ordinary queries incur no TTL predicate or join; registration adds write-side trigger and metadata overhead.

The main success criterion: add TTL to an existing SQLite table without changing how it is queried or having to remember cleanup. If maintenance stops working, inspect status or choose guarded query admission.

## License

Apache-2.0. Vendored SQLite headers retain their upstream public-domain notices.

## Related Work

- [DiskCache](https://grantjenks.com/docs/diskcache/tutorial.html) provides per-key TTL on SQLite through a Python cache API. Its expiration machinery is worth studying.
- [sqlite3-partitioner](https://github.com/nuuskamummu/Sqlite3_partitioner) uses time-partitioned virtual tables and explicit partition cleanup, rather than expiring individual rows in existing tables.
- SQLite's [echo virtual table](https://github.com/sqlite/sqlite/blob/master/src/test8.c) wraps an ordinary table and is a useful reference if we revisit the hard TTL design.

## References

- [SQLite Run-Time Loadable Extensions](https://sqlite.org/loadext.html)
- [SQLite Auto-Extension Registration](https://sqlite.org/c3ref/auto_extension.html)
- [SQLite Transactions](https://sqlite.org/lang_transaction.html)
- [SQLite Commit Hooks](https://sqlite.org/c3ref/commit_hook.html)
- [SQLite Authorizer](https://sqlite.org/c3ref/set_authorizer.html)
