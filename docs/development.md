# Development

SQLite TTL is actively developed on GitHub. Please report bugs in the
[Issue Tracker](https://github.com/grantjenks/sqlite-ttl/issues).

## Build

The native implementation is in `sqlite_ttl.c` and `ttl_platform.h`.
Vendored SQLite headers expose the extension ABI; the library is not linked
against another copy of SQLite.

On Linux or macOS:

```sh
make CPPFLAGS=-Ivendor
make demo
make test
```

The demo and integration tests use Python's standard SQLite adapter. On
macOS, choose an interpreter that supports extension loading. For example:

```sh
make CPPFLAGS=-Ivendor
make demo test PYTHON='uv run --no-project --python 3.14 python'
```

On Windows, an MSVC C compiler is used by the Python package build.

## Documentation

Build the HTML documentation from the repository root with Python 3.11 or newer:

```sh
python -m pip install -r docs/requirements.txt
python -m sphinx -W --keep-going -b html docs docs/_build/html
```

Open `docs/_build/html/index.html` to read the guide. Sphinx uses MyST to
render the Markdown chapters and GJTheme to match grantjenks.com.

## Packaging

Build a source distribution and a native wheel:

```sh
python -m pip install build
python -m build
```

Install the wheel into a fresh environment and run:

```sh
python -I test_packaging.py
python -I test_guard.py
```

The package uses a platform-specific `py3-none` wheel because the shared
library is a SQLite extension, not a CPython extension. The Python module
locates and loads the bundled native library.

The test suite covers automatic idle expiration, startup catch-up, connection
lifecycle, rollback and crash recovery, concurrent renewal, contention,
key reuse, UUIDs, foreign-key behavior, maintenance status, and the guarded
connection and standalone process.

## Django Integration Tests

The Django matrix runs the latest patch release of each supported LTS
series and the latest official stable release on Linux, macOS, and Windows.
As of December 2026, the LTS series is 5.2; 4.2 is no longer maintained.
The latest stable series is currently 6.1. See
[Django's supported releases](https://www.djangoproject.com/download/#supported-versions)
when updating the matrix.

The matrix runs against the installed package using an SQLite-enabled
Python interpreter and is required before publication.

## Releases

The release workflow builds one source archive and uses cibuildwheel to
build and test Linux (manylinux and musllinux), macOS, and Windows wheels
for x64 and ARM64. We test each wheel on CPython 3.11 through 3.15.
SQLite extension loading must be available in the test interpreter.

The publication job runs only on explicit dispatch after build and test jobs
pass. It uses the PyPI Trusted Publisher in the `pypi` GitHub environment,
which is restricted to the main branch. Actions are pinned and the workflow
is checked with actionlint and Zizmor. No long-lived PyPI token is required.

## License

SQLite TTL is licensed under Apache-2.0. The vendored SQLite headers retain
their upstream public-domain notices.
