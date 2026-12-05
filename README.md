# SQLite TTL

Automatic expiration for rows in ordinary SQLite tables.

SQLite is an excellent embedded database. I'd like to be able to take any existing table, specify a time to live (TTL) for some of its rows, and have SQLite delete them when they expire. I don't want to change how I query the table, rebuild its indexes, or remember to run a cleanup job.

The idea is to make expiration work more like auto-vacuum: configure it once and let maintenance happen automatically.

**Status:** Design proposal. No implementation yet. All APIs below are provisional.

## Example

```sql
.load ./sqlite-ttl

CREATE TABLE sessions (
    id INTEGER PRIMARY KEY,
    data BLOB
);

SELECT ttl_enable('sessions');
SELECT ttl_start();

BEGIN;
INSERT INTO sessions VALUES (42, 'session data');
SELECT ttl_set('sessions', 42, 3600);
COMMIT;

SELECT * FROM sessions WHERE id = 42;
```

The row becomes eligible for deletion after an hour. A maintenance worker deletes it automatically. Ordinary queries don't need an expiration predicate.

This is a soft TTL system. The row may remain visible for a short time after its expiration. The goal is to make that delay small, measurable, and configurable, not to implement instantaneous logical expiration.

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
    row_id INTEGER NOT NULL,
    set_at INTEGER NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (table_id, row_id)
);

