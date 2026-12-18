# Runtime and evidence benchmark

Run from a source checkout after `uv sync --frozen`. Choose a new output path
for every comparison and keep reports out of version control.

```sh
uv run python tools/benchmark_runtime.py --warmups 1 --samples 5 --output .agentqit/runtime-baseline.json
```

The [v2 JSON report](schemas/runtime-benchmark-v2.json) identifies the runtime
source by the Git tree of `HEAD`. Use `--revision LABEL` for exported or modified
sources. Compare runs on the same host with matching Python, fixture sizes,
HTTP mode, warmups and sample counts. CI runs one full sample without warmups
and checks the schema, operation results, page ordering and resource counters.
Latency has no pass threshold.

## Workloads

Every sample starts with a fresh temporary workspace and application. For each
transport the same input (`id=17`) runs once in a new session, 100 times in
one session, then once in each of 100 independent sessions. Reads are serial.
The single case measures first use. The shared case includes first use followed
by 99 opportunities for reuse. Application startup and OS cache state are
outside the comparison.

HTTPX uses a mock transport. A fake asyncpg pool answers a fixed read-only
query using synthetic credential bindings. Real runtime construction, catalog
compilation, handlers, adapters, resource ownership and durable journaling
remain in the path. Add `--loopback` to replace the HTTP mock with an owned
HTTP/1.1 server on an ephemeral IPv4 loopback port. Both modes avoid model
calls, external services and application credentials.

Counters describe **one batch** and must agree across measured samples.
Client acquisitions count HTTPX stream requests and pool acquisitions count
calls to `pool.acquire()`. Creations and successful closes count the corresponding
objects separately. The harness also validates returned facts and rejects
warnings, missing evidence and duplicate closes.

Each timing is the nearest-rank p50 and p95 of **batch totals in milliseconds**,
excluding warmups. With five samples, p95 is the largest observation.

- `batch` covers the session lifecycle from opening through closing.
- `end_to_end` sums complete `WorkspaceApplication.invoke` calls including
  evidence persistence. `handler` measures only handler execution, including
  lazy transport setup.
- `setup` measures runtime construction, which includes `compile`.
  `cleanup` measures runtime closure. These intervals overlap other totals.

For each record size the harness writes 200 pending attempts and finishes
all of them through the session's file journal. Each completed record,
including its envelope, occupies exactly 8 KiB or 64 KiB. `storage_bytes`
includes the manifest. `write` measures all begin/finish pairs, including
worker handoffs. `initial_summary` requests the first item with an empty
index. `summary` repeats it. `detail` reads the first complete record.
`traversal` fetches ten pages of 20 summaries in order. File reads count
descriptor reads, including repeated manifest reads. Decoded bytes count
actual JSON input before parsing. `metadata_checks` counts separate named
file stat calls during a page scan. These counters measure application work.
Physical disk traffic depends on the filesystem and its caches.

The [v1 schema](schemas/runtime-benchmark-v1.json) describes the earlier
reports. Their single `summary` field measured a full scan, and `write`
used synchronous calls.

## Initial measurements

The default mock run used Linux, CPython 3.12.16, one warmup and five samples
against runtime tree `7ad40ab239b384a31c06d998be1cc55fdf90a692`. Every read
built, compiled and closed a runtime. Even one shared session created, used
and closed 100 HTTP clients or 100 database pools for 100 reads. Independent
sessions had the same counts. Times below are local observations in ms.

| Transport and session pattern | Setup p50 | Handler p50 | Cleanup p50 | End-to-end p50 / p95 |
| --- | ---: | ---: | ---: | ---: |
| HTTP single | 0.91 | 0.49 | 0.09 | 4.70 / 5.22 |
| HTTP shared | 108.34 | 75.45 | 14.49 | 452.00 / 492.81 |
| HTTP independent | 103.04 | 73.07 | 11.44 | 432.81 / 450.16 |
| PostgreSQL single | 0.18 | 0.11 | 0.07 | 2.42 / 4.70 |
| PostgreSQL shared | 29.59 | 17.16 | 13.20 | 289.58 / 350.77 |
| PostgreSQL independent | 37.88 | 21.86 | 14.56 | 348.91 / 474.03 |

Each summary read 201 files. A complete traversal read 2,010 files because
each page decoded the entire journal again.

