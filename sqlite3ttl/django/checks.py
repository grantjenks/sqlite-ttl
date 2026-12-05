"""Database-aware TTL checks; no connections are opened by ordinary checks."""
import json

from django.apps import apps
from django.core.checks import Error, Warning, Tags, register
from django.db import DatabaseError, connections, models, router


def _relation_warnings(alias, cursor, tables, app_configs):
    # Consult the actual SQLite foreign-key actions, not merely the model's
    # declared on_delete. Django may leave an ORM cascade as SQL NO ACTION.
    selected = None if app_configs is None else set(app_configs)
    cursor.execute("SELECT name FROM main.sqlite_schema WHERE type='table'")
    existing = {row[0] for row in cursor.fetchall()}
    for model in apps.get_models(include_auto_created=True):
        if selected is not None and model._meta.app_config not in selected:
            continue
        if (model._meta.proxy or model._meta.db_table not in existing
                or not router.allow_migrate_model(alias, model)):
            continue
        cursor.execute(
            "SELECT \"table\", \"from\", on_delete FROM pragma_foreign_key_list(%s, 'main')",
            [model._meta.db_table],
        )
        actual = {(table, column): action for table, column, action in cursor.fetchall()}
        for field in model._meta.local_fields:
            if not isinstance(field, models.ForeignKey):
                continue
            target = field.remote_field.model._meta.db_table
            if target not in tables:
                continue
            action = actual.get((target, field.column))
            on_delete = field.remote_field.on_delete
            # Django >= 6.1 provides DB_* strategies. On older releases
            # only the actual SQLite schema can supply these actions.
            native = any(
                on_delete is getattr(models, name, None)
                for name in ("DB_CASCADE", "DB_SET_NULL", "DB_SET_DEFAULT")
            )
            if action in ("CASCADE", "SET NULL", "SET DEFAULT") and (
                native or on_delete is models.DO_NOTHING
            ):
                continue
            yield Warning(
                f"TTL expiration of {target!r} bypasses Django deletion behavior "
                f"for {model._meta.label}.{field.name} on database {alias!r}.",
                hint="Use a table without incoming dependencies or compatible native "
                     "database constraints. TTL never calls Django's deletion collector.",
                obj=field,
                id="sqlite3ttl.W002",
            )


@register(Tags.database)
def check_ttl(app_configs, **kwargs):
    issues = []
    for alias in kwargs.get("databases") or ():
        db = connections[alias]
        if db.vendor != "sqlite":
            continue
        try:
            with db.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM main.sqlite_schema "
                    "WHERE type='table' AND name='_ttl_tables'"
                )
                if cursor.fetchone() is None:
                    continue
                cursor.execute("SELECT ttl_validate()")
                diagnostics = json.loads(cursor.fetchone()[0])
                for item in diagnostics:
                    error = item["status"] == "error"
                    cls = Error if error else Warning
                    issues.append(cls(
                        f"TTL table {item['table']!r} on database {alias!r}: "
                        f"{item['message']}",
                        hint="Inspect the table registration. Accept a compatible "
                             "schema explicitly; do not automatically restore triggers.",
                        id="sqlite3ttl.E001" if error else "sqlite3ttl.W001",
                    ))
                cursor.execute("SELECT name FROM main._ttl_tables")
                tables = {row[0] for row in cursor.fetchall()}
                issues.extend(_relation_warnings(alias, cursor, tables, app_configs))
        except (DatabaseError, ValueError, TypeError, KeyError) as exc:
            issues.append(Error(
                f"Cannot validate TTL registrations on database {alias!r}: {exc}",
                id="sqlite3ttl.E002",
            ))
    return issues
