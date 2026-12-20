"""Per-job peak_rss_mb + child rows_read telemetry (N2, W52).

Wired into render_app.py (_record_job_telemetry, best-effort).
Closes the two blind spots in docs/w52-baseline.md /
SPRINT-W52-PLAN.md:

* render_job_runs has no peak_rss_mb, so per-job memory against
  the W52 <=300MB target is unmeasured. ProcessTreeRssSampler
  samples a child PID plus all descendants from /proc.
* read_budget.py counts only the supervisor process; engine child
  processes read through db.mjs/turso_ro.mjs. S3
  (perf/evening-reads-w52) emits one stderr JSON line per child:
  {"rows_read": ..., "rows_read_source": ..., "statements": ...}
  extract_child_rows_read aggregates those lines (and a rows_read
  key in a single-line JSON stdout result) without disturbing the
  child's stdout contract.

ensure_job_telemetry_columns / record_job_telemetry run from
render_app after each job finish. The migration is
idempotent (PRAGMA table_info first, ALTER only when absent).

Everything fails soft: non-Linux, missing /proc, exited PIDs and
unparseable log lines yield 0.0/None, never an exception into the
job path.
"""
import json
import os
import threading

DEFAULT_CAP_MB = 300
_TELEMETRY_COLUMNS = (('peak_rss_mb', 'REAL'), ('rows_read', 'INTEGER'))


def process_rss_mb(pid, proc_root='/proc'):
    """RSS of one PID in MB from /proc/<pid>/status VmRSS.
    0.0 when the PID is gone or /proc is unavailable."""
    try:
        with open(os.path.join(proc_root, str(int(pid)), 'status'),
                  encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def _ppid_map(proc_root):
    """{pid: ppid} for every process visible under proc_root."""
    result = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return result
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, entry, 'stat'),
                      encoding='utf-8', errors='replace') as fh:
                stat = fh.read()
            # comm is parenthesised and may contain spaces/parens;
            # fields after the last ')' are: state ppid ...
            fields = stat.rsplit(')', 1)[1].split()
            result[int(entry)] = int(fields[1])
        except (OSError, ValueError, IndexError):
            continue
    return result


def tree_rss_mb(root_pid, proc_root='/proc'):
    """Summed RSS (MB) of root_pid plus all its descendants.
    0.0 when the root has exited or /proc is unavailable."""
    try:
        root_pid = int(root_pid)
    except (TypeError, ValueError):
        return 0.0
    ppids = _ppid_map(proc_root)
    if root_pid not in ppids:
        return 0.0
    children = {}
    for pid, ppid in ppids.items():
        children.setdefault(ppid, []).append(pid)
    total = 0.0
    stack = [root_pid]
    seen = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        total += process_rss_mb(pid, proc_root)
        stack.extend(children.get(pid, []))
    return total


class ProcessTreeRssSampler:
    """Tracks peak tree RSS (MB) for a child PID + descendants.

    Call sample() manually, or start() a background sampling
    thread and stop() it when the job finishes. cap_mb=None
    disables the cap check; default is the W52 300MB target.
    """

    def __init__(self, root_pid, cap_mb=DEFAULT_CAP_MB,
                 proc_root='/proc'):
        self.root_pid = root_pid
        self.cap_mb = cap_mb
        self.proc_root = proc_root
        self.peak_rss_mb = 0.0
        self._stop = threading.Event()
        self._thread = None

    def sample(self):
        """Sample once; returns current tree RSS, updates peak."""
        current = tree_rss_mb(self.root_pid, self.proc_root)
        if current > self.peak_rss_mb:
            self.peak_rss_mb = current
        return current

    def within_cap(self):
        return self.cap_mb is None or self.peak_rss_mb <= self.cap_mb

    def start(self, interval_seconds=0.5):
        if self._thread is not None:
            return self
        self.sample()

        def _run():
            while not self._stop.wait(interval_seconds):
                self.sample()

        self._thread = threading.Thread(
            target=_run, name='job-rss-sampler', daemon=True)
        self._thread.start()
        return self

    def stop(self):
        """Stop background sampling, take a final sample, return
        peak_rss_mb."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self.sample()
        return self.peak_rss_mb


def _rows_read_value(obj):
    if not isinstance(obj, dict):
        return None
    for key in ('rows_read', 'rowsRead'):
        value = obj.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            return value
        if isinstance(value, float) and value >= 0 \
                and value.is_integer():
            return int(value)
    return None


def extract_child_rows_read(stdout_or_stderr):
    """Total child rows_read from captured child output, or None
    when no numeric telemetry is present (e.g. S3's
    rows_read=null / rows_read_source='not_exposed').

    Parses each line as JSON when possible and sums top-level
    rows_read/rowsRead values, so S3's stderr telemetry lines and
    a single-line JSON stdout result both work and non-JSON log
    lines are ignored. A real 0 returns 0, distinct from None.
    """
    if stdout_or_stderr is None:
        return None
    if isinstance(stdout_or_stderr, bytes):
        text = stdout_or_stderr.decode('utf-8', errors='replace')
    else:
        text = str(stdout_or_stderr)
    total = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        value = _rows_read_value(obj)
        if value is not None:
            total = value if total is None else total + value
    return total


def _existing_columns(conn):
    result = conn.execute('PRAGMA table_info(render_job_runs)')
    # Raw sqlite3 cursor vs render_state store (list of dicts).
    rows = result.fetchall() if hasattr(result, 'fetchall') else result
    columns = set()
    for row in rows:
        try:
            columns.add(row[1])
        except (TypeError, IndexError, KeyError):
            name = row.get('name') if isinstance(row, dict) else None
            if name:
                columns.add(name)
    return columns


def ensure_job_telemetry_columns(conn):
    """Idempotently add peak_rss_mb REAL / rows_read INTEGER to
    render_job_runs. Returns the list of columns added ([] when
    already present or the table does not exist)."""
    existing = _existing_columns(conn)
    if not existing:
        return []
    added = []
    for name, decl in _TELEMETRY_COLUMNS:
        if name not in existing:
            conn.execute(
                'ALTER TABLE render_job_runs ADD COLUMN %s %s'
                % (name, decl))
            added.append(name)
    if added:
        commit = getattr(conn, 'commit', None)
        if callable(commit):
            commit()
    return added


def record_job_telemetry(conn, namespace, job, trade_date,
                         peak_rss_mb=None, rows_read=None):
    """Store telemetry on the existing render_job_runs row.
    None values preserve whatever is already stored. Returns
    True when a row was updated. Ensures the columns first."""
    ensure_job_telemetry_columns(conn)
    sql = ('UPDATE render_job_runs'
           ' SET peak_rss_mb = COALESCE(?, peak_rss_mb),'
           '     rows_read = COALESCE(?, rows_read)'
           ' WHERE namespace = ? AND job = ? AND trade_date = ?')
    args = (peak_rss_mb, rows_read, namespace, job, trade_date)
    # render_state stores expose affected_rows(); a raw sqlite3
    # connection returns a cursor with rowcount. Support both.
    affected = getattr(conn, 'affected_rows', None)
    if callable(affected):
        return bool(affected(sql, args))
    cursor = conn.execute(sql, args)
    commit = getattr(conn, 'commit', None)
    if callable(commit):
        commit()
    return bool(getattr(cursor, 'rowcount', 0))
