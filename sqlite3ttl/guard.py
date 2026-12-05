"""Opt-in query admission for databases maintained by sqlite3ttl.

This is a health check for cooperating applications, not a hard TTL or
security boundary: a check is separate from the statement it admits and old
SQLite snapshots can remain visible.
"""

import math
import sqlite3
import time


class TTLUnavailableError(sqlite3.OperationalError):
    """Maintenance state could not be verified within the configured bounds."""


def _interval(name, value, minimum=0):
    value = float(value)
    if not math.isfinite(value) or value < minimum:
        raise ValueError(f"{name} must be finite and >= {minimum}")
    return value


def _status(connection):
    # Bypass query admission and any application row factory for this read.
    cursor = sqlite3.Connection.cursor(connection)
    cursor.row_factory = None
    try:
        row = cursor.execute("SELECT ttl_status()").fetchone()
    finally:
        cursor.close()
    if row is None:
        raise ValueError("TTL status returned no row")
    raw = row[0]
    if isinstance(raw, bytes):
        raw = raw.decode("ascii")
    if not isinstance(raw, str):
        raise ValueError("unexpected TTL status type")
    return dict(part.split("=", 1) for part in raw.split() if "=" in part)


def _check_status(status, max_lag_seconds, max_check_age_seconds):
    if status.get("worker") != "running":
        raise TTLUnavailableError("TTL worker isn't running")
    try:
        last_check = int(status["last_check"])
        last_rc = int(status["last_rc"])
        overdue = int(status["overdue_seconds"])
        if "metadata_rc" in status or overdue < 0:
            raise ValueError("metadata status unavailable")
    except (KeyError, ValueError, TypeError) as exc:
        raise TTLUnavailableError("TTL maintenance status is incomplete") from exc
    if last_rc:
        raise TTLUnavailableError(f"TTL maintenance failed (SQLite code {last_rc})")
    age = time.time() - last_check
    if not last_check or age < -1 or age > max_check_age_seconds:
        raise TTLUnavailableError("TTL maintenance check is stale")
    if overdue > max_lag_seconds:
        raise TTLUnavailableError(f"TTL expiration is overdue by {overdue} seconds")
    return status


class GuardedCursor(sqlite3.Cursor):
    """Cursor that checks maintenance before admitting each SQL operation."""

    def execute(self, sql, parameters=(), /):
        self.connection.check_health()
        return super().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters, /):
        self.connection.check_health()
        return super().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script, /):
        # Checks once before the script; not before every individual statement.
        self.connection.check_health()
        return super().executescript(sql_script)


class GuardedConnection(sqlite3.Connection):
    """Standard SQLite connection with opt-in maintenance admission checks.

    The target database must already have a registered TTL table. A separate
    ordinary connection is appropriate for setup, diagnostics and repairs.
    """

    def __init__(self, *args, max_lag_seconds=60, max_check_age_seconds=5,
                 startup_timeout=3, on_stale="error", wait_timeout=3, **kwargs):
        from . import load

        self.max_lag_seconds = _interval("max_lag_seconds", max_lag_seconds)
        self.max_check_age_seconds = _interval("max_check_age_seconds", max_check_age_seconds, 1)
        self.wait_timeout = _interval("wait_timeout", wait_timeout)
        startup_timeout = _interval("startup_timeout", startup_timeout)
        if on_stale not in {"error", "wait"}:
            raise ValueError("on_stale must be 'error' or 'wait'")
        self.on_stale = on_stale
        super().__init__(*args, **kwargs)
        try:
            load(self)
            # Startup waits for the first maintenance check and catch-up.
            self._await_health(startup_timeout)
        except BaseException:
            self.close()
            raise

    def maintenance_status(self):
        """Inspect raw status even when normal SQL is blocked."""
        try:
            return _status(self)
        except (sqlite3.Error, ValueError) as exc:
            raise TTLUnavailableError("Could not read TTL maintenance status") from exc

    def _await_health(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            try:
                return _check_status(self.maintenance_status(), self.max_lag_seconds,
                                     self.max_check_age_seconds)
            except TTLUnavailableError:
                # Never wait inside a transaction, which may retain locks the
                # maintenance worker needs. Let callers roll back or commit.
                remaining = deadline - time.monotonic()
                if self.in_transaction or remaining <= 0:
                    raise
                time.sleep(min(0.05, remaining))

    def check_health(self):
        """Return verified status, or raise TTLUnavailableError."""
        timeout = self.wait_timeout if self.on_stale == "wait" else 0
        return self._await_health(timeout)

    def cursor(self, factory=GuardedCursor):
        if not isinstance(factory, type) or not issubclass(factory, GuardedCursor):
            raise TypeError("GuardedConnection requires a GuardedCursor factory")
        return super().cursor(factory)

    def execute(self, sql, parameters=(), /):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters, /):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script, /):
        return self.cursor().executescript(sql_script)

    # commit(), rollback() and close() intentionally retain their original
    # behavior so health failures cannot prevent releasing SQLite locks.


def guarded_connect(database, *args, max_lag_seconds=60,
                    max_check_age_seconds=5, startup_timeout=3,
                    on_stale="error", wait_timeout=3, **kwargs):
    """Open a guard-enabled connection using the stdlib adapter.

    SQLite's usual connection arguments are accepted except a custom factory.
    The guard checks health before each execute, executemany, or executescript,
    including explicit BEGIN. The check does not cover each row of a result,
    all statements within a script, raw base-class calls, other SQLite APIs,
    other connections or pre-existing transaction snapshots. Wait mode polls
    maintenance only outside transactions and has a bounded timeout.
    """
    if "factory" in kwargs:
        raise TypeError("guarded_connect supplies its own connection factory")

    def factory(*a, **kw):
        return GuardedConnection(*a, max_lag_seconds=max_lag_seconds,
                                 max_check_age_seconds=max_check_age_seconds,
                                 startup_timeout=startup_timeout, on_stale=on_stale,
                                 wait_timeout=wait_timeout, **kw)

    return sqlite3.connect(database, *args, factory=factory, **kwargs)
