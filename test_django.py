"""Integration tests for the optional Django connection receiver.

Run against an installed wheel: python -I test_django.py
"""
import pathlib
import tempfile
import time
import unittest
import uuid

from django.conf import settings

# Use a real database file, since SQLite TTL does not expire in-memory rows.
_tmp = tempfile.TemporaryDirectory()
settings.configure(
    SECRET_KEY="sqlite3ttl-test",
    INSTALLED_APPS=["sqlite3ttl.django"],
    DATABASES={
        "default": {"ENGINE": "django.db.backends.sqlite3",
                    "NAME": str(pathlib.Path(_tmp.name) / "default.db")},
        "other": {"ENGINE": "django.db.backends.sqlite3",
                  "NAME": str(pathlib.Path(_tmp.name) / "other.db")},
    },
)
import django
django.setup()
from django.apps import apps
from django.core.checks import Tags, run_checks
from django.db import connections, models, transaction
from django.db.migrations.state import ProjectState
from django.db.models.signals import pre_delete, post_delete
from unittest.mock import patch
from sqlite3ttl.django import set_ttl, clear_ttl, is_alive, expires_at
from sqlite3ttl.django.migrations import EnableTTL


class UUIDJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    data = models.TextField()
    class Meta:
        app_label = "sqlite3ttl"
        db_table = "uuid_jobs"


class CharJob(models.Model):
    id = models.CharField(primary_key=True, max_length=100)
    data = models.TextField()
    class Meta:
        app_label = "sqlite3ttl"
        db_table = "char_jobs"


class ParentJob(models.Model):
    class Meta:
        app_label = "sqlite3ttl"
        db_table = "parent_jobs"


class ChildJob(models.Model):
    parent = models.ForeignKey(ParentJob, on_delete=models.CASCADE)
    class Meta:
        app_label = "sqlite3ttl"
        db_table = "child_jobs"


if hasattr(models, "DB_CASCADE"):
    class NativeParent(models.Model):
        class Meta:
            app_label = "sqlite3ttl"
            db_table = "native_parent"

    class NativeChild(models.Model):
        parent = models.ForeignKey(NativeParent, on_delete=models.DB_CASCADE)
        class Meta:
            app_label = "sqlite3ttl"
            db_table = "native_child"


class SchemaJob(models.Model):
    data = models.TextField()
    class Meta:
        app_label = "sqlite3ttl"
        db_table = "schema_jobs"


