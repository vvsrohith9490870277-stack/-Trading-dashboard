"""Tests for render-deploy-03 Task 1: scan memory (golden output + caps).

The golden test pins the scan's byte-identical output on a small
deterministic fixture (30 symbols, 300 sessions, one crafted qualifying
symbol, one held strategy-7 position, one unavailable symbol, one
invalid-OHLC row). The golden file `tests/fixtures/render_scan_golden.json`
was recorded from the base code BEFORE any engine change; the test fails
on any difference.

Determinism notes (why the golden can be byte-identical at all):
- engine.now is frozen (T = 2026-11-20 10:00 IST -> completed day
  2026-11-19) and the namespace is fixed, so every timestamp the scan
  writes comes from the frozen clock.
- audit events carry random event_id/run_id, a wall-clock recorded_at
  and a duration_ms, so they are normalised before comparison:
  event_id -> E<i> by position, run_id -> R<j> by first sight,
  recorded_at -> null, duration_ms dropped, batch_id mapped.
- The scope/emit events (run_started, scan_started, scan_completed,
  run_completed) are NOT in the golden's ordered list: the audit spool
  replays them in uuid-filename order, so their DB insertion order is
  random by construction, and their recorded_at/duration_ms are wall
  clock. Their *content* (normalised) is still checked in the
  all-events multiset.
- The golden holds the scan's own audit events in db.batch statement
  order (captured by a spy), the report dict, and the sorted rows of
  paper_watermarks, paper_signals, paper_qualifier_states,
  paper_prefilter_states, paper_scan_batches and paper_data_audit.

Record the golden (base code only, never after an engine change):
  RENDER_RECORD_GOLDEN=1 python -m unittest \
      tests.test_render_scan_memory.ScanGolden
"""
import json
import os
import re
import resource
import sqlite3
import subprocess
import sys
import threading
import unittest
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import engine as e
import render_mem_fixture as rmf

T = datetime(2026, 11, 20, 10, tzinfo=e.IST)
TARGET = '2026-11-19'
NS = 'test_rendermem_golden'
GOLDEN = HERE / 'fixtures' / 'render_scan_golden.json'
GOLDEN_TABLES = ('paper_watermarks', 'paper_signals',
                 'paper_qualifier_states', 'paper_prefilter_states',
                 'paper_scan_batches', 'paper_data_audit')
# audit.paper_events columns, in order (see audit.COLUMNS).
EVENT_COLS = ('namespace', 'event_id', 'run_id', 'session_day', 'source_at',
              'recorded_at', 'event_type', 'severity', 'outcome', 'strategy',
              'symbol', 'bar_date', 'signal_id', 'policy_version',
              'input_policy_version', 'data_json')

CHUNK_SYMBOLS = int(os.environ.get('RENDER_SCAN_CHUNK_SYMBOLS', '10'))
BATCH_MAX = int(os.environ.get('RENDER_SCAN_BATCH_MAX', '200'))
RSS_CAP_MB = int(os.environ.get('RENDER_SCAN_RSS_CAP_MB', '300'))


class DummyApi:
    """Scan with do_sync=False never touches the market-data API."""


def _norm_event(row, run_map, pos):
    """Normalise one paper_events row (tuple in EVENT_COLS order) for the
    golden: random ids replaced by position/first-sight ordinals,
    wall-clock fields dropped, data_json canonicalised."""
    d = dict(zip(EVENT_COLS, row))
    d['event_id'] = 'E%d' % pos
    rid = d['run_id']
    if rid not in run_map:
        run_map[rid] = 'R%d' % (len(run_map) + 1)
    d['run_id'] = run_map[rid]
    d['recorded_at'] = None
    payload = json.loads(d['data_json'])
    if 'batch_id' in payload:
        payload['batch_id'] = run_map.get(payload['batch_id'],
                                          payload['batch_id'])
    payload.pop('duration_ms', None)
    d['data_json'] = json.dumps(payload, sort_keys=True,
                                separators=(',', ':'))
    return [d[c] for c in EVENT_COLS]


def _dump_tables(db, ns):
    out = {}
    for table in GOLDEN_TABLES:
        rows = db.query('SELECT * FROM %s WHERE namespace=?' % table, (ns,))
        out[table] = sorted([list(r.values()) for r in rows],
                            key=lambda r: json.dumps(r, default=str,
                                                     sort_keys=True))
    return out


def _dump_audit_multiset(db, ns, session_day):
    """All paper_events rows for the namespace+session, normalised with
    ids dropped (content check only; order is covered by the stm list)."""
    rows = db.query(
        'SELECT * FROM paper_events WHERE namespace=? AND session_day=?',
        (ns, session_day))
    out = []
    for r in rows:
        d = dict(zip(EVENT_COLS, [r[c] for c in EVENT_COLS]))
        d['event_id'] = None
        d['run_id'] = None
        d['recorded_at'] = None
        payload = json.loads(d['data_json'])
        payload.pop('batch_id', None)
        payload.pop('duration_ms', None)
        d['data_json'] = json.dumps(payload, sort_keys=True,
                                    separators=(',', ':'))
        out.append(json.dumps([d[c] for c in EVENT_COLS], default=str))
    return sorted(out)


# The sector-cap overlay (Decision 6) adds two keys to the scan report:
# 'sector_cap_skipped' and 'sector_cap_policy'. The golden fixture is
# ~6 MB and cannot be pushed through the push tool (HTTP 413: request
# body too large), so the fixture stays on the main version, which
# predates those keys. The golden comparison therefore strips them
# from both sides — the fresh scan output and the fixture (in case it
# was ever re-recorded with them) — so the comparison stays
# self-consistent either way. The keys themselves are covered by
# tests/test_sector_cap.py, so no coverage is lost.
SECTOR_CAP_REPORT_KEYS = ('sector_cap_skipped', 'sector_cap_policy')

