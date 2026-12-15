# SQLite TTL API Reference

## SQL Functions

The SQL API is available on connections that have loaded or registered the
native extension. The functions return SQLite values and raise SQLite errors
on invalid arguments or database errors.

### ttl_enable(table)

Register a table in the main database for expiration. The table must exist
and have a single explicitly declared INTEGER, TEXT or BLOB primary key. Version 0.3 also accepts declarations with TEXT affinity (for example CHAR(32) and
VARCHAR(100)).
Registration creates internal metadata and triggers but does not change the
table's columns or indexes. Calling it again validates an existing
registration. Returns 1 on success.

### ttl_set(table, id, seconds)

Schedule expiration of an existing registered row `id` after `seconds`
seconds. The key must be an integer, text, or blob. The TTL must be an integer;
zero or negative values make the row immediately eligible for deletion.
Replacing an existing expiration renews the deadline relative to the current
time. Returns 1 on success.

### ttl_clear(table, id)

Remove a scheduled expiration from a registered row. Returns 1 on success.
Clearing a deadline does not remove the row.

### ttl_is_alive(table, id)

Return 1 if the row exists in the current SQLite snapshot and either has no
expiration or its expiration is strictly later than the current Unix time.
Return 0 for a missing row or a deadline at or before the current time,
even if maintenance has not yet deleted the expired row.

### ttl_expires_at(table, id)

Return the expiration deadline in whole Unix seconds, including deadlines
that have already passed but whose rows remain. Return NULL for a missing
row or a row without a deadline. Use `ttl_is_alive` to distinguish those
cases when necessary.

Both functions require a valid TTL registration, support the same key
types and comparison semantics as `ttl_set`, and observe the caller's
transaction snapshot. Neither modifies metadata, starts maintenance, nor
deletes rows. They also work on read-only connections. Time is evaluated
against the wall clock at each call, not the transaction's start time.
These are point-in-time checks, not a guarantee that a row will remain
alive for any subsequent operation.

### ttl_config(name[, value])

Get or set a persisted maintenance configuration. The two-argument form
requires a registered table and returns the value on success.

| Setting | Default | Range |
| --- | --- | --- |
| poll_interval_ms | 100 | 10–60,000 |
| batch_size | 100 | 1–10,000 |
| max_lag_seconds | 60 | 1–86,400 |

The first two govern native worker polling and batch size. The last is a
stored application policy hint; it does not itself prevent queries. The
Python guard accepts its own explicit policy parameters.

Audit settings:

| Setting | Default | Range |
| --- | --- | --- |
| audit | 0 | 0 or 1 |
| audit_retention_seconds | 604800 | 0 (indefinite)–2,147,483,647 seconds |

See [Expiration Audit Log](implementation.md#expiration-audit-log)
for transactional semantics and retention.

### ttl_validate()

Return a JSON array of diagnostics for registered tables, including tables
with no scheduled expirations. Each diagnostic contains `table`, `status`
(`warning` or `error`), and `message`. An empty array means no issues
were detected. A missing accepted fingerprint (including pre-0.3 databases)
or changed table definition with intact key and trigger identity is a warning.
Invalid key or trigger identity is an error.

### ttl_accept_schema(table)

Explicitly accept the current table definition after reviewing warnings.
Requires intact registered table, primary key and trigger identity. Does
not recreate triggers or modify deadlines. Returns 1 on success.

### ttl_status()

Return a text representation of current maintenance status. If no worker is
associated with the connection, returns `not running`. Otherwise returns
space-separated key/value fields, such as:

```
worker=running last_check=1796493332 last_rc=0 next_expiry=none overdue_seconds=0 consecutive_errors=0
```

- `last_check`: Unix timestamp of the last successful check (0 before the
  first success).
- `last_rc`: most recent SQLite result code (0 on success).
- `next_expiry`: oldest outstanding expiration in Unix seconds or `none`.
- `overdue_seconds`: age of the earliest overdue deadline, or zero.
- `consecutive_errors`: number of consecutive failed maintenance checks.
- `metadata_rc`: SQLite error code when metadata cannot be read (if present,
  `next_expiry` and `overdue_seconds` may be unavailable).

A heartbeat can be recent even if a batch left overdue rows behind. Use
both the maintenance status and the oldest deadline to assess health.

### ttl_auto_register()

Register initialization of the extension on future connections opened by the
same SQLite library instance in the current process. This is the native
function used by `sqlite3ttl.install()`. Returns 1 on success.

## Python Bindings

### sqlite3ttl.install()

Load the native library on a temporary connection and register it for future
connections. Calling the function multiple times is permitted. Existing
connections are not modified. No adapter methods are monkey-patched.

### sqlite3ttl.load(connection)

Load the native extension onto an existing `sqlite3.Connection`. Native
extension loading is temporarily enabled and then disabled, including on
loading errors. Requires an SQLite adapter with extension loading enabled.

Both functions return None.

### sqlite3ttl.is_alive(db, table, id)

Return a Boolean using `ttl_is_alive(table, id)` on the supplied connection.

### sqlite3ttl.expires_at(db, table, id)

Return an integer Unix timestamp or None using `ttl_expires_at(table, id)`
on the supplied connection. Neither function opens a second connection or
commits the caller's transaction.

## Guarded Connections

### sqlite3ttl.guard.guarded_connect

```python
guarded_connect(database, *args, max_lag_seconds=60,
                max_check_age_seconds=5, startup_timeout=3,
                on_stale='error', wait_timeout=3, **kwargs)
```

Return a `GuardedConnection`, a subclass of the standard SQLite connection,
for a writable, already-configured TTL database. SQLite connection arguments
are accepted except for a custom factory. On startup it waits for the first
healthy maintenance check, bounded by `startup_timeout`.

The guard checks before connection or cursor execute, executemany, and
executescript (once per script). It checks the worker's last result, freshness
and overdue age. `on_stale='wait'` waits for a bounded period outside
transactions. `on_stale='error'` fails immediately. The check does not cover
individual rows returned by result iteration, statements within a script,
raw base-class calls, other connections, or existing read snapshots.

### GuardedConnection.maintenance_status()

Return the status fields as a dictionary. Available when admission is blocked.

### GuardedConnection.check_health()

Return verified maintenance status or raise `TTLUnavailableError`.

### TTLUnavailableError

Subclass of `sqlite3.OperationalError`. Raised when maintenance health
cannot be verified within configured bounds. Commit, rollback, and close
remain callable even when the guard rejects SQL.

## Command-Line Interface

`sqlite3ttl DATABASE [DATABASE ...] [--status-interval SECONDS]`

Keep native maintenance workers alive for existing configured databases.
The status interval defaults to one second.
