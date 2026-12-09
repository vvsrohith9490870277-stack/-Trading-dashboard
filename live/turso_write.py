"""Python wrapper around automation/paper-trading/db.mjs for Turso WRITES
from the live sidecar (the mirror of ro_client.TursoRO, which is SELECT-only).

- One node db.mjs call per batch/query, same JSON protocol as
  automation/paper-trading/engine.py DB._call_per_process: stdin is
  {'action': 'batch'|'query', 'statements'|'sql', 'args', ...}, stdout is
  JSON. Credentials are NOT handled here: db.mjs reads TURSO_DATABASE_URL /
  TURSO_AUTH_TOKEN from the .env file (PAPER_ENV_FILE or the default
  /workspace/sahil-fyers-turso/.env) itself, exactly as the Track A engine
  does. This module never sees a token.
- Writes are never retried: a write whose outcome is unknown (timeout, or a
  helper that died after sending) raises, like engine.py's per-call path,
  so the caller can record the failure instead of risking a double write.
- test_database: when set, db.mjs uses a local libSQL file instead of
  Turso (db.mjs restricts it to automation/paper-trading/tests/test_*.sqlite).
  Tests use that; production never sets it.
- Only the adaptive shadow mirror uses this client. It writes ONLY the
  adaptive_candidate_* tables, never paper_v1 / paper_demo_v1 / paper_v2
  (the caller enforces the namespace guard; see candidate_shadow.run_shadow).
- Transient write failures ARE retried, bounded (max_retries, default 2):
  the shadow mirror writes only INSERT OR REPLACE rows with full primary
  keys, so re-sending a batch that may already have landed cannot
  duplicate a row. Only the transient set is retried (the same network /
  server-side codes db_helper.mjs classifies as transient, plus
  TURSO_OPERATION_FAILED, the fallback bucket db.mjs reports for a
  transient error without a clean code, and the write-timeout codes).
  A permanent failure still raises at once, and a transient failure that
  survives every retry still raises, so the caller can record it.
"""
import json
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
DB_MJS = LIB / 'db.mjs'

# Failure codes that may clear on retry. Mirrors the TRANSIENT set in
# automation/paper-trading/db_helper.mjs (network / server-side / busy),
# plus the codes this client itself reports for the same class:
# TURSO_OPERATION_FAILED is db.mjs's fallback bucket when a transient
# error carries no clean code; turso_write_timeout is this client's local
# node-process timeout; HELPER_TIMEOUT is the same timeout class from the
# engine's per-call path, in case db.mjs ever surfaces it.
TRANSIENT_CODES = frozenset({
    'ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN', 'ENETUNREACH', 'EHOSTUNREACH',
    'UND_ERR_CONNECT_TIMEOUT', 'ECONNRESET', 'ETIMEDOUT', 'EPIPE',
    'UND_ERR_SOCKET', 'UND_ERR_HEADERS_TIMEOUT', 'UND_ERR_BODY_TIMEOUT',
    'UND_ERR_CLOSED', 'SERVER_ERROR', 'HRANA_WEBSOCKET_ERROR',
    'HRANA_CLOSED_ERROR', 'STREAM_EXPIRED', 'SQLITE_BUSY',
    'TURSO_OPERATION_FAILED', 'turso_write_timeout', 'HELPER_TIMEOUT',
})


def _safe_code(code):
    code = str(code or 'TURSO_OPERATION_FAILED')
    return code if len(code) < 90 and all(c.isalnum() or c == '_' for c in code) else 'Turso_operation_failed'


class TursoWrite:
    """Write-only Turso client via node db.mjs (one process per call).

    max_retries bounds the transient retry in _call (2 retries = 3
    attempts, the same count the worker's db_helper uses for reads and
    connect-phase writes). retry_backoff_seconds is the linear backoff
    step; sleep is injectable so tests never wait.
    """

    def __init__(self, timeout=120, test_database=None, run=subprocess.run,
                 max_retries=2, retry_backoff_seconds=1.0, sleep=time.sleep):
        self.timeout = timeout
        self.test_database = test_database
        self.run = run
        self.max_retries = int(max_retries)
        self.retry_backoff_seconds = float(retry_backoff_seconds)
        self.sleep = sleep

    def _call(self, req):
        if self.test_database:
            req = {**req, 'test_database': str(self.test_database)}
        last_error = None
        for attempt in range(1 + self.max_retries):
            try:
                return self._call_once(req)
            except RuntimeError as ex:
                last_error = ex
                if str(ex) not in TRANSIENT_CODES or attempt == self.max_retries:
                    raise
                self.sleep(self.retry_backoff_seconds * (attempt + 1))
        raise last_error  # unreachable: the last attempt re-raises above

    def _call_once(self, req):
        if self.test_database:
            req = {**req, 'test_database': str(self.test_database)}
        try:
            r = self.run(['node', str(DB_MJS)], input=json.dumps(req), text=True,
                         capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError('turso_write_timeout') from None
        if r.returncode:
            try:
                code = json.loads(r.stderr).get('code', 'Turso_operation_failed')
            except (ValueError, AttributeError):
                code = 'Turso_operation_failed'
            raise RuntimeError(_safe_code(code))
        return json.loads(r.stdout)

    def query(self, sql, args=()):
        return self._call({'action': 'query', 'sql': sql, 'args': list(args)})

    def batch(self, statements):
        """statements: iterable of (sql, args). No-op on an empty list."""
        statements = list(statements)
        if statements:
            self._call({'action': 'batch',
                        'statements': [{'sql': s, 'args': list(a)} for s, a in statements]})
