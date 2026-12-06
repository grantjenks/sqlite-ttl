"""Load the native sqlite3ttl extension into Python's standard SQLite adapter."""

from pathlib import Path
import sqlite3
import sys
import threading

__version__ = "0.4.0"
__all__ = ["install", "load", "is_alive", "expires_at"]

_install_lock = threading.Lock()
_installed = False


def _extension_path():
    suffix = {"darwin": ".dylib", "win32": ".dll"}.get(sys.platform, ".so")
    path = Path(__file__).resolve().parent / ("sqlite-ttl" + suffix)
    if not path.is_file():
        raise RuntimeError(
            "The sqlite3ttl native library is missing. Install a platform wheel "
            "or build the package from source with a supported C compiler."
        )
    return str(path)


def load(connection: sqlite3.Connection) -> None:
    """Load TTL into an existing connection.

    Temporarily enable native extension loading and disable it again, even if
    loading fails. Python's sqlite3 API has no getter for the old policy, so
    callers should note that this leaves extension loading disabled.
    """
    if sqlite3.sqlite_version_info < (3, 31, 0):
        raise RuntimeError("sqlite3ttl requires SQLite 3.31.0 or newer")
    enable = getattr(connection, "enable_load_extension", None)
    loader = getattr(connection, "load_extension", None)
    if enable is None or loader is None:
        raise RuntimeError(
            "This Python sqlite3 build does not support loadable SQLite extensions. "
            "Use a Python build with extension loading enabled."
        )
    path = _extension_path()
    try:
        enable(True)
    except (sqlite3.Error, NotImplementedError) as error:
        raise RuntimeError(
            "This Python sqlite3 build could not enable SQLite extension loading."
        ) from error
    try:
        loader(path)
    finally:
        enable(False)


def install() -> None:
    """Register TTL for future sqlite3 connections in the current process.

    Existing connections are not modified; use load(connection) for those.
    No Python adapter methods or process-global import behavior are patched.
    The native library remains loaded so SQLite's auto-extension registration
    stays valid.
    """
    global _installed
    with _install_lock:
        if _installed:
            return
        connection = sqlite3.connect(":memory:")
        try:
            load(connection)
            connection.execute("SELECT ttl_auto_register()").fetchone()
        finally:
            connection.close()
        _installed = True

def _lookup(db, statement, table, id):
    cursor = db.cursor()
    try:
        cursor.row_factory = None
        cursor.execute(statement, (table, id))
        return cursor.fetchone()[0]
    finally:
        cursor.close()


def is_alive(db, table, id):
    """Return whether a registered row exists and has not expired."""
    return bool(_lookup(db, "SELECT ttl_is_alive(?, ?)", table, id))


def expires_at(db, table, id):
    """Return the row's Unix expiration time, or None if missing or unscheduled."""
    return _lookup(db, "SELECT ttl_expires_at(?, ?)", table, id)
