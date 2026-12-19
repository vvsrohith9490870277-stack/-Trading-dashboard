// Read-only Turso reader for the adaptive / support-agent sidecar.
// - Accepts ONLY single SELECT / WITH statements (no ';', no write/DDL/PRAGMA/ATTACH keywords).
// - Executes inside a libsql 'read' transaction, so the server rejects any write even if validation missed one.
// - Prints rows as JSON on stdout. Never prints credentials; errors are reduced to a short code.
//
// Rows-read telemetry (WP-52.4): @libsql/client ResultSet does NOT
// expose the Turso-billed rows_read (that field exists on the raw
// Hrana HTTP pipeline result, which render_state.py's TursoHttpStore
// sums; the JS client drops it). So rows read here is "not exposed"
// today: rowsReadOf() captures it if a future client surfaces
// rowsRead/rows_read, and with TURSO_ROWS_READ_TELEMETRY=1 one JSON
// line {rows_read, rows_read_source, statements} goes to STDERR
// (stdout shape unchanged; default off = zero behaviour change).
// Until then measure a job's rows read by the dashboard-delta
// method: note the Turso dashboard rows-read total for DB2
// immediately before and after a single isolated job run (no other
// reader active), the delta is that job's billed rows read; repeat
// per job. Never estimate it from returned row counts -- a scan
// bills every row examined, not every row returned.
import fs from 'fs';
import path from 'path';
import {createRequire} from 'module';
import {pathToFileURL} from 'url';

function loadLibsql() {
  // Official Track A install is the usual location of @libsql/client. The sidecar
  // must not depend on a worktree-local node_modules symlink that may be missing.
  const bases = [];
  const trackA = process.env.TRACK_A_ROOT || '/workspace/paper-trading';
  bases.push(import.meta.url);
  if (process.env.LIBSQL_NODE_PATH) bases.push(pathToFileURL(path.join(process.env.LIBSQL_NODE_PATH, 'package.json')).href);
  bases.push(pathToFileURL(path.join(trackA, 'package.json')).href);
  bases.push(pathToFileURL(path.join(trackA, 'node_modules', '@libsql', 'client', 'package.json')).href);
  const errors = [];
  for (const base of bases) {
    try {
      const {createClient} = createRequire(base)('@libsql/client');
      return {createClient};
    } catch (e) {
      errors.push(String(e && e.message || e).split('\n')[0]);
    }
  }
  throw new Error('ro_missing_libsql_client');
}
const {createClient} = loadLibsql();

export function rowsReadOf(result) {
  // Billed rows read if the client ever exposes it; null = not exposed.
  if (!result || typeof result !== 'object') return null;
  for (const key of ['rowsRead', 'rows_read']) {
    const v = result[key];
    if (typeof v === 'number' && Number.isFinite(v) && v >= 0) return v;
    if (typeof v === 'bigint' && v >= 0n) return Number(v);
  }
  return null;
}
const FORBIDDEN = /\b(INSERT|UPDATE|DELETE|REPLACE|UPSERT|CREATE|DROP|ALTER|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|ANALYZE|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE)\b/i;
export function assertReadOnly(sql) {
  const s = String(sql || '').trim();
  if (!/^(SELECT|WITH)\b/i.test(s)) throw Error('ro_not_select');
  if (s.replace(/'[^']*'/g, "''").includes(';')) throw Error('ro_multi_statement');
  if (FORBIDDEN.test(s.replace(/'[^']*'/g, "''"))) throw Error('ro_forbidden_keyword');
  return s;
}
async function main() {
  const req = JSON.parse(fs.readFileSync(0, 'utf8'));
  const queries = (req.queries || []).map(q => ({sql: assertReadOnly(q.sql), args: q.args || []}));
  const envFile = process.env.PAPER_ENV_FILE || '/workspace/sahil-fyers-turso/.env'; // box default
  const env = {};
  if (fs.existsSync(envFile)) {
    for (const l of fs.readFileSync(envFile, 'utf8').split('\n')) {
      const p = l.indexOf('=');
      if (p > 0 && !l.startsWith('#')) env[l.slice(0, p).trim()] = l.slice(p + 1).trim().replace(/^(['"])(.*)\1$/, '$2');
    }
  } else {
    // Render mode: no env file; Turso creds come from process.env.
    for (const k of ['TURSO_DATABASE_URL', 'TURSO_AUTH_TOKEN']) if (process.env[k]) env[k] = process.env[k];
  }
  const db = createClient({url: env.TURSO_DATABASE_URL, authToken: env.TURSO_AUTH_TOKEN});
  const tx = await db.transaction('read');
  const out = [];
  let rowsRead = null;
  try {
    for (const q of queries) {
      const r = await tx.execute(q);
      const n = rowsReadOf(r);
      if (n !== null) rowsRead = (rowsRead || 0) + n;
      out.push(r.rows.map(row => Object.fromEntries(r.columns.map((c, i) => [c, typeof row[i] === 'bigint' ? Number(row[i]) : row[i]]))));
    }
  } finally { tx.close(); }
  if (process.env.TURSO_ROWS_READ_TELEMETRY === '1') {
    process.stderr.write(JSON.stringify({
      rows_read: rowsRead,
      rows_read_source: rowsRead === null ? 'not_exposed' : 'libsql_result',
      statements: queries.length,
    }) + '\n');
  }
  process.stdout.write(JSON.stringify(out));
}
if (process.argv[1] && process.argv[1].endsWith('turso_ro.mjs')) {
  main().catch(e => { const m = String(e && e.message || e); process.stderr.write(JSON.stringify({code: /^ro_/.test(m) ? m : 'turso_read_failed'}) + '\n'); process.exit(2); });
}
