# W52 job telemetry wiring (N2) — wired in render_app.py

Standalone branch `ops/job-rss-and-reads-telemetry-w52` off
`origin/main` `5967c75`. New files only; `render_app.py` is
untouched here so this merges cleanly alongside S1–S6/J1–J7.
Nothing is live, and no migration has been run against any real
DB, until Grok wires the hook below and VVS approves
merge/deploy.

## What it closes

- `render_job_runs` has no `peak_rss_mb`: per-job memory against
  the W52 ≤300 MB target is unmeasured.
- `read_budget.py` counts only the supervisor process; engine
  child processes read through `db.mjs`/`turso_ro.mjs`. S3
  (`perf/evening-reads-w52`) emits one stderr JSON line per child:
  `{"rows_read": ..., "rows_read_source": ..., "statements": ...}`
  (`rows_read: null`, `rows_read_source: "not_exposed"` when the
  libsql client does not surface it).

`automation/paper-trading/job_telemetry.py` provides
`ProcessTreeRssSampler` (/proc process-tree RSS, peak tracking,
optional cap check, fails soft on non-Linux/exited PIDs),
`extract_child_rows_read(stdout_or_stderr)` (sums S3 telemetry
lines and a `rows_read` key in single-line JSON stdout; `None`
when absent/not exposed, real `0` stays `0`), and the idempotent
`ensure_job_telemetry_columns(conn)` /
`record_job_telemetry(...)` helpers (PRAGMA-checked
`ALTER TABLE render_job_runs ADD COLUMN peak_rss_mb REAL` /
`rows_read INTEGER` only when absent).

## Exact 10-line hook for `render_app.py` at merge time

Around the existing child-process spawn + `render_job_runs`
record site (adapt variable names only; `conn` is the existing
store connection, `proc` the spawned child):

```python
from job_telemetry import (ProcessTreeRssSampler,
    extract_child_rows_read, record_job_telemetry)
sampler = ProcessTreeRssSampler(proc.pid, cap_mb=300).start()
stdout, stderr = proc.communicate()
peak_rss_mb = sampler.stop()
rows_read = extract_child_rows_read(stderr)
if rows_read is None:
    rows_read = extract_child_rows_read(stdout)
record_job_telemetry(conn, namespace, job, trade_date,
    peak_rss_mb=round(peak_rss_mb, 1), rows_read=rows_read)
if not sampler.within_cap():
    log_warn('job_rss_over_cap', job, peak_rss_mb)
```

Notes for Grok: `record_job_telemetry` ensures the columns
(idempotent) before updating, and `None` values preserve stored
telemetry instead of wiping it. `rows_read` stays `None` until
S3's stderr line carries a number, so "not exposed" is never
recorded as a false 0. Sampling interval defaults to 0.5 s
(`start(interval_seconds=...)`).

## Tests

`automation/paper-trading/tests/test_job_telemetry.py`: live
subprocess tree RSS (parent + child allocating a known 30 MB
buffer → peak captured and tree total exceeds root alone);
exited PID and missing /proc fail soft; cap check; child
`rows_read` parsing across multi-line/single-line JSON logs,
`not_exposed`/absent → `None`, real 0 → 0; idempotent column
migration on a temp SQLite DB (twice = no-op, rows preserved).
