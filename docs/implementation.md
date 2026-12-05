# Implementation Details

SQLite TTL is based on a simple observation: SQLite is good at storing and
deleting rows. If all we need is expiration, why implement another table
engine?

A virtual table could hide expired rows at query time but would need to
reimplement much of the ordinary table interface. SQLite does not support
all ordinary SQL features, such as UPSERT, on virtual tables. By keeping
normal SQLite tables, reads use the ordinary query planner and indexes
without an extra predicate or join.

The tradeoff is eventual expiration. A row remains in queries until
maintenance deletes it.

## Metadata

The extension uses ordinary tables:

- `_ttl_tables` registers table names, primary-key column names, and a
  random table identity token.
- `_ttl_entries` records row deadlines.
- `_ttl_config` stores database-level configuration.
- `_ttl_schema` stores accepted schema definitions and trigger identities.
- `_ttl_audit` optionally records committed TTL deletions.

The expiration table is defined as follows (shown without schema qualifiers):

```sql
CREATE TABLE _ttl_entries (
    table_name TEXT NOT NULL,
    row_id BLOB NOT NULL,
    set_at INTEGER NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (table_name, row_id)
);
CREATE INDEX _ttl_due ON _ttl_entries (expires_at, table_name, row_id);
```

The expiry index makes finding the next due entry inexpensive. BLOB affinity
preserves the actual key type rather than converting numeric-looking text
to integers. Scheduling a deadline first resolves the stored primary key
using the table's comparison semantics.

The original prototype stored metadata keys with INTEGER affinity.
Databases created by that prototype continue to work with integer keys;
create a fresh database for text and blob keys until a migration is provided.

## Background Maintenance

Maintenance runs on a native thread with its own SQLite connection. Each
pass checks the expiration index without taking the write lock when no work
is due. When records are due:

1. Start an immediate write transaction.
2. Find due entries in expiration order, bounded by the batch size.
3. Validate the table's registered identity and primary key.
4. Delete rows using their typed primary-key values and clear the metadata.
5. Commit.

Renewals, removal of expiration metadata and deletion serialize through
ordinary SQLite transactions. The worker implements bounded busy handling
and retries with backoff after failures. Any constraint or trigger failure
rolls back the affected batch and leaves the deadline in place; one blocked
row can consequently delay later rows. Status exposes the error.

Rows deleted by the worker can make pages reusable. Reclaiming space from
the database file is still a job for SQLite's vacuum and auto-vacuum.

### Lifecycle

The extension registers SQLite functions with
[`sqlite3_create_function_v2`](https://sqlite.org/c3ref/create_function.html).
The destructor releases a connection's reference to its database worker.
A reference-counted registry shares a worker between participating
connections to the same database file in a process. When the last reference
is released, the worker's condition variable is signaled and the thread is
joined. Internal connections are excluded from automatic registration to
avoid recursively creating workers.

On Unix, worker synchronization uses pthreads; Windows uses native threads,
SRW locks, and condition variables. The native library remains resident so
automatic registration via [`sqlite3_auto_extension`](https://sqlite.org/c3ref/auto_extension.html)
remains valid. The worker starts again when a configured database is opened.
An idle database in an exiting process cannot maintain itself.

### Why Not a Commit Hook?

SQLite's commit hook can veto a commit but may not execute SQL on the
calling connection. A WAL hook can run after commit but only sees write
transactions in WAL mode and shares the automatic checkpoint callback slot.
Neither helps an idle database. A periodic worker is independent of these
callbacks.

- [Commit and rollback hooks](https://sqlite.org/c3ref/commit_hook.html)
- [WAL hook](https://sqlite.org/c3ref/wal_hook.html)
- [Auto-vacuum](https://sqlite.org/pragma.html#pragma_auto_vacuum)

## Expiration Audit Log

Auditing is optional and disabled by default. Enable it per database:

```sql
SELECT ttl_config('audit', 1);
SELECT ttl_config('audit_retention_seconds', 604800);
SELECT * FROM _ttl_audit ORDER BY id;
```

The audit table is:

```sql
CREATE TABLE _ttl_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    row_id BLOB NOT NULL,
    expires_at INTEGER NOT NULL,
    deleted_at INTEGER NOT NULL
);
CREATE INDEX _ttl_audit_retention ON _ttl_audit (deleted_at);
```

Record only rows actually deleted directly by TTL maintenance, not manual
deletes, missing rows, or indirectly cascaded rows. Preserve the stored
primary-key type. Insert the audit record in the same transaction as the
deletion; if either fails, roll back both. The log contains no row payload.

The event ID increases across committed events, including after retention
cleanup. Consumers can poll with `WHERE id > ? ORDER BY id` and persist
their own cursor. This is an audit trail and a lightweight transactional
outbox, not a guaranteed delivery mechanism. A slow consumer can miss
events after retention expires.

The native worker also deletes audit records older than
`audit_retention_seconds` in bounded batches, even when no application
rows are due. A value of zero means retain indefinitely; the
default is seven days (604800 seconds). Disabling auditing stops new
events but does not clear the existing log or stop retention. Applications
may explicitly delete audit records if they no longer need them. The audit
table is not itself TTL-registered, so cleanup does not generate events.

No Python worker, Django signal, or callback is required. Audit information
is subject to the same database access controls as other tables; retention
is not a guarantee of physical erasure.

## Row Identity

An expiration belongs to a particular lifetime of a row, not just its
primary key. Registration installs INSERT, DELETE and key-change UPDATE
triggers to clear matching metadata. The insert trigger also protects
against reuse after SQLite REPLACE operations.

The worker validates the table's registration and trigger markers before
deleting. Dropping and recreating a table invalidates its registration rather
than letting old deadlines delete rows from a new table. Schema changes with intact primary-key and trigger definitions produce a
warning until explicitly accepted with `ttl_accept_schema(table)`. Other
identity changes are errors. This does not repair a rebuild or rename.
Existing pre-0.3 registrations lack a schema snapshot; validation warns
until the developer reviews and accepts the current definition. Their
existing marker-based validation and expiration behavior are preserved.

## Maintenance Health

A successful maintenance check can leave a backlog. For that reason status
reports both the last successful check and the earliest deadline. The
optional Python guard uses those signals and the last SQLite result code
to check query admission.

SQLite's [authorizer](https://sqlite.org/c3ref/set_authorizer.html) is a
statement preparation mechanism. Reusing a previously prepared statement
need not invoke it. So the guard checks application-level execution rather
than pretending an extension can reliably block all SQLite reads.
Long-running statements and existing snapshots can still contain expired
rows. The guard is for cooperating applications, not a security boundary.

## Related Work

- [DiskCache](https://grantjenks.com/docs/diskcache/tutorial.html) supports
  per-key expiration through a Python cache API built on SQLite.
- [sqlite3-partitioner](https://github.com/nuuskamummu/Sqlite3_partitioner)
  implements time-partitioned virtual tables and partition retention.
- SQLite's [echo virtual table](https://github.com/sqlite/sqlite/blob/master/src/test8.c)
  wraps ordinary tables and is a useful reference for another possible
  implementation.
