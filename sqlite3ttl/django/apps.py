"""Register SQLite TTL with Django's connection lifecycle."""
from django.apps import AppConfig
from django.db.backends.signals import connection_created

import sqlite3ttl


def load_ttl(sender, connection, **kwargs):
    """Load the native extension on new SQLite connections only."""
    if connection.vendor == "sqlite":
        sqlite3ttl.load(connection.connection)


class SQLiteTTLConfig(AppConfig):
    name = "sqlite3ttl.django"
    label = "sqlite3ttl"
    verbose_name = "SQLite TTL"

    def ready(self):
        from . import checks  # Register database-aware checks.

        connection_created.connect(
            load_ttl,
            dispatch_uid="sqlite3ttl.django.load_ttl",
            weak=False,
        )
