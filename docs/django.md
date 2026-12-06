# Django Integration (Experimental)

SQLite TTL is useful for Django models whose records are short-lived:
sessions, cache entries, temporary uploads, tokens that are not relied on
for authorization, and transient records. The database should do the work of
deleting them rather than an additional Django management job.

Install the optional Django dependency with `pip install sqlite3ttl[django]`.
Django 5.2 LTS and the latest stable Django release are tested.

## Installation

Start by configuring an app:

```python
INSTALLED_APPS = [
    # ...
    'sqlite3ttl.django',
]
```

Its AppConfig registers a receiver for Django's
[`connection_created` signal](https://docs.djangoproject.com/en/stable/ref/signals/#connection-created).
For SQLite connections it calls `sqlite3ttl.load(connection.connection)`.
Other database backends are left alone. This avoids replacing the default
database backend, globally patching Django, or opening connections during
AppConfig.ready(). Each process configures its own connections after startup.

## Models

An ordinary model should be enough. TTL is separate from the model's schema:

```python
from django.db import models

class Job(models.Model):
    payload = models.TextField()
```

Register the table explicitly in a database migration:

```python
from django.db import migrations
from sqlite3ttl.django.migrations import EnableTTL

class Migration(migrations.Migration):
    dependencies = [('jobs', '0001_initial')]
    operations = [EnableTTL('Job')]
```

The operation resolves the historical model's table and uses the migration's
database alias. It honors database routers and is a no-op for non-SQLite
backends. The operation is irreversible: there is no native unregister API.
Keep it in a separate migration from unrelated schema changes.

## Model Instances

Use the function-based API without a model base class or custom manager:

```python
from django.db import transaction
from sqlite3ttl.django import set_ttl, clear_ttl, is_alive, expires_at

with transaction.atomic():
    job = Job.objects.create(payload='temporary')
    set_ttl(job, 60)

# Check whether the row exists and has not expired:
is_alive(job)
expires_at(job)  # Unix seconds, or None

# Renew the expiration:
set_ttl(job, 120)

# Remove the expiration:
clear_ttl(job)
```

The functions use the saved instance's database alias (or an explicit
`using=` argument), model table name, and primary-key preparation through
the ORM. Unsaved instances and composite primary keys are rejected. All SQL executes on the existing Django
connection so the TTL follows the enclosing transaction. No `on_commit`
callback is needed. The read helpers check the database by primary key,
not the in-memory model instance. They return a Boolean and an integer
Unix timestamp (or None), respectively.

A convenience manager or abstract model could be added later, for example
`Job.objects.create_with_ttl(ttl=60, payload='temporary')`. But a model
field for expiration would duplicate the native metadata and require schema
changes. Keep that out of the first version.

## What About UUIDs?

Django's default SQLite AutoField and BigAutoField use integer keys.
Django's SQLite UUIDField uses a textual `char(32)` declaration and the ORM
prepares a UUID into its hex representation. CharField may use `varchar(N)`.

TTL accepts TEXT-affinity declarations such as
CHAR(32), VARCHAR(100), and CLOB in addition to INTEGER and BLOB. Tests
exercise real Django UUIDField and CharField models across two database
aliases. Composite primary keys remain out of scope.

## Deletion Semantics

Expiration is a native SQLite DELETE, not a Django ORM operation. The
worker enables foreign-key enforcement and executes ordinary SQL triggers.
It does not call Model.delete(), Django's deletion collector, or
pre_delete/post_delete signals.

Use TTL on tables with no incoming foreign-key dependencies, or where
the actual database constraints provide the desired deletion behavior.
Django's Python-level CASCADE, SET_NULL, PROTECT, and RESTRICT are not
equivalent to database-level actions. Django 6.1's DB_CASCADE and
DB_SET_NULL can work where the corresponding database constraints exist.
A blocked deletion is an error reported through maintenance status;
the worker must not disable foreign-key enforcement to make it succeed.

The Django database check warns about incoming relations that rely
on ORM deletion behavior. This is a diagnostic, not a guarantee that
the model has no Python-side deletion logic. Application authors are
responsible for choosing suitable tables.

An optional [native expiration audit log](implementation.md#expiration-audit-log)
provides a record of completed deletions. It should be independent of Django and must not
be presented as a substitute for ORM deletion signals.

## Migration Compatibility

Django can rebuild SQLite tables during schema migrations.
Rebuilding a registered table can invalidate its TTL identity and triggers.
Keep the standard Django SQLite backend. A custom schema editor that
overrides Django's private table-rebuild methods is possible but difficult
to maintain across releases. Do not automatically repair or re-register a
table just because its name matches an old registration: a migration and
a drop/recreate may look the same to the native extension.

Django's migration recorder tracks applied migrations by application and
migration name, not a version for each table. SQLite's schema version is
database-wide, so a change to an unrelated table should not invalidate every
TTL registration.

TTL records a per-table schema fingerprint when it is enabled or explicitly
accepted. Include the table definition, primary-key identity and type, and
expected TTL trigger identities. Keep the registration and last accepted
schema separately from diagnostic migration information.

### Validation

Native functions:

- `ttl_validate()`: Report changed schema fingerprints and invalid table
  registrations, including tables with no pending expirations.
- `ttl_accept_schema(table)`: Accept the current definition if the registered
  table identity, primary key and TTL triggers remain valid. Update the stored
  fingerprint. Do not change deadlines or recreate triggers.

A changed fingerprint with intact registration markers is a warning. A
missing table or trigger, changed primary key, or mismatched identity is an
error. The worker must reject unsafe registrations and must not silently
repair them. Explicit acceptance is not permission to transfer deadlines
to another table.

Run these diagnostics through a Django database system check:

```sh
python manage.py check --database default
```

Run validation after a migration in CI or deployment. The database checks
are not run by ordinary `manage.py check` without a database alias.
`sqlite3ttl.W001` reports changed schema; `sqlite3ttl.E001` reports invalid
registration; `sqlite3ttl.E002` reports validation failures; and
`sqlite3ttl.W002` warns about incompatible incoming Django relations.
No custom Django backend, migration interceptor, or automatic rebind is
required.

### Repair

Schema rebuilds, table drops, renames, and primary-key changes can invalidate
registration. If you must rebuild a registered table, preserve a backup and
plan a deliberate metadata repair before resuming expiration. A later explicit repair operation
may discard obsolete metadata and register the new table, or preserve
deadlines when the developer can establish that the rows and keys are the
same. Repair must be deliberate and transactional, not part of automatic
acceptance.

## First Version

- [x] Add an optional Django AppConfig and connection receiver.
- [x] Record per-table schema fingerprints; implement validation, explicit schema acceptance and a Django system check.
- [x] Document schema changes that invalidate registration; no automatic repair.
- [x] Decide deletion semantics: native SQL with database constraints; no ORM cascades or signals.
- [x] Add diagnostics and tests for incompatible incoming relations and native deletion behavior.
- [x] Add the instance-based `set_ttl` and `clear_ttl` functions.
- [x] Support common integer and UUID primary keys.
- [x] Test transaction rollback, multiple aliases, routing, invalidated registration,
  deletion behavior and connection lifecycle using a real Django application.

Django should remain a thin integration layer. The native extension is still
responsible for expiration and maintenance.