CREATE INDEX _ttl_due ON _ttl_entries (expires_at, table_id, row_id);
```

A separate registry maps table IDs to registered table names and primary-key columns. Initially, require an explicitly declared INTEGER PRIMARY KEY, rather than an anonymous rowid or arbitrary composite key.

The indexed absolute deadline makes finding the next expiration cheap. The original time and TTL are useful for inspection. A later version could use a generated column for the deadline.

`ttl_set(table, id, seconds)` sets or replaces a deadline for an existing row. `ttl_clear(table, id)` removes it. No TTL entry means the row never expires. Setting an expiration in the past makes it immediately eligible for cleanup. The metadata is part of the enclosing transaction, including rollback and savepoints.

## Automatic Maintenance

Maintenance is the interesting part of the project. I'd like to make it difficult for a user to accidentally stop expiring rows.

### A Background Worker

The extension starts a worker using its own SQLite connection to the same database file. It reads the earliest deadline from the expiration index and sleeps until that deadline (with a bounded polling interval to discover changes from other connections).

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

- Start automatically when the extension is initialized for a configured writable file database, subject to an explicit opt-in policy.
- Catch up after downtime or application restart.
- Stop and join workers cleanly when their owning extension context closes. Avoid starting one worker per connection.
- Coordinate multiple processes with ordinary SQLite transactions; a second worker must not act on a stale batch selected before acquiring the write lock.
- Provide a standalone maintenance executable for databases that must expire rows even when no application has them open.

There is no server in SQLite. A loadable extension cannot run while the process is stopped or the computer is asleep. A standalone daemon or scheduled process is needed for maintenance during that time. In-memory and unusual VFS databases are out of scope initially.

### Why Not a Commit Hook?

SQLite's full [auto-vacuum](https://sqlite.org/pragma.html#pragma_auto_vacuum) runs at commit. That is the experience I'd like, but SQLite's [commit hook](https://sqlite.org/c3ref/commit_hook.html) cannot execute changes on the connection that invoked it. The progress handler has similar restrictions.

### WAL-Hook Maintenance

There is a particularly attractive option for WAL-mode databases: [sqlite3_wal_hook()](https://sqlite.org/c3ref/wal_hook.html) runs after a write commits and releases its write lock. Unlike the commit hook, this callback permits database reads and writes.

Support a bounded, synchronous sweep after application commits, without requiring a background thread. A proposed mode setting:

```sql
SELECT ttl_config('maintenance', 'wal');
-- Alternatives: 'timer', 'hybrid', 'manual'.
```

- **WAL:** Sweep after write commits, subject to a minimum interval and batch/time budget.
- **Timer:** Use a separate worker, including when the application is idle.
- **Hybrid:** Sweep opportunistically after commits and use a timer to handle idle periods.
- **Manual:** Run only when explicitly requested.

Guard against recursive cleanup callbacks. Preserve automatic checkpoint behavior: SQLite's WAL hook and auto-checkpoint use the same callback slot, so they cannot be installed independently. Require explicit ownership of that hook, support cooperation with another host-owned hook, and do not silently replace an application's callback. Record cleanup failures separately from the already-committed application transaction.

WAL-only maintenance does not run on read-only workload or while idle, and is connection-local. Non-WAL databases need another mode. A wrapper could also perform opportunistic cleanup between transactions without a worker thread.

SQLite also provides [autovacuum_pages](https://sqlite.org/c3ref/autovacuum_pages.html), but it controls page reclamation rather than offering a general SQL maintenance callback. A virtual table's [xSync](https://sqlite.org/vtab.html) is a possible pre-commit mechanism for transactions that write that virtual table, not a general hook for ordinary tables.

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

Proposed configuration:

```sql
SELECT ttl_config('poll_interval_ms', 1000);
SELECT ttl_config('batch_size', 1000);
SELECT ttl_config('max_lag_seconds', 60);
SELECT ttl_config('on_stale', 'error');
SELECT * FROM ttl_status;
```

Possible policies:

- **Continue:** Keep serving queries and report overdue maintenance.
- **Wait:** Request catch-up before admitting queries; impose a timeout and return an error if maintenance cannot catch up.
- **Error:** Reject new queries to protected tables when their known maintenance state is stale, or an outstanding expiry is beyond the configured lag budget.

I would prefer a clear failure over an indefinite wait. Allow diagnostic and repair operations to proceed even when application queries are rejected.

### Where To Enforce the Policy

SQLite's [authorizer](https://sqlite.org/c3ref/set_authorizer.html) can reject access during statement preparation. This is worth investigating for a best-effort extension-only guard, but it is not sufficient for reliable enforcement: already-prepared statements may execute again without authorization, callbacks must not perform SQL on the invoking connection, and an application can open the database without loading the extension.

For stronger enforcement, provide a small connection wrapper that checks maintenance health before executing or reusing prepared statements, and before admitting a new transaction. It can wait for the worker outside transactions or fail with a specific error. It must not wait for a worker while holding a lock the worker needs.

A wrapper protects only clients using it. Long-running queries and read transactions can retain older SQLite snapshots after cleanup commits; a strict lag policy would also need to bound or reject stale snapshots and long-running operations. Do not claim hard TTL or a global availability guarantee.

The first version should prioritize automatic maintenance and honest status reporting. A guarded connection API can follow, with its limitations explicitly documented.

## Row Identity and Schema Changes

An expiration belongs to a particular row's lifetime, not simply to a numeric key. If row 42 is deleted and reinserted, it should not inherit row 42's previous expiration.

Install ordinary triggers on registered tables to clear metadata when a row is deleted or its key changes. Account for SQLite's REPLACE behavior: its implicit delete triggers depend on recursive triggers being enabled. Test replacement, key reuse and foreign-key cascades; if necessary, add insert-side metadata cleanup to ensure a replacement cannot inherit the previous deadline. Require supported trigger settings and validate invariants before trusting metadata.

Table registration should persist a stable identity and validate the schema. A dropped and recreated table with the same name must not inherit old expiration entries. Schema changes should go through explicit unregister/re-register operations initially, and maintenance should stop on a registration mismatch rather than risk deleting from the wrong table.

Automatic maintenance must be safe under crash recovery, concurrent writes, restore from backup, clock changes, expired-row renewal, and disk-full or read-only errors. Physical deletion is separate from reclaiming file space; SQLite's normal vacuum options continue to work.

## First Version

- [ ] Loadable C extension with persistent registration and expiration metadata.
- [ ] TTL for a single named integer primary key on existing tables.
- [ ] Transactional set, clear, and deletion metadata cleanup.
- [ ] Indexed, bounded expiration batches with ordinary SQLite deletes.
- [ ] WAL-hook maintenance with bounded sweeps, recursion protection, and checkpoint coordination.
- [ ] Automatically started background maintenance for supported file databases, with optional hybrid mode.
- [ ] Startup catch-up, clean shutdown, contention handling and recovery.
- [ ] Expose maintenance status, next expiry, backlog age and last error.
- [ ] Test crash/rollback, concurrent renewal, replacement and key reuse, schema changes, constraints, and worker failure.
- [ ] Benchmark ordinary reads, scheduled writes, and expiration throughput.
- [ ] Explore a fail-closed connection wrapper and a standalone maintenance executable.

The main success criterion: I can add TTL to an existing SQLite table without changing how I query it or having to remember to clean it up. If maintenance stops working, I can find out quickly and, if desired, refuse to serve more queries.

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
