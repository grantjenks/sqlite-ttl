"""Optional SQLite TTL integration for Django.

Add "sqlite3ttl.django" to INSTALLED_APPS to load the native extension
on newly opened SQLite connections.
"""


def _instance_key(instance, using):
    from django.db import connections

    if instance._state.adding or instance.pk is None:
        raise ValueError("TTL requires a saved model instance")
    alias = instance._state.db if using is None else using
    if alias is None:
        raise ValueError("TTL requires a saved model instance with a database alias")
    db = connections[alias]
    if db.vendor != "sqlite":
        raise ValueError("TTL requires a SQLite database")
    pk = instance._meta.pk
    if len(instance._meta.pk_fields) != 1:
        raise ValueError("TTL requires a single-column primary key")
    return db, instance._meta.db_table, pk.get_db_prep_value(instance.pk, db)


def set_ttl(instance, seconds, using=None):
    """Schedule expiration of a saved instance in the current transaction."""
    db, table, key = _instance_key(instance, using)
    with db.cursor() as cursor:
        cursor.execute("SELECT ttl_set(%s, %s, %s)", [table, key, seconds])
        return cursor.fetchone()[0]


def clear_ttl(instance, using=None):
    """Remove the expiration of a saved instance in the current transaction."""
    db, table, key = _instance_key(instance, using)
    with db.cursor() as cursor:
        cursor.execute("SELECT ttl_clear(%s, %s)", [table, key])
        return cursor.fetchone()[0]


def is_alive(instance, using=None):
    """Return whether the saved instance still exists and has not expired."""
    db, table, key = _instance_key(instance, using)
    with db.cursor() as cursor:
        cursor.execute("SELECT ttl_is_alive(%s, %s)", [table, key])
        return bool(cursor.fetchone()[0])


def expires_at(instance, using=None):
    """Return the instance's Unix expiration time, or None."""
    db, table, key = _instance_key(instance, using)
    with db.cursor() as cursor:
        cursor.execute("SELECT ttl_expires_at(%s, %s)", [table, key])
        return cursor.fetchone()[0]
