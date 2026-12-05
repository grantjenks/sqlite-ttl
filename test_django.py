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
from django.db import connections, models, transaction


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


class DjangoTests(unittest.TestCase):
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
                    # Django's UUIDField adapts to a lowercase 32-digit hex value.
                    prepared = UUIDJob._meta.pk.get_db_prep_value(job.pk, db)
                    cur.execute("SELECT ttl_set(%s,%s,%s)", ["uuid_jobs", prepared, 2])
                    cur.execute("SELECT ttl_set(%s,%s,%s)", ["char_jobs", char.pk, 2])
            self.assertTrue(UUIDJob.objects.using(alias).filter(pk=key).exists())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if (not UUIDJob.objects.using(alias).filter(pk=key).exists()
                        and not CharJob.objects.using(alias).filter(pk="001").exists()):
                    break
                time.sleep(.05)
            else:
                self.fail("Django rows did not expire")
            self.assertTrue(CharJob.objects.using(alias).filter(pk="1").exists())
            db.close()
            with db.cursor() as cur:
                cur.execute("SELECT ttl_status()")
                self.assertIn("worker=running", cur.fetchone()[0])

if __name__ == "__main__":
    unittest.main()