# I13 year-end 2027 follow-up: session_input_policy version
# verified_live_inputs_v1 -> v2 and coverage_through
# 2026-12-31 -> 2027-12-31 (date-only renewal, zero rule changes).
# The golden fixture embeds the old version/coverage in the report,
# state rows and audit payloads; like the sector-cap keys above, the
# ~6 MB fixture is not re-recorded for this, so both sides are
# normalised to the fixture's values before comparison. The renewal
# itself is covered by tests/test_year_end_2027_followup.py.
_COVERAGE_THROUGH_2027 = re.compile(
    r'(coverage_through\\?":\s*\\?")2027-12-31')


def _normalize_session_policy_renewal(value):
    """Copy of a golden structure with the session-policy renewal
    (version v2, coverage through 2027-12-31) mapped back to the
    fixture's v1 / 2026-12-31. Idempotent."""
    if isinstance(value, str):
        value = value.replace('verified_live_inputs_v2',
                              'verified_live_inputs_v1')
        return _COVERAGE_THROUGH_2027.sub(r'\g<1>2026-12-31', value)
    if isinstance(value, list):
        return [_normalize_session_policy_renewal(v) for v in value]
    if isinstance(value, dict):
        return {k: ('2026-12-31' if k == 'coverage_through'
                    and v == '2027-12-31'
                    else _normalize_session_policy_renewal(v))
                for k, v in value.items()}
    return value
# paper_scan_batches columns: (namespace, bar_date, scanned_at, status,
# report_json) — see schema.sql.
_SCAN_BATCHES_REPORT_JSON_IDX = 4
# paper_events row (EVENT_COLS order) field indices.
_EVENT_TYPE_IDX = EVENT_COLS.index('event_type')
_EVENT_DATA_JSON_IDX = EVENT_COLS.index('data_json')


def _strip_sector_cap_report_keys(report):
    """Copy of a scan report dict without the sector-cap keys."""
    r = dict(report)
    for k in SECTOR_CAP_REPORT_KEYS:
        r.pop(k, None)
    return r


def _strip_sector_cap_keys_from_tables(tables):
    """Copy of a golden tables dict with the sector-cap keys stripped
    from the report_json string in paper_scan_batches rows. The
    report_json is serialised by engine.js() (json.dumps with
    default=str, allow_nan=False, default separators, insertion
    order), so re-serialising with the same settings after dropping
    the keys reproduces the pre-sector-cap string exactly."""
    out = {}
    for name, rows in tables.items():
        if name == 'paper_watermarks':
            # WP-3/JM-2 changed watermark behaviour on purpose:
            # missing/UNAVAILABLE symbols no longer advance, so the
            # golden's watermark rows (recorded pre-WP-3, ~6 MB
            # fixture that cannot be re-pushed) no longer match.
            # Watermark behaviour is covered directly by
            # tests/test_scan_finalise.py and ScanAfterCutoff below.
            out[name] = []
            continue
        if name != 'paper_scan_batches':
            out[name] = rows
            continue
        new_rows = []
        for row in rows:
            row = list(row)
            rj = _strip_sector_cap_report_keys(
                json.loads(row[_SCAN_BATCHES_REPORT_JSON_IDX]))
            row[_SCAN_BATCHES_REPORT_JSON_IDX] = json.dumps(
                rj, default=str, allow_nan=False)
            new_rows.append(row)
        out[name] = new_rows
    return _normalize_session_policy_renewal(out)


def _strip_sector_cap_keys_from_multiset(multi):
    """Copy of a golden audit multiset with the sector-cap keys
    stripped from the scan_completed event payload. Each entry is a
    JSON string of a paper_events row (EVENT_COLS order); the payload
    is the data_json field, itself a JSON string that the multiset
    dump canonicalises with sort_keys=True and separators=(',', ':'),
    so re-serialising with the same settings reproduces the
    pre-sector-cap string exactly."""
    out = []
    for entry in multi:
        row = json.loads(entry)
        if row[_EVENT_TYPE_IDX] == 'scan_completed':
            payload = _strip_sector_cap_report_keys(
                json.loads(row[_EVENT_DATA_JSON_IDX]))
            row[_EVENT_DATA_JSON_IDX] = json.dumps(
                payload, sort_keys=True, separators=(',', ':'))
            entry = json.dumps(row, default=str)
        out.append(entry)
    return out


def _strip_sector_cap_keys_from_golden(golden):
    """Copy of a golden output dict with the sector-cap report keys
    stripped from the report, the paper_scan_batches report_json
    strings, and the scan_completed audit-event payloads. The
    audit_events_stm_order list is returned unchanged: scope events
    (including scan_completed) are spooled, not batched, so they
    never appear in it."""
    return _normalize_session_policy_renewal({
        'report': _strip_sector_cap_report_keys(golden['report']),
        'tables': _strip_sector_cap_keys_from_tables(golden['tables']),
        'audit_events_stm_order': golden['audit_events_stm_order'],
        'audit_events_all': _strip_sector_cap_keys_from_multiset(
            golden['audit_events_all']),
    })


class _BatchSpy:
    """Wrap db.batch: record every call's statements (for the golden's
    audit-event order and the batches-bounded test)."""

    def __init__(self, db):
        self.db = db
        self.calls = []
        self._orig = db.batch

    def __enter__(self):
        def spy(stm):
            self.calls.append(list(stm))
            return self._orig(stm)
        self.db.batch = spy
        return self

    def __exit__(self, *exc):
        self.db.batch = self._orig
        return False

    def audit_sequence(self):
        """The scan's own audit events in statement order: paper_events
        INSERTs from all batches up to and including the batch that
        carries the paper_scan_batches row (the final scan batch).
        Replay batches (scope events, uuid order) come after it and are
        excluded."""
        seq = []
        for call in self.calls:
            for sql, args in call:
                if 'INTO paper_events' in sql:
                    seq.append(tuple(args))
            if any('INTO paper_scan_batches' in sql for sql, _ in call):
                break
        run_map = {}
        return [_norm_event(row, run_map, i)
                for i, row in enumerate(seq)]