class DjangoTests(unittest.TestCase):
    def wait_for(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.05)
        self.fail("Timed out waiting for TTL maintenance")

    @classmethod
    def tearDownClass(cls):
        connections.close_all()
        _tmp.cleanup()

    def test_connections_and_text_affinity_keys(self):
        for alias in ("default", "other"):
            db = connections[alias]
            with db.schema_editor() as editor:
                editor.create_model(UUIDJob)
                editor.create_model(CharJob)
            with db.cursor() as cur:
                for model in (UUIDJob, CharJob):
                    cur.execute("SELECT ttl_enable(%s)", [model._meta.db_table])
            with transaction.atomic(using=alias):
                key = uuid.uuid4()
                job = UUIDJob.objects.using(alias).create(id=key, data="temporary")
                char = CharJob.objects.using(alias).create(id="001", data="temporary")
                CharJob.objects.using(alias).create(id="1", data="permanent")
                with db.cursor() as cur:
                    self.assertTrue(is_alive(job))
                    self.assertIsNone(expires_at(job))
                    self.assertEqual(set_ttl(job, 0), 1)
                    self.assertFalse(is_alive(job))
                    self.assertIsInstance(expires_at(job), int)
                    self.assertTrue(UUIDJob.objects.using(alias).filter(pk=key).exists())
                    self.assertEqual(set_ttl(job, 60), 1)
                    self.assertTrue(is_alive(job))
                    self.assertIsInstance(expires_at(job), int)
                    self.assertEqual(set_ttl(job, 2), 1)
                    self.assertEqual(set_ttl(char, 2), 1)
                    self.assertEqual(clear_ttl(char), 1)
                    self.assertEqual(set_ttl(char, 2), 1)
                # Rollback also restores the previous TTL metadata.
                try:
                    with transaction.atomic(using=alias):
                        clear_ttl(job)
                        raise RuntimeError("rollback")
                except RuntimeError:
                    pass
            self.assertTrue(UUIDJob.objects.using(alias).filter(pk=key).exists())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if (not UUIDJob.objects.using(alias).filter(pk=key).exists()
                        and not CharJob.objects.using(alias).filter(pk="001").exists()):
                    break
                time.sleep(.05)
            else:
                self.fail("Django rows did not expire")
            self.assertFalse(is_alive(job))
            self.assertIsNone(expires_at(job))
            self.assertFalse(is_alive(char))
            self.assertIsNone(expires_at(char))
            self.assertTrue(CharJob.objects.using(alias).filter(pk="1").exists())
            with self.assertRaises(ValueError):
                set_ttl(UUIDJob(), 60)
            with self.assertRaises(ValueError):
                clear_ttl(CharJob(pk="unsaved"))
            with self.assertRaises(ValueError):
                is_alive(UUIDJob())
            with self.assertRaises(ValueError):
                expires_at(CharJob(pk="unsaved"))
            with db.cursor() as cur:
                # A rolled-back scheduling operation leaves no deadline.
                permanent = CharJob.objects.using(alias).get(pk="1")
                try:
                    with transaction.atomic(using=alias):
                        set_ttl(permanent, 0)
                        raise RuntimeError("rollback")
                except RuntimeError:
                    pass
                cur.execute("SELECT count(*) FROM _ttl_entries WHERE table_name=%s AND row_id=%s",
                            ["char_jobs", "1"])
                self.assertEqual(cur.fetchone()[0], 0)
            db.close()
            with db.cursor() as cur:
                cur.execute("SELECT ttl_status()")
                self.assertIn("worker=running", cur.fetchone()[0])

    def test_migration_and_schema_checks(self):
        db = connections["other"]
        operation = EnableTTL("SchemaJob")
        self.assertFalse(operation.reversible)
        self.assertEqual(operation.deconstruct()[1], ("SchemaJob",))
        state = ProjectState.from_apps(apps)
        with db.schema_editor() as editor:
            editor.create_model(SchemaJob)
            # Router denial must leave the table unregistered.
            with patch("django.db.router.allow_migrate_model", return_value=False):
                operation.database_forwards("sqlite3ttl", editor, state, state)
            with db.cursor() as cursor:
                cursor.execute("SELECT 1 FROM sqlite_schema WHERE name='_ttl_tables'")
                if cursor.fetchone() is not None:
                    cursor.execute("SELECT count(*) FROM _ttl_tables WHERE name=%s",
                                   ["schema_jobs"])
                    self.assertEqual(cursor.fetchone()[0], 0)
            operation.database_forwards("sqlite3ttl", editor, state, state)
        self.assertFalse(any(c.id.startswith("sqlite3ttl.") for c in
                             run_checks(tags=[Tags.database], databases=["other"])))
        with db.cursor() as cursor:
            cursor.execute("ALTER TABLE schema_jobs ADD COLUMN extra TEXT")
        self.assertTrue(any(c.id == "sqlite3ttl.W001" for c in
                            run_checks(tags=[Tags.database], databases=["other"])))
        with db.cursor() as cursor:
            cursor.execute("SELECT ttl_accept_schema(%s)", ["schema_jobs"])
        self.assertFalse(any(c.id.startswith("sqlite3ttl.") for c in
                             run_checks(tags=[Tags.database], databases=["other"])))
        # Django's SQLite schema editor rebuilds the table when a column's
        # type changes. The old TTL registration cannot be silently reused.
        old_field = SchemaJob._meta.get_field("data")
        new_field = models.IntegerField()
        new_field.set_attributes_from_name("data")
        new_field.model = SchemaJob
        with db.schema_editor() as editor:
            editor.alter_field(SchemaJob, old_field, new_field)
        self.assertTrue(any(c.id == "sqlite3ttl.E001" for c in
                            run_checks(tags=[Tags.database], databases=["other"])))

    @unittest.skipUnless(hasattr(models, "DB_CASCADE"), "Django 6.1 DB_CASCADE")
    def test_database_cascade(self):
        db = connections["default"]
        with db.schema_editor() as editor:
            editor.create_model(NativeParent)
            editor.create_model(NativeChild)
        with db.cursor() as cursor:
            cursor.execute("SELECT ttl_enable(%s)", ["native_parent"])
            cursor.execute("SELECT on_delete FROM pragma_foreign_key_list(%s, 'main')",
                           ["native_child"])
            self.assertEqual(cursor.fetchone()[0], "CASCADE")
        issues = run_checks(tags=[Tags.database], databases=["default"])
        self.assertFalse(any(c.id == "sqlite3ttl.W002" and
                             "NativeChild" in c.msg for c in issues))
        parent = NativeParent.objects.create()
        child = NativeChild.objects.create(parent=parent)
        set_ttl(parent, 0)
        self.wait_for(lambda: not NativeParent.objects.filter(pk=parent.pk).exists())
        self.assertFalse(NativeChild.objects.filter(pk=child.pk).exists())

    def test_native_deletion_and_foreign_keys(self):
        db = connections["default"]
        with db.schema_editor() as editor:
            editor.create_model(ParentJob)
            editor.create_model(ChildJob)
        with db.cursor() as cursor:
            cursor.execute("SELECT ttl_enable(%s)", ["parent_jobs"])
        issues = run_checks(tags=[Tags.database], databases=["default"])
        self.assertTrue(any(c.id == "sqlite3ttl.W002" for c in issues))
        self.assertFalse(any(c.id.startswith("sqlite3ttl.") for c in
                             run_checks()))
        calls = []
        def receiver(sender, **kwargs):
            calls.append(sender)
        pre_delete.connect(receiver, sender=ParentJob, weak=False)
        post_delete.connect(receiver, sender=ParentJob, weak=False)
        try:
            parent = ParentJob.objects.create()
            child = ChildJob.objects.create(parent=parent)
            set_ttl(parent, 0)

            def blocked():
                with db.cursor() as cursor:
                    cursor.execute("SELECT ttl_status()")
                    return "last_rc=19" in cursor.fetchone()[0]
            self.wait_for(blocked)
            self.assertTrue(ParentJob.objects.filter(pk=parent.pk).exists())
            self.assertTrue(ChildJob.objects.filter(pk=child.pk).exists())
            # Once the incoming reference is removed, native maintenance
            # deletes the parent without emitting ORM signals.
            child.delete()
            self.wait_for(lambda: not ParentJob.objects.filter(pk=parent.pk).exists())
            self.assertFalse(calls)
        finally:
            pre_delete.disconnect(receiver, sender=ParentJob)
            post_delete.disconnect(receiver, sender=ParentJob)


if __name__ == "__main__":
    unittest.main()
