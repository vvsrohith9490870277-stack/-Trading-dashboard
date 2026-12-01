"""Retention for the two big append-only audit tables (item 8 of the Turso
read budget, approved 30 Nov 2026 20:51 IST).

Keeps the last KEEP_DAYS (60) IST days of paper_quote_audit and paper_runs in
namespace paper_v2 and moves older rows to a gzipped JSONL archive:

  1. read the old rows in index order (namespace, timestamp, id), at most
     batch_size per statement and max_batches statements per table per run;
  2. write every row to <archive_dir>/<table>-<ns>-before-<cutoff>-<stamp>.jsonl.gz
     (a temp file, closed, fsynced, renamed, then re-read and checked
     against the exact id list);
  3. only then delete those ids, batch_size per DELETE, by primary key.

Protected (never deleted, whatever their age):
  * every quote of a symbol with an open position (paper_positions qty>0);
  * the latest accepted quote of each symbol (the dashboard's last price);
  * the latest run of each kind (the dashboard's run health).

Nothing else is touched: no ledger table (positions, fills, decisions,
signals, cash/pnl, charges, job runs, shadow signals), no paper_events. Only
namespace paper_v2 is accepted; paper_v1, trial and test namespaces are
refused before any statement is sent. Deletes are refused 09:00-16:00 IST on
trading days. A second run finds nothing older than the cutoff (besides the
protected rows) and writes no archive. On Render an archive directory under
/tmp (the container's ephemeral disk) is refused unless
PAPER_RETENTION_ARCHIVE_DIR points elsewhere or
PAPER_RETENTION_ALLOW_EPHEMERAL_ARCHIVE=1 accepts that the archive may be lost
on the next restart.
"""
import gzip
import json
import os
import uuid
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
KEEP_DAYS = 60
ALLOWED_NAMESPACES = frozenset({'paper_v2'})
# table -> timestamp column; both have (namespace, ts, id) indexes
# (paper_quote_audit_ns_observed_idx, paper_runs_ns_at_idx).
TABLES = {'paper_quote_audit': 'observed_at', 'paper_runs': 'at'}
BATCH_SIZE = 500
MAX_BATCHES = 200          # 100k rows per table per run
WEEKLY_DAYS = 6
MARKET_GUARD = (dtime(9, 0), dtime(16, 0))


def cutoff_day(now, keep_days=KEEP_DAYS):
    """Rows whose timestamp sorts before this IST day are old. Timestamps are
    stored as IST ISO strings, so the day prefix compares directly."""
    return (now.astimezone(IST).date() - timedelta(days=keep_days)).isoformat()


def archive_dir(out_dir):
    env = os.environ.get('PAPER_RETENTION_ARCHIVE_DIR')
    return Path(env) if env else Path(out_dir) / 'retention'


def durability_block(adir):
    """'archive_dir_not_durable' when the archive would land on Render's
    ephemeral /tmp disk without an explicit override, else None."""
    if os.environ.get('PAPER_RUNTIME') != 'render':
        return None
    if os.environ.get('PAPER_RETENTION_ALLOW_EPHEMERAL_ARCHIVE') == '1':
        return None
    p = str(Path(adir))
    if p == '/tmp' or p.startswith('/tmp/'):
        return 'archive_dir_not_durable'
    return None


def is_due(db, namespace, now):
    """Weekly: due when no successful retention run in the last 6 days."""
    rows = db.query("SELECT at FROM paper_runs WHERE namespace=? AND"
                    " kind='retention' AND status='ok' ORDER BY at DESC,id DESC"
                    " LIMIT 1", (namespace,))
    if not rows:
        return True
    last = datetime.fromisoformat(rows[0]['at'])
    if last.tzinfo is None:
        last = last.replace(tzinfo=IST)
    return now - last >= timedelta(days=WEEKLY_DAYS)


def _default_trading_day(day):
    try:
        import render_schedule as rsch
        return rsch.is_trading_day(day)
    except Exception:
        return day.weekday() < 5