def _craft_qual_rows(sym, sessions, bench, strong_from):
    """The crafted qualifying symbol's bars: returns = 1.5x benchmark
    + drift, so beta ~1.5 and the momentum checks pass. `strong_from`
    is the first session index with the stronger drift (the last 25
    sessions of the fixture the rows were crafted for). It is a
    parameter, not len(sessions) - 25, so extending the fixture by
    one session replays the same rows for the first 300 sessions and
    only the new session's bar is new (I23 rework: the next-morning
    scan after a 16:05 run needs the 2026-11-20 bar)."""
    import random as _random
    rng = _random.Random(rmf.SEED + 4242)
    price = 100.0
    rows = []
    for j, day in enumerate(sessions):
        bret = bench[j] / bench[j - 1] - 1 if j else 0.0
        if j >= strong_from:
            # Last 25 sessions: a stronger drift so the 20-day
            # return is robustly positive (the benchmark's own
            # 20-day return is negative on this seed; a plain
            # 1.5x + 0.2%/day drift leaves return20 at -0.07%).
            r = 1.5 * bret + 0.008 + rng.gauss(0, 0.003)
        else:
            r = 1.5 * bret + 0.002 + rng.gauss(0, 0.006)
        o = price * (1 + rng.gauss(0, 0.003))
        c = max(0.01, o * (1 + r))
        h = max(o, c) * 1.003
        l = min(o, c) * 0.997
        rows.append((sym, day, round(o, 2), round(h, 2), round(l, 2),
                     round(c, 2), 200000, round(c * 200000, 2)))
        price = c
    return rows


def build_golden_db(path):
    """Small deterministic fixture: 30 universe symbols x 300 sessions,
    one crafted qualifying symbol, one held strategy-7 position, one
    unavailable symbol (the other 662 universe symbols have no bars),
    one invalid-OHLC row. Watermarks are seeded at the session before
    TARGET for the 30 symbols so the full signal logic runs (otherwise
    the scan only bootstraps watermarks and queues no signals)."""
    syms = rmf.universe_symbols(30)
    rmf.build_db(path, syms, 300, TARGET, rmf.SEED, NS)
    con = sqlite3.connect(str(path))
    try:
        sessions = rmf.session_list(TARGET, 300)
        prev = sessions[-2]
        # Crafted qualifying symbol: returns = 1.5x benchmark + drift,
        # so beta ~1.5 and the momentum checks pass.
        qual = syms[0]
        bench = [r[0] for r in con.execute(
            'SELECT close FROM index_ohlcv ORDER BY trade_date')]
        assert len(bench) == len(sessions)
        rows = _craft_qual_rows(qual, sessions, bench,
                                len(sessions) - 25)
        con.execute('DELETE FROM daily_ohlcv WHERE symbol=?', (qual,))
        con.executemany(
            'INSERT INTO daily_ohlcv(symbol,trade_date,open,high,low,'
            'close,volume,turnover,source,loaded_at) '
            'VALUES(?,?,?,?,?,?,?,?,\'RENDER_MEM_FIXTURE\','
            '\'2026-11-20T00:00:00+05:30\')', rows)
        # Invalid-OHLC row: high below low on a mid-history date.
        bad_day = sessions[100]
        con.execute(
            'INSERT OR REPLACE INTO daily_ohlcv(symbol,trade_date,open,'
            'high,low,close,volume,turnover,source,loaded_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?)',
            (syms[1], bad_day, 100.0, 50.0, 90.0, 95.0, 1000, 95000.0,
             'RENDER_MEM_FIXTURE', '2026-11-20T00:00:00+05:30'))
        # Held strategy-7 position (trail): entered on the session
        # before TARGET, high_water = the max close over its two bars,
        # so the trail (0.9 x high_water) is never touched by either
        # bar's low and no missed_stop_touch fires. The trail update
        # still runs (mark_price is None), so the position row is
        # written deterministically.
        held = syms[2]
        last2 = [r[0] for r in con.execute(
            'SELECT close FROM daily_ohlcv WHERE symbol=? '
            'ORDER BY trade_date DESC LIMIT 2', (held,))]
        assert len(last2) == 2
        con.execute(
            'INSERT INTO paper_positions(namespace,strategy,symbol,qty,'
            'entry_price,entry_at,high_water,mark_price,mark_at,'
            'updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (NS, 7, held, 500, last2[1], prev, max(last2), None, None,
             T.isoformat()))
        # Watermarks at the previous session for the 30 symbols.
        con.executemany(
            'INSERT INTO paper_watermarks(namespace,strategy,symbol,'
            'bar_date) VALUES(?,?,?,?)',
            [(NS, s, sym, prev) for sym in syms for s in range(1, 8)])
        con.commit()
    finally:
        con.close()
    return path


def run_scan_golden(db):
    """Run the scan in-process with the frozen clock and a batch spy.
    Returns (report, tables, audit_stm_order, audit_multiset). Note the
    audit multiset is keyed by the session day of engine.now() (the day
    the scan runs, T.date()), not the target bar: paper_events rows
    carry session_day = now's date and bar_date = the target."""
    with _BatchSpy(db) as spy:
        report = e.scan(db, DummyApi())
    tables = _dump_tables(db, NS)
    audit_seq = spy.audit_sequence()
    multi = _dump_audit_multiset(db, NS, T.date().isoformat())
    return report, tables, audit_seq, multi


