# Performance

An important property of SQLite TTL is that normal reads execute exactly
the same SQL as before registration. There is no expiration predicate and
no extra join. Writes do incur some additional overhead from metadata
and triggers.

## Benchmark

Build the extension as described in the [Tutorial](tutorial.md), then run:

```sh
python benchmark.py --rows 2000 --reads 100000
```

A local benchmark on Apple Silicon (macOS, CPython 3.14, SQLite 3.50.4)
produced the following results:

| Operation | Approximate Rate (per second) |
| --- | ---: |
| Ordinary insert | 3,232,000 |
| Registered table insert | 1,630,000 |
| Ordinary indexed read | 741,000 |
| TTL-table indexed read | 737,000 |
| Schedule expiration | 59,000 |
| Background expiration | 899 |

The test used 2,000 rows and 100,000 reads per sample. The default batch size
of 100 and polling interval of 100 milliseconds were used for expiration.

Micro-benchmarks have their place but there is no substitute for measuring
your own workload. In particular the insert sample is small, and the
expiration rate includes time waiting for maintenance. Larger batches and
shorter intervals can improve cleanup throughput at the expense of
additional write contention.

## Complexity

The metadata primary key supports indexed lookup by table and row.
The expiration index supports finding the oldest deadline without scanning
the application table. Cleanup performs ordinary indexed row deletes and
metadata changes. Triggers add work on inserts, deletes, and key changes.

For write-heavy workloads, experiment with maintenance batch size and
polling frequency. Measure transaction latency and overdue age alongside
throughput. The [API Reference](api.md) describes the status and configuration
functions.