def _in_market_guard(now, trading_day):
    t = now.astimezone(IST)
    return bool(trading_day(t.date())) and MARKET_GUARD[0] <= t.time() < MARKET_GUARD[1]


def _qs(n):
    return ','.join('?' * n)


def _open_symbols(db, namespace):
    return sorted({r['symbol'] for r in db.query(
        'SELECT symbol FROM paper_positions WHERE namespace=? AND qty>0',
        (namespace,))})


def _latest_ids(db, table, namespace, keys):
    """Latest protected id per symbol (accepted quote) or per kind (run)."""
    if table == 'paper_quote_audit':
        sub = ('(SELECT MAX(m.id) FROM paper_quote_audit m WHERE m.namespace=?'
               ' AND m.symbol=s.value AND m.accepted=1)')
    else:
        sub = ('(SELECT m.id FROM paper_runs m WHERE m.namespace=? AND'
               ' m.kind=s.value ORDER BY m.at DESC,m.id DESC LIMIT 1)')
    rows = db.query('SELECT s.value AS k,%s AS id FROM json_each(?) s' % sub,
                    (namespace, json.dumps(sorted(keys))))
    return {r['k']: r['id'] for r in rows}


def _finish_archive(gz, raw, temp, final):
    gz.close()
    raw.flush()
    os.fsync(raw.fileno())
    raw.close()
    os.replace(temp, final)
    try:
        dfd = os.open(str(Path(final).parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _verify_archive(path, ids):
    seen = []
    with gzip.open(path, 'rt') as f:
        for line in f:
            if line.strip():
                seen.append(json.loads(line)['id'])
    return len(seen) == len(ids) and set(seen) == set(ids)


def _table(db, table, namespace, cutoff, adir, stamp, dry_run, batch_size,
           max_batches):
    ts = TABLES[table]
    key = 'symbol' if table == 'paper_quote_audit' else 'kind'
    rep = {'older_than_cutoff': None, 'scanned': 0, 'protected': 0,
           'would_delete': 0, 'deleted': 0, 'archive': None,
           'more_remaining': False}
    held = _open_symbols(db, namespace) if table == 'paper_quote_audit' else []
    excl = (' AND symbol NOT IN (%s)' % _qs(len(held))) if held else ''
    if held:
        rep['protected'] += db.query(
            'SELECT COUNT(*) AS n FROM paper_quote_audit WHERE namespace=? AND'
            ' symbol IN (%s) AND observed_at<?' % _qs(len(held)),
            (namespace, *held, cutoff))[0]['n']
    if dry_run:
        rep['older_than_cutoff'] = db.query(
            'SELECT COUNT(*) AS n FROM %s WHERE namespace=? AND %s<?'
            % (table, ts), (namespace, cutoff))[0]['n']
    page = ('SELECT * FROM {t} WHERE namespace=? AND {ts}<? AND ({ts},id)>(?,?)'
            '{excl} ORDER BY {ts},id LIMIT ?').format(t=table, ts=ts, excl=excl)
    latest = {}
    ids = []
    gz = raw = temp = None
    final = None
    if not dry_run:
        adir.mkdir(parents=True, exist_ok=True)
        final = adir / ('%s-%s-before-%s-%s.jsonl.gz'
                        % (table, namespace, cutoff, stamp))
        temp = Path(str(final) + '.tmp')
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        raw = os.fdopen(fd, 'wb')
        gz = gzip.GzipFile(fileobj=raw, mode='wb', mtime=0)
    try:
        cursor = ('', 0)
        batches = 0
        while True:
            if batches >= max_batches:
                rep['more_remaining'] = bool(db.query(
                    page.replace('SELECT *', 'SELECT id', 1),
                    (namespace, cutoff, *cursor, *held, 1)))
                break
            rows = db.query(page, (namespace, cutoff, *cursor, *held,
                                   batch_size))
            batches += 1
            if not rows:
                break
            rep['scanned'] += len(rows)
            new = {r[key] for r in rows} - set(latest)
            if new:
                latest.update(_latest_ids(db, table, namespace, new))
            for r in rows:
                if latest.get(r[key]) == r['id']:
                    rep['protected'] += 1
                    continue
                rep['would_delete'] += 1
                if gz is not None:
                    gz.write((json.dumps(r, separators=(',', ':'),
                                         sort_keys=True) + '\n').encode())
                    ids.append(r['id'])
            cursor = (rows[-1][ts], rows[-1]['id'])
            if len(rows) < batch_size:
                break
        if dry_run:
            return rep, True
        if not ids:
            gz.close()
            raw.close()
            temp.unlink()
            return rep, True
        _finish_archive(gz, raw, temp, final)
        gz = None
    except BaseException:
        if gz is not None:
            try:
                gz.close()
                raw.close()
            except Exception:
                pass
        if temp is not None and temp.exists():
            temp.unlink()
        raise
    rep['archive'] = str(final)
    if not _verify_archive(final, ids):
        rep['reason'] = 'archive_verification_failed'
        return rep, False
    for i in range(0, len(ids), batch_size):
        chunk = ids[i:i + batch_size]
        db.batch([('DELETE FROM %s WHERE namespace=? AND id IN (%s)'
                   % (table, _qs(len(chunk))), (namespace, *chunk))])
        rep['deleted'] += len(chunk)
    return rep, True


def run(db, namespace, out_dir, now=None, dry_run=False, keep_days=KEEP_DAYS,
        batch_size=BATCH_SIZE, max_batches=MAX_BATCHES, trading_day=None):
    now = now or datetime.now(IST)
    base = {'namespace': namespace, 'dry_run': bool(dry_run),
            'keep_days': keep_days}
    if not isinstance(namespace, str) or namespace not in ALLOWED_NAMESPACES:
        return {**base, 'status': 'refused', 'reason': 'namespace_not_allowed'}
    if not (1 <= int(batch_size) <= 1000 and 1 <= int(max_batches) <= 10000
            and int(keep_days) >= 60):
        return {**base, 'status': 'refused', 'reason': 'bounds'}
    adir = archive_dir(out_dir)
    if not dry_run:
        block = durability_block(adir)
        if block:
            return {**base, 'status': 'refused', 'reason': block,
                    'archive_dir': str(adir)}
        if _in_market_guard(now, trading_day or _default_trading_day):
            return {**base, 'status': 'refused', 'reason': 'market_hours'}
    cutoff = cutoff_day(now, keep_days)
    stamp = now.astimezone(IST).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:8]
    out = {**base, 'status': 'dry_run' if dry_run else 'ok', 'cutoff': cutoff,
           'archive_dir': str(adir), 'tables': {}}
    for table in TABLES:
        try:
            rep, ok = _table(db, table, namespace, cutoff, adir, stamp,
                             dry_run, batch_size, max_batches)
        except Exception as ex:
            out['tables'][table] = {'reason': 'error',
                                    'error': type(ex).__name__}
            out['status'] = 'failed'
            return out
        out['tables'][table] = rep
        if not ok:
            out['status'] = 'failed'
            return out
    return out


def run_cli(e, db, dry_run=False, ignore_weekly=False):
    """engine.py retention [--dry-run] [--ignore-weekly]."""
    import audit as al
    now = e.now()
    if not dry_run and not ignore_weekly and not is_due(db, e.NS, now):
        return {'status': 'not_due', 'namespace': e.NS,
                'reason': 'ran_within_%d_days' % WEEKLY_DAYS}
    rep = run(db, e.NS, al.out_dir(e), now=now, dry_run=dry_run,
              trading_day=lambda d: bool(e.session(d)))
    if rep.get('status') == 'ok' and hasattr(db, 'run'):
        db.run('retention', 'ok', cutoff=rep['cutoff'],
               deleted={t: v.get('deleted') for t, v in rep['tables'].items()},
               archives=[v.get('archive') for v in rep['tables'].values()
                         if v.get('archive')])
    return rep