def _add_next_session_bars(db_path, ns):
    """Simulate the 17:30 sync_history after a 16:05 scan: add the
    2026-11-20 bars (one more session) to a 300-session golden DB.

    The 29 ordinary symbols and the benchmark come from a throwaway
    301-call build: gen_bars is prefix-identical, so the new bar is
    the exact continuation of the fixture's price path. The qual
    symbol's bar is crafted by replaying its loop with the same
    strong-drift threshold, so its first 301 rows are unchanged and
    only the new bar is new. (session_list returns about n+1 entries:
    the Muhurat special session 2026-11-08 is appended to the weekday
    walk, so the fixture's 300-call list has 301 entries and the
    301-call list has 302 — and the first 301 of the 302-list are
    exactly the fixture's sessions.) Returns the new session's date.
    """
    sessions302 = rmf.session_list('2026-11-20', 301)
    sessions300 = rmf.session_list(TARGET, 300)
    assert sessions302[:len(sessions300)] == sessions300, (
        '302-session list does not extend the fixture sessions')
    assert sessions302[-1] == '2026-11-20'
    tmp = HERE / ('test_rendermem_ext_%s.sqlite' % uuid.uuid4().hex)
    try:
        syms = rmf.universe_symbols(30)
        rmf.build_db(str(tmp), syms, 301, '2026-11-20', rmf.SEED, ns)
        con = sqlite3.connect(str(tmp))
        try:
            bench302 = [r[0] for r in con.execute(
                'SELECT close FROM index_ohlcv ORDER BY trade_date')]
            assert len(bench302) == len(sessions302)
            # SELECT * is table order (trade_date, symbol, ...).
            rows302 = con.execute(
                'SELECT * FROM daily_ohlcv WHERE trade_date=?',
                ('2026-11-20',)).fetchall()
            idx302 = con.execute(
                'SELECT * FROM index_ohlcv WHERE trade_date=?',
                ('2026-11-20',)).fetchall()
        finally:
            con.close()
    finally:
        tmp.unlink(missing_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
    qual302 = _craft_qual_rows(
        syms[0], sessions302, bench302,
        len(sessions300) - 25)[len(sessions300)]
    con = sqlite3.connect(str(db_path))
    try:
        for row in rows302:
            if row[1] == syms[0]:
                continue  # the qual bar is crafted below, not copied
            con.execute(
                'INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?,?,?,?)',
                row)
        con.execute(
            'INSERT INTO daily_ohlcv(symbol,trade_date,open,high,low,'
            'close,volume,turnover,source,loaded_at) '
            'VALUES(?,?,?,?,?,?,?,?,\'RENDER_MEM_FIXTURE\','
            '\'2026-11-20T00:00:00+05:30\')', qual302)
        for row in idx302:
            con.execute(
                'INSERT INTO index_ohlcv VALUES(?,?,?,?,?,?,?,?,?,?)',
                row)
        con.commit()
    finally:
        con.close()
    return '2026-11-20'


class ChunkFrameTests(unittest.TestCase):
    """_chunk_frame (Task 1 fix): a chunk's history restricted to the
    chunk's symbols. The DB reader already filters, so this is a
    no-op on the real path (byte-identical); it makes the scan
    correct when the reader returns extra rows (a mock, or a future
    reader change) — without it, pass B processes every symbol in
    the frame for every chunk and strategy_audit[sym] accumulates
    past the audit list bound (test_full751)."""

    def test_keeps_only_chunk_symbols(self):
        import pandas as pd
        raw = pd.DataFrame([
            {'symbol': 'A-EQ', 'trade_date': '2026-11-09', 'open': 100.,
             'high': 102., 'low': 99., 'close': 101., 'volume': 1000.},
            {'symbol': 'B-EQ', 'trade_date': '2026-11-09', 'open': 100.,
             'high': 102., 'low': 99., 'close': 101., 'volume': 1000.},
            {'symbol': 'C-EQ', 'trade_date': '2026-11-09', 'open': 100.,
             'high': 102., 'low': 99., 'close': 101., 'volume': 1000.}])
        out = e._chunk_frame(raw, ['A-EQ', 'C-EQ'])
        self.assertEqual(sorted(out['symbol'].unique()), ['A-EQ', 'C-EQ'])
        self.assertEqual(len(out), 2)

    def test_empty_frame_passes_through(self):
        import pandas as pd
        raw = pd.DataFrame(columns=['symbol', 'trade_date', 'open',
                                    'high', 'low', 'close', 'volume'])
        out = e._chunk_frame(raw, ['A-EQ'])
        self.assertEqual(len(out), 0)


class ScanGolden(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_ns, cls._old_now = e.NS, e.now
        e.NS = NS
        e.now = lambda: T
        cls.path = HERE / ('test_rendermem_golden_%s.sqlite' % uuid.uuid4().hex)
        build_golden_db(cls.path)
        cls.db = e.DB(str(cls.path))

    @classmethod
    def tearDownClass(cls):
        try:
            cls.db.close_helper()
        except Exception:
            pass
        e.NS, e.now = cls._old_ns, cls._old_now
        cls.path.unlink(missing_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(cls.path) + suffix).unlink(missing_ok=True)

    def test_scan_golden_output_identical(self):
        report, tables, audit_seq, multi = run_scan_golden(self.db)
        got = {'report': report, 'tables': tables,
               'audit_events_stm_order': audit_seq,
               'audit_events_all': multi}
        if os.environ.get('RENDER_RECORD_GOLDEN') == '1':
            # Records the full output, sector-cap keys included; the
            # comparison below strips them from both sides, so a
            # re-recorded fixture still compares clean.
            GOLDEN.parent.mkdir(parents=True, exist_ok=True)
            GOLDEN.write_text(json.dumps(got, sort_keys=True,
                                         separators=(',', ':')))
            print('golden recorded: %s (%d bytes, %d audit events, '
                  'signals=%d)' % (GOLDEN, GOLDEN.stat().st_size,
                                    len(audit_seq),
                                    report['signals_queued']))
            return
        self.assertTrue(GOLDEN.exists(), 'golden file missing: %s' % GOLDEN)
        want = json.loads(GOLDEN.read_text())
        got = _strip_sector_cap_keys_from_golden(got)
        want = _strip_sector_cap_keys_from_golden(want)
        self.assertEqual(got['report'], want['report'], 'report differs')
        self.assertEqual(got['tables'], want['tables'], 'tables differ')
        self.assertEqual(got['audit_events_stm_order'],
                         want['audit_events_stm_order'],
                         'audit event order differs')
        self.assertEqual(got['audit_events_all'], want['audit_events_all'],
                         'audit event contents differ')


class ScanAfterCutoff(unittest.TestCase):
    """I23 rework (Grok review): a scan after the 16:00 completed-bar
    cutoff must not move watermarks, and the next morning's scan must
    still queue its signal. Runs on the 300-session golden fixture:
    at 16:05 on 2026-11-20 the target bar (2026-11-20) is not loaded
    yet, so every symbol with history misses it."""

    def _watermarks(self, db):
        rows = db.query(
            'SELECT symbol, bar_date FROM paper_watermarks WHERE '
            'namespace=?', (NS,))
        return {r['symbol']: r['bar_date'] for r in rows}

    def _cleanup(self, path):
        path.unlink(missing_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(path) + suffix).unlink(missing_ok=True)

    def test_scan_at_1605_moves_no_watermarks(self):
        # The 16:05 regression: at 16:05 the scan targets 2026-11-20
        # but the bars end 2026-11-19, so all 30 symbols with history
        # miss the target. Watermarks must stay at 2026-11-18, the
        # batch is 'partial', and one ERROR scan_partial_universe
        # event names the condition. (Before the rework every
        # watermark moved to 2026-11-20 and the next morning queued
        # nothing.)
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: datetime(2026, 11, 20, 16, 5,
                                           tzinfo=e.IST)
        path = HERE / ('test_rendermem_1605_%s.sqlite'
                       % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            db = e.DB(str(path))
            try:
                before = self._watermarks(db)
                self.assertEqual(len(before), 30)
                self.assertTrue(
                    all(v == '2026-11-18' for v in before.values()),
                    'fixture watermarks not at 2026-11-18')
                report = e.scan(db, DummyApi())
                self.assertEqual(report['signals_queued'], 0)
                self.assertEqual(report['target_completed_bar'],
                                 '2026-11-20')
                self.assertEqual(self._watermarks(db), before,
                                 'watermarks moved on a 16:05 scan')
                batches = db.query(
                    'SELECT * FROM paper_scan_batches WHERE namespace=?',
                    (NS,))
                self.assertEqual(len(batches), 1)
                self.assertEqual(batches[0]['status'], 'partial')
                events = db.query(
                    'SELECT * FROM paper_events WHERE namespace=? AND '
                    'event_type=?', (NS, 'scan_partial_universe'))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]['severity'], 'ERROR')
                data = json.loads(events[0]['data_json'])
                self.assertEqual(data['reason'],
                                 'majority_universe_skipped')
                self.assertEqual(data['symbols_count'], 30)
                self.assertEqual(data['universe_symbols'], 30)
                self.assertEqual(data['target_completed_bar'], '2026-11-20')
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            self._cleanup(path)

    def test_scan_next_morning_after_1605_still_signals(self):
        # Golden fixture: the 16:05 scan queues nothing and moves no
        # watermarks; after the 17:30 sync loads the 2026-11-20 bars,
        # the next trading morning's scan still queues the one
        # signal, and the batch row is upserted with the new report
        # (its status stays 'partial': the 662 symbols with no bars
        # are skipped on every scan). (2026-11-20
        # is a Friday, so the next trading morning is Monday
        # 2026-11-23 — Saturday 11-21 is not a session and the scan
        # refuses it outright.)
        old_ns, old_now = e.NS, e.now
        path = HERE / ('test_rendermem_next_%s.sqlite'
                       % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            db = e.DB(str(path))
            try:
                e.NS, e.now = NS, lambda: datetime(
                    2026, 11, 20, 16, 5, tzinfo=e.IST)
                report1605 = e.scan(db, DummyApi())
                self.assertEqual(report1605['signals_queued'], 0)
                _add_next_session_bars(path, NS)
                e.now = lambda: datetime(2026, 11, 23, 8, 45,
                                         tzinfo=e.IST)
                report = e.scan(db, DummyApi())
                self.assertEqual(report['signals_queued'], 1,
                                 'next morning queued %d, want 1'
                                 % report['signals_queued'])
                self.assertEqual(report['target_completed_bar'],
                                 '2026-11-20')
                after = self._watermarks(db)
                # WP-3/JM-2: only symbols with the target bar advance.
                # The 662 with no bars at all get no watermark row, so
                # a late bar can still queue its signal. Of the 30
                # fixture symbols, 29 advance to 2026-11-20; the one
                # differing value is 3MINDIA-EQ (syms[1], the fixture's
                # invalid-OHLC symbol), whose prefilter gate is
                # UNAVAILABLE, so WP-3 holds its watermark at the
                # seeded 2026-11-18 (all 7 strategies) instead of
                # latching it to 2026-11-20 as pre-WP-3 code did.
                # That hold is the intended behaviour: missing /
                # unusable data is not a decision.
                self.assertEqual(len(after), 30)
                self.assertEqual(after.pop('3MINDIA-EQ'), '2026-11-18')
                self.assertTrue(
                    all(v == '2026-11-20' for v in after.values()),
                    'watermarks not at 2026-11-20 after the morning scan')
                signals = db.query(
                    'SELECT * FROM paper_signals WHERE namespace=?',
                    (NS,))
                self.assertEqual(len(signals), 1)
                batches = db.query(
                    'SELECT * FROM paper_scan_batches WHERE namespace=?',
                    (NS,))
                self.assertEqual(len(batches), 1,
                                 'two batch rows for 2026-11-20')
                self.assertEqual(batches[0]['status'], 'partial')
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            self._cleanup(path)

    def test_scan_under_half_skipped_holds_watermarks(self):
        # WP-3/JM-2: even under half missing, the 2 symbols missing
        # the target bar keep their previous watermark (2026-11-18),
        # so a late bar still queues. Batch still 'partial', no
        # scan_partial_universe event. Qual symbol queues 1 signal.
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        path = HERE / ('test_rendermem_under_%s.sqlite'
                       % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            syms = rmf.universe_symbols(30)
            con = sqlite3.connect(str(path))
            try:
                con.execute(
                    'DELETE FROM daily_ohlcv WHERE symbol IN (?, ?)'
                    ' AND trade_date=?',
                    (syms[3], syms[4], '2026-11-19'))
                con.commit()
            finally:
                con.close()
            db = e.DB(str(path))
            try:
                report = e.scan(db, DummyApi())
                self.assertEqual(report['signals_queued'], 1)
                after = self._watermarks(db)
                self.assertEqual(after[syms[3]], '2026-11-18')
                self.assertEqual(after[syms[4]], '2026-11-18')
                batches = db.query(
                    'SELECT * FROM paper_scan_batches WHERE namespace=?',
                    (NS,))
                self.assertEqual(len(batches), 1)
                self.assertEqual(batches[0]['status'], 'partial')
                events = db.query(
                    'SELECT * FROM paper_events WHERE namespace=? AND '
                    'event_type=?', (NS, 'scan_partial_universe'))
                self.assertEqual(len(events), 0)
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            self._cleanup(path)

    def test_scan_with_no_usable_data_moves_no_watermarks(self):
        # S3 (Grok review): a scan whose history rows all fall on
        # closed dates has no usable data (with_data is empty) — the
        # watermark latch must treat it like majority-missing, or
        # every skipped symbol's watermark would move to the target
        # and the next scan would queue nothing. Build the golden
        # DB, replace every daily_ohlcv row with one closed-date row
        # per symbol (2026-11-10, a policy closed date), then scan
        # at 10:00: watermarks stay at 2026-11-18, the batch is
        # 'partial', and one ERROR scan_partial_universe event names
        # the condition (counting the 692 skipped symbols against
        # the 692-symbol universe).
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        path = HERE / ('test_rendermem_nodata_%s.sqlite'
                       % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            syms = rmf.universe_symbols(30)
            con = sqlite3.connect(str(path))
            try:
                con.execute('DELETE FROM daily_ohlcv')
                con.executemany(
                    'INSERT INTO daily_ohlcv(symbol,trade_date,open,'
                    'high,low,close,volume,turnover,source,loaded_at) '
                    'VALUES(?,?,100,100,100,100,1000,100000,'
                    '\'RENDER_MEM_FIXTURE\','
                    '\'2026-11-20T00:00:00+05:30\')',
                    [(s, '2026-11-10') for s in syms])
                con.commit()
            finally:
                con.close()
            db = e.DB(str(path))
            try:
                before = self._watermarks(db)
                self.assertEqual(len(before), 30)
                self.assertTrue(
                    all(v == '2026-11-18' for v in before.values()),
                    'fixture watermarks not at 2026-11-18')
                report = e.scan(db, DummyApi())
                self.assertEqual(report['signals_queued'], 0)
                self.assertEqual(report['target_completed_bar'],
                                 '2026-11-19')
                self.assertEqual(self._watermarks(db), before,
                                 'watermarks moved on a no-data scan')
                batches = db.query(
                    'SELECT * FROM paper_scan_batches WHERE namespace=?',
                    (NS,))
                self.assertEqual(len(batches), 1)
                self.assertEqual(batches[0]['status'], 'partial')
                events = db.query(
                    'SELECT * FROM paper_events WHERE namespace=? AND '
                    'event_type=?', (NS, 'scan_partial_universe'))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]['severity'], 'ERROR')
                data = json.loads(events[0]['data_json'])
                self.assertEqual(data['reason'],
                                 'majority_universe_skipped')
                self.assertEqual(data['symbols_count'], 692)
                self.assertEqual(data['universe_symbols'], 692)
                self.assertEqual(data['target_completed_bar'], '2026-11-19')
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            self._cleanup(path)


class ScanMemory(unittest.TestCase):
    """Full-size scan as a subprocess: peak tree RSS under the cap."""

    def test_scan_peak_memory_under_cap(self):
        if not os.path.exists('/proc/self/status'):
            self.skipTest('no /proc on this machine')
        import shutil
        if shutil.which('node') is None:
            self.skipTest('node missing')
        db_path = HERE / ('test_rendermem_mem_%s.sqlite' % uuid.uuid4().hex)
        try:
            rmf.build_db(str(db_path))
            res = rmf.measure_scan(str(db_path))
        finally:
            db_path.unlink(missing_ok=True)
            for suffix in ('-wal', '-shm', '-journal'):
                Path(str(db_path) + suffix).unlink(missing_ok=True)
        print('scan peak: tree=%d MiB python=%d MiB node=%d MiB '
              'wall=%.1fs exit=%d (cap %d MiB)' % (
                  res['peak_tree_mb'], res['peak_python_mb'],
                  res['peak_node_mb'], res['wall_s'], res['exit_code'],
                  RSS_CAP_MB))
        self.assertEqual(res['exit_code'], 0, res['stdout_tail'][-500:])
        self.assertLessEqual(res['peak_tree_mb'], RSS_CAP_MB,
                             'scan tree peak %d MiB exceeds cap %d MiB'
                             % (res['peak_tree_mb'], RSS_CAP_MB))


class ScanBatches(unittest.TestCase):
    """The largest single db.batch call during a full-size scan holds at
    most BATCH_MAX statements (spy on db.batch)."""

    def test_scan_batches_bounded(self):
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        db_path = HERE / ('test_rendermem_batch_%s.sqlite' % uuid.uuid4().hex)
        try:
            rmf.build_db(str(db_path))
            db = e.DB(str(db_path))
            try:
                with _BatchSpy(db) as spy:
                    e.scan(db, DummyApi())
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            db_path.unlink(missing_ok=True)
            for suffix in ('-wal', '-shm', '-journal'):
                Path(str(db_path) + suffix).unlink(missing_ok=True)
        sizes = [len(c) for c in spy.calls if c]
        biggest = max(sizes) if sizes else 0
        print('batch calls: %d, biggest single batch: %d statements '
              '(max %d)' % (len(sizes), biggest, BATCH_MAX))
        self.assertLessEqual(biggest, BATCH_MAX,
                             'largest batch %d exceeds %d'
                             % (biggest, BATCH_MAX))


class JobOutput(unittest.TestCase):
    """A fake job child printing 50 MB of stdout must not grow the
    supervisor's RSS by 20 MB, and the recorded tail is the last 2000
    characters."""

    def test_job_output_not_buffered(self):
        import render_app as ra
        before = ra.rh.memory_rss_mb()
        code = ('import sys; sys.stdout.write("x" * (50 * 1024 * 1024)); '
                'sys.stdout.flush()')
        res = ra.run_job_streaming([sys.executable, '-c', code], None)
        after = ra.rh.memory_rss_mb()
        growth = after - before
        print('supervisor RSS growth: %d MiB (limit 20), tail len %d'
              % (growth, len(res['stdout_tail'])))
        self.assertEqual(res['exit_code'], 0)
        self.assertLess(growth, 20,
                        'streaming job grew supervisor RSS by %d MiB'
                        % growth)
        self.assertEqual(len(res['stdout_tail']), 2000)
        self.assertEqual(res['stdout_tail'], 'x' * 2000)


class RerunIdempotent(unittest.TestCase):
    """Abort after the 3rd batch, re-run, final state tables and the
    audit-event sequence equal the golden. (paper_events as a multiset
    is excluded: the aborted run's own scope events legitimately remain
    in the append-only audit log.)"""

    def test_scan_rerun_after_partial_batch_idempotent(self):
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        path = HERE / ('test_rendermem_rerun_%s.sqlite' % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            db = e.DB(str(path))
            try:
                # Abort on the 3rd batch that writes a scan table
                # (prefilter/qualifier/watermark/signal/scan_batches).
                # Pure-audit replay batches are not counted: on the
                # base code the scan writes everything in ONE batch,
                # so the abort never fires there and this test fails
                # (the G6 check). On the streamed code the 3rd such
                # batch is a prefilter flush, so the abort lands
                # mid-scan, before any watermark or signal is written.
                scan_tables = ('paper_prefilter_states',
                               'paper_qualifier_states', 'paper_watermarks',
                               'paper_signals', 'paper_scan_batches')
                calls = {'n': 0}
                orig = db.batch

                def aborting(stm):
                    if any('INTO %s' % t in sql for sql, _ in stm
                           for t in scan_tables):
                        calls['n'] += 1
                        if calls['n'] == 3:
                            raise RuntimeError(
                                'simulated_kill_after_3_batches')
                    return orig(stm)

                db.batch = aborting
                with self.assertRaises(RuntimeError):
                    e.scan(db, DummyApi())
                db.batch = orig
                report, tables, audit_seq, multi = run_scan_golden(db)
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            path.unlink(missing_ok=True)
            for suffix in ('-wal', '-shm', '-journal'):
                Path(str(path) + suffix).unlink(missing_ok=True)
        got = _strip_sector_cap_keys_from_golden({
            'report': report, 'tables': tables,
            'audit_events_stm_order': audit_seq,
            'audit_events_all': multi})
        want = _strip_sector_cap_keys_from_golden(
            json.loads(GOLDEN.read_text()))
        self.assertEqual(got['report'], want['report'], 'report differs')
        self.assertEqual(got['tables'], want['tables'], 'tables differ')
        self.assertEqual(got['audit_events_stm_order'],
                         want['audit_events_stm_order'],
                         'audit event order differs')

    def test_scan_rerun_after_signals_written_idempotent(self):
        # I23 on Render (rework): let the FIRST batch that writes a
        # signal commit, then abort on the next batch — the crash
        # lands mid-scan, after the signals really exist in the DB.
        # Re-run, and the day still has exactly one
        # paper_scan_batches row and the same signal ids — no
        # duplicate batch, no duplicate signals. The re-run report
        # is asserted except signals_queued, which is legitimately
        # 0 not 1 (the already-queued signal is skipped via the
        # pending set), a pre-existing reporting quirk out of scope.
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        path = HERE / ('test_rendermem_rerun2_%s.sqlite' % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            db = e.DB(str(path))
            try:
                orig = db.batch

                def aborting(stm):
                    # I23 rework: let the signals batch COMMIT, then
                    # abort on the very next batch, so the signals
                    # really are in the DB when the crash lands. The
                    # old abort fired BEFORE the signals batch, so
                    # the crash-after-signals case was never tested.
                    if aborting.done:
                        return orig(stm)
                    if any('INTO paper_signals' in sql for sql, _ in stm):
                        res = orig(stm)
                        aborting.armed = True
                        return res
                    if aborting.armed:
                        aborting.done = True
                        raise RuntimeError(
                            'simulated_kill_after_signals')
                    return orig(stm)

                aborting.armed = False
                aborting.done = False

                db.batch = aborting
                with self.assertRaises(RuntimeError):
                    e.scan(db, DummyApi())
                db.batch = orig
                _report, tables, audit_seq, _multi = run_scan_golden(db)
            finally:
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            path.unlink(missing_ok=True)
            for suffix in ('-wal', '-shm', '-journal'):
                Path(str(path) + suffix).unlink(missing_ok=True)
        want = json.loads(GOLDEN.read_text())
        batches = tables['paper_scan_batches']
        self.assertEqual(len(batches), 1,
                         're-run wrote a second scan batch row')
        self.assertEqual(tables['paper_signals'],
                         want['tables']['paper_signals'],
                         'signals differ after re-run (duplicates?)')
        # The re-run report legitimately differs: the already-queued
        # signal is skipped (signals_queued 0, not 1), so the batch
        # row's report_json differs too. Every other table must match
        # the golden exactly, and the batch report must match except
        # for signals_queued.
        # WP-3 rework: route both sides through the same strip
        # helper as ScanGolden. It blanks paper_watermarks (golden
        # recorded pre-WP-3 watermark behaviour; covered directly
        # by test_scan_finalise.py / ScanAfterCutoff) and strips
        # sector-cap keys from scan-batch report_json. Every other
        # table (signals, qualifier/prefilter states, data audit)
        # is still compared exactly, so a rerun that changes them
        # still fails here.
        self.assertEqual(
            {k: v for k, v in
             _strip_sector_cap_keys_from_tables(tables).items()
             if k != 'paper_scan_batches'},
            {k: v for k, v in
             _strip_sector_cap_keys_from_tables(
                 want['tables']).items()
             if k != 'paper_scan_batches'},
            'tables differ')
        self.assertEqual(batches[0][1], '2026-11-19')
        self.assertEqual(batches[0][3], 'partial')
        batch_report = json.loads(batches[0][4])
        self.assertEqual(batch_report['signals_queued'], 0)
        self.assertEqual(
            _normalize_session_policy_renewal(
                _strip_sector_cap_report_keys(
                    {k: v for k, v in batch_report.items()
                     if k != 'signals_queued'})),
            _normalize_session_policy_renewal(
                _strip_sector_cap_report_keys(
                    {k: v for k, v in want['report'].items()
                     if k != 'signals_queued'})),
            'batch report differs beyond signals_queued')
        # The audit sequence differs by exactly the one
        # paper_order_queued event the re-run does not emit (the
        # signal already exists); everything else must match. The
        # event ids are position ordinals, so they are re-numbered
        # after filtering — otherwise every event after the missing
        # one shifts by one and the comparison fails on ids alone.
        got_orders = [row for row in audit_seq
                      if row[6] == 'paper_order_queued']
        want_orders = [row for row in want['audit_events_stm_order']
                       if row[6] == 'paper_order_queued']
        self.assertEqual(len(got_orders), 0)
        self.assertEqual(len(want_orders), 1)

        def _renumber(seq):
            out = []
            for i, row in enumerate(seq):
                row = list(row)
                row[1] = 'E%d' % i
                out.append(row)
            return out

        self.assertEqual(
            _normalize_session_policy_renewal(
                _renumber([row for row in audit_seq
                           if row[6] != 'paper_order_queued'])),
            _normalize_session_policy_renewal(
                _renumber([row for row in want['audit_events_stm_order']
                           if row[6] != 'paper_order_queued'])),
            'audit event order differs')


class SingleNode(unittest.TestCase):
    """At most one node helper runs at a time during the scan, and the
    persistent helper is closed after the scan."""

    def test_scan_single_node_child_at_a_time(self):
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        path = HERE / ('test_rendermem_node_%s.sqlite' % uuid.uuid4().hex)
        try:
            build_golden_db(path)
            db = e.DB(str(path))
            live = {'n': 0, 'max': 0}
            orig = db._call_per_process

            def counting(a):
                live['n'] += 1
                live['max'] = max(live['max'], live['n'])
                try:
                    return orig(a)
                finally:
                    live['n'] -= 1

            db._call_per_process = counting
            try:
                e.scan(db, DummyApi())
            finally:
                db._call_per_process = orig
                db.close_helper()
        finally:
            e.NS, e.now = old_ns, old_now
            path.unlink(missing_ok=True)
            for suffix in ('-wal', '-shm', '-journal'):
                Path(str(path) + suffix).unlink(missing_ok=True)
        print('max concurrent node calls: %d' % live['max'])
        self.assertEqual(live['max'], 1,
                         'more than one node child at a time')
        self.assertIsNone(db.helper, 'helper left open after the scan')



class FetchOnceCounting(unittest.TestCase):
    """WP-52.3: one bar-read pass per scan. Counting every query
    statement that reads daily_ohlcv during a golden-fixture scan:
    the snapshot build (ceil(692/11)=63 statements) plus the
    1-statement target-date probe, and nothing in pass A/B.
    Baseline pass A/B alone was 2*ceil(692/10)=140 statements, each
    spawning a node db.mjs child. Watermarks are read once."""

    def test_one_bar_read_pass_and_watermarks_once(self):
        import tempfile
        old_ns, old_now = e.NS, e.now
        e.NS, e.now = NS, lambda: T
        path = HERE / ('test_rendermem_fetchonce_%s.sqlite'
                       % uuid.uuid4().hex)
        old_env = os.environ.get('PAPER_BAR_SNAPSHOT_DIR')
        try:
            build_golden_db(path)
            with tempfile.TemporaryDirectory() as snap_dir:
                os.environ['PAPER_BAR_SNAPSHOT_DIR'] = snap_dir
                db = e.DB(str(path))
                counts = {'bar': 0, 'watermarks': 0}
                orig = db._call_per_process

                def counting(a):
                    sql = a.get('sql') or ''
                    if a.get('action') == 'query':
                        if 'FROM daily_ohlcv' in sql:
                            counts['bar'] += 1
                        if (sql.startswith('SELECT')
                                and 'FROM paper_watermarks' in sql):
                            counts['watermarks'] += 1
                    return orig(a)

                db._call_per_process = counting
                try:
                    report = e.scan(db, DummyApi())
                finally:
                    db._call_per_process = orig
                    db.close_helper()
                files = list(Path(snap_dir).glob('bar-snapshot-*.sqlite'))
                self.assertLessEqual(len(files), 2)
            print('fetch-once bar statements: %d, watermark reads: %d'
                  % (counts['bar'], counts['watermarks']))
            self.assertGreater(report['signals_queued'], 0)
            # 63 build + 1 probe; at least halved vs the 140 baseline.
            self.assertLessEqual(counts['bar'], 64)
            self.assertLessEqual(counts['bar'] * 2, 140)
            self.assertEqual(counts['watermarks'], 1)
        finally:
            if old_env is None:
                os.environ.pop('PAPER_BAR_SNAPSHOT_DIR', None)
            else:
                os.environ['PAPER_BAR_SNAPSHOT_DIR'] = old_env
            e.NS, e.now = old_ns, old_now
            path.unlink(missing_ok=True)
            for suffix in ('-wal', '-shm', '-journal'):
                Path(str(path) + suffix).unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
