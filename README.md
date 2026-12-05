# SQLite TTL

A SQLite extension for tables with a time to live (TTL) on rows.

SQLite is an excellent embedded database. But if I want to expire rows in a cache or a session store, I have to remember to include a predicate in every query and periodically delete the expired rows. I'd like to be able to designate a column as the expiration time and have SQLite do the filtering for me.

The goal of this project is to explore an implementation using SQLite's virtual table interface. Underneath the virtual table is an ordinary SQLite table. We get to use SQLite to implement the table itself, and the extension adds the TTL semantics.

**Status:** Design proposal. There is no implementation yet.

## Example

Imagine loading the extension and creating a table like this:

```sql
.load ./sqlite-ttl

CREATE VIRTUAL TABLE sessions USING ttl(
    id INTEGER PRIMARY KEY,
    data BLOB,
    expires_at INTEGER
);

INSERT INTO sessions (id, data, expires_at)
VALUES (1, 'session data', unixepoch() + 3600);

SELECT * FROM sessions WHERE id = 1;
```

An hour later, the same query returns no rows. There is no need to include `expires_at` in the query. It shouldn't matter whether the query is a point lookup, a scan, a join, or an aggregate.

The SQL syntax is provisional. One option would be to allow exactly one column of a designated type:

```sql
CREATE VIRTUAL TABLE sessions USING ttl(
    id INTEGER PRIMARY KEY,
    data BLOB,
    expires_at TTL
);
```

Alternatively, the column could be explicitly named in the module arguments. I'd like to support TTL for arbitrary table schemas rather than just a key-value cache.

## Semantics

- Store expiration as absolute Unix time in seconds initially.
- A row is live if its expiration is strictly greater than the evaluation time. NULL means no expiration.
- A row becomes logically invisible when it expires, independently of physical deletion.
- Expired rows don't participate in reads, joins, aggregates, updates or deletes through the virtual table.
- A new row should be able to reuse an expired key without waiting for a purge.
- Updating a live row's expiration should work like an ordinary update.
- Rows may remain in the backing table until they are purged. Purging should be incremental, transactional, and safe to interrupt.

I'd start by evaluating time consistently within each statement. I think there is an interesting question about whether expiry should be stable across an entire transaction, especially in a read transaction. We should specify the behavior before claiming snapshot semantics.

## Implementation

SQLite's [virtual table mechanism](https://sqlite.org/vtab.html) allows an extension to implement a table while SQLite handles SQL parsing and much of query execution.

When a TTL table is created, the extension creates an ordinary backing (shadow) table with the user-defined columns and an index on the expiry column. The virtual table exposes the same columns.

Conceptually, the underlying query is something like:

```sql
SELECT id, data, expires_at
FROM sessions_data
WHERE (expires_at IS NULL OR expires_at > :as_of)
  AND id = :id;
```

The user never needs to write that first predicate. The extension builds and executes it while implementing the virtual table cursor.

### Virtual Table Methods

- `xCreate` and `xConnect`: create or locate the backing table and declare the visible schema.
- `xBestIndex`: identify constraints and orderings that can be pushed down to SQLite. Only claim constraints have been handled when the implementation actually enforces them with equivalent semantics.
- `xFilter`: choose the statement time and execute a parameterized backing-table query with the additional expiration predicate.
- `xNext`, `xEof`, `xColumn`, and `xRowid`: expose the results.
- `xUpdate`: implement writes and conflict behavior. When a key conflicts only with an expired row, handle the old row and new write atomically.
- `xDisconnect` and `xDestroy`: release resources and manage the backing table lifecycle.

The backing table should use the same database connection so that changes are covered by the enclosing SQLite transaction. We need to test nested statement execution, cursor lifetime, savepoints, rollback, conflict modes and locking carefully.

### Indexes

SQLite doesn't let us create ordinary indexes directly on a virtual table. There will need to be some way to declare indexes on the backing table and make the virtual table aware of them.

For example, the module could accept index declarations as part of the table definition. Another option is an extension function for creating indexes associated with a TTL table. We should start by supporting rowid or a single integer primary key efficiently, and measure indexed point lookup overhead against an ordinary table.

A major concern is preserving SQLite's performance for non-expiry-related queries. The planner should be able to exploit useful constraints and indexes instead of turning every read into a scan of the whole backing table.

### Purging Expired Rows

I'd keep logical expiration independent of maintenance. An application should never have to call a cleanup function to get correct reads.

A possible cleanup API:

```sql
SELECT ttl_purge('sessions', 1000);
```

This would delete up to 1,000 expired rows and return the number deleted. A caller could run it periodically, or as part of another maintenance operation. Since SQLite is embedded, the extension can't guarantee background cleanup when no application is running.

The expiry index should let us find the next expired row without scanning the whole table. Deleting rows generally makes pages reusable; returning disk space to the operating system is a separate question.

## Open Questions

- Can we preserve arbitrary column types, defaults, collations and constraints?
- What should uniqueness mean when one of the conflicting rows is expired?
- How do we handle compound primary keys and WITHOUT ROWID tables?
- How do foreign keys work when a referenced row becomes logically invisible?
- SQLite does not currently support [UPSERT syntax on virtual tables](https://sqlite.org/lang_upsert.html). Can we support the desired key-reuse behavior with ordinary INSERT and INSERT OR REPLACE?
- Can a caller explicitly query expired rows for diagnostics without bypassing normal behavior accidentally?
- Can we support expiration resolution finer than seconds?
- How should schema changes, backup, restore and table renaming work?

I wouldn't promise full compatibility with ordinary SQLite tables in the first version. Some SQL features, such as foreign-key relationships involving virtual tables, may have to be excluded.

## First Version

I'd like to start small:

- [ ] Implement a loadable C extension registering a writable virtual table module.
- [ ] Support a single integer primary key, arbitrary payload columns and a nullable integer expiry column.
- [ ] Create an ordinary backing table and expiry index.
- [ ] Make expired rows automatically invisible to all supported reads.
- [ ] Support equality lookups and basic scans, inserts, updates and deletes.
- [ ] Implement explicit, bounded purging.
- [ ] Test the expiration boundary, key reuse, NULL expiration, updates and rollback.
- [ ] Benchmark lookup, scan and write performance relative to a regular SQLite table.

The primary test is that application code can forget about TTL entirely when querying a TTL table. The storage should continue to behave like SQLite.

## Related Work

I haven't found an existing general-purpose SQLite extension that provides automatic, per-row expiration for arbitrary relational queries. There are a couple of close relatives worth looking at:

- [sqlite3-partitioner](https://github.com/nuuskamummu/Sqlite3_partitioner) implements virtual tables backed by ordinary SQLite tables partitioned by time, with configurable retention and explicit cleanup. The unit of retention is the partition, rather than the individual row. Its use of shadow tables and constraint pushdown is especially relevant.
- [DiskCache](https://grantjenks.com/docs/diskcache/tutorial.html) provides per-key TTL on top of SQLite, but through a Python cache API rather than arbitrary SQL queries. This project would move that filtering behavior to the SQL table interface.

## References

- [The Virtual Table Mechanism of SQLite](https://sqlite.org/vtab.html)
- [Run-Time Loadable Extensions](https://sqlite.org/loadext.html)
- [Deterministic SQL Functions](https://sqlite.org/deterministic.html)
