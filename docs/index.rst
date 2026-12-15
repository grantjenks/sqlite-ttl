SQLite TTL
==========

Suppose you want to keep a row in a SQLite table for five minutes.
You could add a column for the expiration time and check it in every
query. You'd still have to remember to delete the row.

With SQLite TTL you can tell SQLite when to delete it.

.. code-block:: sql

   SELECT ttl_set('sessions', 42, 300);

The arguments are the table name, the primary key of the row, and its
time to live in seconds. The table and its indexes stay the same.

Quickstart
----------

SQLite TTL is a loadable SQLite extension written in C. The
``sqlite3ttl`` package includes the extension and Python bindings.
Install version |release| from `PyPI <https://pypi.org/project/sqlite3ttl/>`_:

.. code-block:: console

   $ python -m pip install sqlite3ttl

You'll need Python 3.9 or later with SQLite extension loading enabled.
The :doc:`tutorial` explains how to check your interpreter.

Try it in a Python shell with a new database. Register the extension
before opening the connection, then enable expiration on the table:

.. code-block:: pycon

   >>> import sqlite3
   >>> import sqlite3ttl
   >>> sqlite3ttl.install()
   >>> db = sqlite3.connect('example.db')
   >>> _ = db.execute('CREATE TABLE sessions (id INTEGER PRIMARY KEY)')
   >>> _ = db.execute("SELECT ttl_enable('sessions')")

Insert two rows. Give just the first one a lifetime of five seconds:

.. code-block:: pycon

   >>> with db:
   ...     _ = db.execute('INSERT INTO sessions VALUES (1), (2)')
   ...     _ = db.execute("SELECT ttl_set('sessions', 1, 5)")
   ...
   >>> db.execute('SELECT * FROM sessions ORDER BY id').fetchall()
   [(1,), (2,)]

Leave the connection open for a few seconds and repeat the query:

.. code-block:: pycon

   >>> import time
   >>> time.sleep(6)
   >>> db.execute('SELECT * FROM sessions ORDER BY id').fetchall()
   [(2,)]
   >>> db.close()

Notice that the query didn't change. A background thread in the
extension deleted the first row. The second row has no expiration.

Expiration is **eventual**. A long transaction, for example, can delay
deletion. Don't rely on the worker to enforce a security deadline.

SQLite TTL is distributed under the
`Apache License, Version 2.0 <https://github.com/grantjenks/sqlite-ttl/blob/main/LICENSE>`_.
You can `browse the source <https://github.com/grantjenks/sqlite-ttl>`_
or `report an issue <https://github.com/grantjenks/sqlite-ttl/issues>`_
on GitHub.

.. toctree::
   :hidden:

   tutorial
   api
   django
   implementation
   performance
   development
