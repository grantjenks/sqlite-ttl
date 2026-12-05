"""Keep the native SQLite TTL worker alive for one or more databases."""

import argparse
import contextlib
import math
import pathlib
import signal
import sqlite3
import sys
import time

from . import load
from .guard import _status


def _positive(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive interval")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", nargs="+", type=pathlib.Path,
                        help="existing, TTL-configured SQLite database")
    parser.add_argument("--status-interval", type=_positive, default=1.0,
                        help="seconds between status/error checks (default: 1)")
    args = parser.parse_args(argv)
    stop_requested = False

    def request_stop(signum, frame):
        nonlocal stop_requested
        stop_requested = True

    handlers = {}
    try:
        signals = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGBREAK"):
            signals.append(signal.SIGBREAK)
        for sig in signals:
            handlers[sig] = signal.signal(sig, request_stop)
        with contextlib.ExitStack() as stack:
            connections = []
            for path in args.database:
                # Refuse to silently create a new database on typo.
                uri = path.resolve().as_uri() + "?mode=rw"
                db = stack.enter_context(contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1)))
                load(db)
                if _status(db).get("worker") != "running":
                    raise RuntimeError(f"{path}: TTL is not configured or worker unavailable")
                connections.append((path, db))
                print(f"Maintaining {path}", flush=True)
            previous = {}
            deadline = time.monotonic() + args.status_interval
            while not stop_requested:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(.1, remaining))
                    continue
                deadline = time.monotonic() + args.status_interval
                for path, db in connections:
                    try:
                        status = _status(db)
                        error = None
                        if status.get("worker") != "running" or "metadata_rc" in status or status.get("last_rc") != "0":
                            error = (status.get("worker"), status.get("last_rc"), status.get("metadata_rc"))
                    except (sqlite3.Error, ValueError) as exc:
                        error = str(exc)
                    # Log recurring problems once, then a recovery message.
                    if error != previous.get(path):
                        if error:
                            print(f"{path}: maintenance error: {error}", file=sys.stderr, flush=True)
                        elif path in previous:
                            print(f"{path}: maintenance recovered", file=sys.stderr, flush=True)
                        previous[path] = error
    except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
        print(f"sqlite3ttl: {exc}", file=sys.stderr)
        return 1
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
