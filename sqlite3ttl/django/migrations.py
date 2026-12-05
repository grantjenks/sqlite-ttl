"""Explicit TTL table registration in Django migrations."""
from django.db.migrations.operations.base import Operation


class EnableTTL(Operation):
    """Register a model's current table with the native TTL extension."""

    reversible = False
    reduces_to_sql = True

    def __init__(self, model_name):
        self.model_name = model_name

    def state_forwards(self, app_label, state):
        # TTL registration does not change the Django model state.
        pass

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        connection = schema_editor.connection
        if connection.vendor != "sqlite":
            return
        if self.allow_migrate_model(connection.alias, model):
            schema_editor.execute("SELECT ttl_enable(%s)", [model._meta.db_table])

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        raise NotImplementedError("TTL registration is irreversible")

    def describe(self):
        return f"Enable TTL on {self.model_name}"

    @property
    def migration_name_fragment(self):
        return f"enable_ttl_{self.model_name.lower()}"
