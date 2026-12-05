# SQLite Extension Headers

The included SQLite 3.44.0 headers (`sqlite3.h` and `sqlite3ext.h`) are in
the public domain, as indicated in their source notices. They are distributed
for building the loadable extension without depending on a system's SQLite
development headers.

These headers describe the loadable-extension ABI. No SQLite implementation
is bundled or linked into the extension. At runtime the host application
provides SQLite's function table.

Upstream: https://www.sqlite.org/2023/sqlite-amalgamation-3440000.zip