| Record size | Summary bytes decoded | Traversal bytes decoded | Write p50 | Summary p50 / p95 | Traversal p50 / p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 8 KiB | 1,638,790 | 16,387,900 | 272.58 | 27.38 / 40.94 | 299.86 / 419.18 |
| 64 KiB | 13,107,590 | 131,075,900 | 215.66 | 68.04 / 76.36 | 602.76 / 911.46 |

## Session reuse comparison

The same mock workloads ran on Linux with CPython 3.12.16, one warmup
and five samples per case. The immediate baseline used tree
`6d51762f1232ceab04742504f1cf19a92c2e99fe`. The session reuse run used
`--revision 6d51762f+issue-17-session-leases-working-tree`.

For 100 reads in one session, runtime builds, compilations, client or pool
creations, and closes each fell from 100 to 1. All 100 acquisitions and
handler executions still occurred. For 100 independent sessions each count
remained 100. Single reads still built and closed one runtime.

| 100 reads | Setup p50 before / after (ms) | End-to-end p50 before / after (ms) | End-to-end p95 before / after (ms) |
| --- | ---: | ---: | ---: |
| HTTP shared | 76.71 / 1.00 | 301.22 / 221.89 | 422.16 / 250.02 |
| HTTP independent | 83.87 / 78.18 | 367.84 / 362.94 | 439.46 / 384.39 |
| PostgreSQL shared | 28.08 / 0.19 | 321.56 / 189.01 | 402.34 / 367.05 |
| PostgreSQL independent | 17.59 / 20.14 | 171.07 / 268.19 | 237.50 / 358.65 |

The shared-session p50 improved on both transports. Independent PostgreSQL
sessions were slower in this run. These timings include local journal I/O
and vary with host load. Setup measures only runtime construction. Lease
checks remain in end-to-end time, and session closure is included in
`batch`. Shared-session batch p50 changed from 302.80 to 224.14 ms for
HTTP and from 323.08 to 191.75 ms for PostgreSQL.

## Evidence paging comparison

The session reuse baseline and `ea1e405a+issue-18-indexed-evidence-working-tree`
used the same 200 records, Linux, CPython 3.12.16, one warmup and five
samples. The first summary still reads 201 files to build the index.
Subsequent summary pages read only the manifest on an unchanged journal.
Each page still checks 200 sets of file metadata, or 2,000 over ten pages.

| Request | Files read | Bytes decoded at 8 KiB | Bytes decoded at 64 KiB |
| --- | ---: | ---: | ---: |
| Previous summary or initial indexed summary | 201 | 1,638,790 | 13,107,590 |
| Warm summary | 1 | 390 | 390 |
| Warm detail | 2 | 8,582 | 65,926 |
| Previous traversal | 2,010 | 16,387,900 | 131,075,900 |
| Indexed traversal | 10 | 3,900 | 3,900 |

| Stage | 8 KiB p50 / p95 (ms) | 64 KiB p50 / p95 (ms) |
| --- | ---: | ---: |
| Previous summary | 18.24 / 51.05 | 44.79 / 86.80 |
| Initial indexed summary | 23.94 / 26.33 | 43.15 / 48.06 |
| Warm summary | 0.98 / 2.06 | 1.09 / 1.45 |
| Warm detail | 1.24 / 1.43 | 1.32 / 1.42 |
| Previous traversal | 184.86 / 234.81 | 425.81 / 467.14 |
| Indexed traversal | 10.10 / 11.33 | 11.99 / 13.16 |
| Previous writes | 147.72 / 180.20 | 194.82 / 198.83 |
| Worker writes | 257.76 / 271.50 | 326.91 / 332.51 |

Writes took longer while allowing other async work to proceed. The host's
`/tmp` was a memory-backed `tmpfs`, so physical disk latency remains
unmeasured. A separate instrumented 8 KiB run with the same sample counts
timed 401 file syncs and 401 directory syncs including initialization. Median
totals were 0.729 ms and 0.378 ms respectively. The batch median was
336.517 ms. Separate medians were 203.703 ms inside begin/finish and about
136 ms outside those calls, including worker scheduling. These independently
computed medians need not sum to the batch median. Sync time on this host
explains little of the additional write cost.
