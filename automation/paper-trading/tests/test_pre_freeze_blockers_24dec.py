"""Pre-freeze blockers 24 Dec 2026: six regression groups.

1 NSE reference feeds: homepage cookie warm-up (403 warm-up does not
  discard the session), per-refresh session cap, archive attempt cap,
  persist reference_feeds_status:<day> only when ASM+GSM+series all
  ok, never overwrite good with bad, pre-open alert.
2 Adaptive morning fill cold-start budget latch waited out bounded.
3 Render image installs paper-trading @libsql/client; node_ok walks
  ancestor node_modules like Node resolution.
4 scan_finalise skips when today's scan already FINAL; normal path
  when missing/partial.
5 fill_without_decision: EXIT for SELL, ENTRY for BUY.
6 Non-zero scheduled child stderr tail sanitized/truncated to stdout;
  success silent.
HTTP is mocked only at the session/requests boundary. Local only.
"""
import io
import json
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import engine as e
import reference_feeds as rf
import render_app as ra
import render_state as rs
import runtime_deps as rd
import support_monitor as sm
import test_engine as fixtures

CFG = e.CFG['reference_feeds']
API = 'https://www.nseindia.com/api/reportASM'
DAY = '2026-11-09'
OK_SOURCES = {k: {'status': 'ok'} for k in ('asm', 'gsm', 'series')}
BAD_SOURCES = {'asm': {'status': 'unavailable', 'error': 'http_403'},
               'gsm': {'status': 'unavailable', 'error': 'http_403'},
               'series': {'status': 'ok'}}


class Resp:
    def __init__(self, status, body=None, kind='application/json'):
        self.status_code = status
        self.body = body
        self.headers = {'content-type': kind}

    def json(self):
        if isinstance(self.body, str):
            raise ValueError('not json')
        return self.body

    @property
    def text(self):
        return self.body if isinstance(self.body, str) else json.dumps(self.body)


class Session:
    def __init__(self, script, log):
        self.script = script
        self.log = log

    def get(self, url, headers=None, timeout=None):
        self.log.append((url, headers))
        return self.script.pop(0)

    def close(self):
        pass


def factory(scripts, log):
    it = iter(scripts)
    return lambda: Session(list(next(it)), log)


class FetcherWarmupTests(unittest.TestCase):
    def test_warmup_403_with_cookies_still_tries_data_once(self):
        # Homepage refuses but sets cookies; API then answers. Old
        # code discarded the session at warm-up and burned a fresh
        # session per attempt per source.
        log = []
        f = rf.NseFetcher(
            CFG, factory([[Resp(403), Resp(200, {'x': {'data': []}})]], log),
            lambda s: None)
        self.assertEqual(f(API), {'x': {'data': []}})
        self.assertEqual(f.sessions, 1)
        self.assertEqual(f.warmup_status, 403)
        # Warm-up is the homepage, not an API endpoint.
        self.assertEqual(log[0][0], CFG['nse_warmup_url'])
        self.assertNotIn('/api/', CFG['nse_warmup_url'])
        # Browser-like headers ride along (config, not hardcoded).
        _url, headers = log[-1]
        self.assertEqual(headers['X-Requested-With'], 'XMLHttpRequest')
        self.assertEqual(headers['Sec-Fetch-Site'], 'same-origin')
        self.assertEqual(headers['Referer'], CFG['nse_referers']['reportASM'])

    def test_session_cap_bounds_whole_refresh(self):
        cfg = dict(CFG, max_sessions_per_refresh=3)
        log = []
        scripts = [[Resp(403), Resp(403)] for _ in range(10)]
        f = rf.NseFetcher(cfg, factory(scripts, log), lambda s: None)
        with self.assertRaisesRegex(RuntimeError, 'http_403'):
            f(API)
        # Second source in the same refresh fails fast: no new
        # sessions beyond the cap, however many attempts remain.
        with self.assertRaisesRegex(RuntimeError, 'http_403'):
            f('https://www.nseindia.com/api/reportGSM')
        self.assertEqual(f.sessions, 3)

    def test_archive_host_gets_fewer_attempts(self):
        url = CFG['nse_asm_archive_urls'][0]
        calls = []

        def bare_get(u, headers=None, timeout=None):
            calls.append(u)
            return Resp(403)

        f = rf.NseFetcher(CFG, lambda: (_ for _ in ()).throw(
            AssertionError('archive must not open a www session')),
            lambda s: None)
        with patch.object(rf.requests, 'get', side_effect=bare_get):
            with self.assertRaisesRegex(RuntimeError, 'http_403'):
                f(url, as_json=False)
        self.assertEqual(len(calls), CFG['archive_max_attempts'])
        self.assertLess(CFG['archive_max_attempts'], CFG['max_attempts'])


class ReferenceStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp

    def stored(self):
        rows = self.db.query(
            'SELECT value FROM paper_meta WHERE namespace=? AND key=?',
            (e.NS, e.REFERENCE_STATUS_KEY + DAY))
        return json.loads(rows[0]['value']) if rows else None

    def test_persist_only_when_all_ok(self):
        out = e.record_reference_status_if_ready(
            self.db, DAY, {'sources': dict(BAD_SOURCES)})
        self.assertFalse(out['persisted'])
        self.assertEqual(out['unavailable'], ['asm', 'gsm'])
        self.assertIsNone(self.stored())
        out = e.record_reference_status_if_ready(
            self.db, DAY, {'sources': dict(OK_SOURCES)})
        self.assertTrue(out['persisted'])
        self.assertEqual(self.stored()['sources'],
                         {k: 'ok' for k in ('asm', 'gsm', 'series')})

    def test_bad_refresh_never_overwrites_good(self):
        e.record_reference_status_if_ready(
            self.db, DAY, {'sources': dict(OK_SOURCES)})
        good = self.stored()
        # Scan path: bad sample persists nothing.
        out = e.record_reference_status_if_ready(
            self.db, DAY, {'sources': dict(BAD_SOURCES)})
        self.assertFalse(out['persisted'])
        self.assertEqual(self.stored(), good)
        # Preflight path (record_reference_status): kept, reported.
        out = e.record_reference_status(
            self.db, DAY, {'sources': dict(BAD_SOURCES)})
        self.assertTrue(out['kept_existing_good'])
        self.assertEqual(self.stored(), good)
        # Gate still ready on the good proof (cache cleared by hand:
        # record paths clear it, the kept path must not stale it).
        e._SURV_CACHE.clear()
        with patch.dict(e.CFG, {'surveillance_fail_closed': True,
                                'surveillance_fail_closed_in_tests': True}):
            self.assertTrue(e.surveillance_ready(self.db, DAY)['ready'])

    def test_bad_status_stored_when_no_good_exists(self):
        out = e.record_reference_status(
            self.db, DAY, {'sources': dict(BAD_SOURCES)})
        self.assertEqual(out['sources']['asm'], 'unavailable')
        self.assertEqual(self.stored()['sources']['gsm'], 'unavailable')
        e._SURV_CACHE.clear()
        with patch.dict(e.CFG, {'surveillance_fail_closed': True,
                                'surveillance_fail_closed_in_tests': True}):
            ready = e.surveillance_ready(self.db, DAY)
        self.assertFalse(ready['ready'])
        self.assertEqual(ready['unavailable'], ['asm', 'gsm'])

    def test_preopen_alert_once_and_silent_when_ok(self):
        sent = []

        def sender(finding):
            sent.append(finding)
            return {'status': 'delivered', 'delivered': True}

        self.assertIsNone(e.reference_feeds_preopen_alert(
            self.db, DAY, {'sources': dict(OK_SOURCES)}, sender=sender))
        self.assertEqual(sent, [])
        out = e.reference_feeds_preopen_alert(
            self.db, DAY, {'sources': dict(BAD_SOURCES)}, sender=sender)
        self.assertEqual(out['unavailable'], ['asm', 'gsm'])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['severity'], 'SEV1')
        self.assertEqual(sent[0]['detector'], 'reference_feeds_unavailable')
        self.assertIn('asm,gsm', sent[0]['details']['reason'])
        # Same unavailable set again in-process: no second alert.
        out = e.reference_feeds_preopen_alert(
            self.db, DAY, {'sources': dict(BAD_SOURCES)}, sender=sender)
        self.assertEqual(out['status'], 'already_alerted')
        self.assertEqual(len(sent), 1)
        # Audit row written for the operator log.
        rows = self.db.query(
            "SELECT severity FROM paper_events WHERE namespace=? "
            "AND event_type='surveillance_data_missing'", (e.NS,))
        self.assertTrue(rows)

    def test_preopen_alert_sender_failure_is_reported_not_swallowed(self):
        def sender(finding):
            raise RuntimeError('ntfy_down')

        out = e.reference_feeds_preopen_alert(
            self.db, '2026-11-11', {'sources': dict(BAD_SOURCES)},
            sender=sender)
        self.assertEqual(out['status'], 'failed')
        self.assertEqual(out['error'], 'RuntimeError')
        self.assertFalse(out['delivered'])


class AdaptiveLatchTests(unittest.TestCase):
    def test_latch_waited_out_then_quotes(self):
        calls = []
        slept = []

        class Api:
            def quotes(self, symbols):
                calls.append(list(symbols))
                if len(calls) <= 3:
                    raise RuntimeError('market_data_budget_restart_safety')
                return {'ENGINERSIN-EQ': {'price': 328.7}}

        out = e.quotes_waiting_out_restart_latch(
            Api(), ['ENGINERSIN-EQ'], sleep=slept.append)
        self.assertEqual(out['ENGINERSIN-EQ']['price'], 328.7)
        self.assertEqual(len(calls), 4)
        step = float(e.MD['restart_safety_wait_step_seconds'])
        self.assertEqual(slept, [step] * 3)
        self.assertLessEqual(sum(slept),
                             float(e.MD['restart_safety_wait_max_seconds']))

    def test_latch_wait_is_bounded_and_other_errors_propagate(self):
        slept = []

        class Latched:
            def quotes(self, symbols):
                raise RuntimeError('market_data_budget_restart_safety')

        with self.assertRaisesRegex(
                RuntimeError, 'market_data_budget_restart_safety'):
            e.quotes_waiting_out_restart_latch(
                Latched(), ['X-EQ'], sleep=slept.append)
        self.assertLessEqual(
            sum(slept), float(e.MD['restart_safety_wait_max_seconds']))

        class Broken:
            def quotes(self, symbols):
                raise RuntimeError('market_data_rate_limit')

        slept.clear()
        with self.assertRaisesRegex(RuntimeError, 'market_data_rate_limit'):
            e.quotes_waiting_out_restart_latch(
                Broken(), ['X-EQ'], sleep=slept.append)
        self.assertEqual(slept, [])

    def test_cold_load_latch_uses_config_seconds(self):
        # Stored state older than 10 s latches for the configured
        # seconds; check() raises restart_safety inside the latch and
        # passes after it (the exact 24 Dec cold-start shape).
        now = datetime(2026, 12, 24, 9, 16, tzinfo=e.IST)
        clock = [now]
        stored = {'day': '2026-12-24', 'requests': 10,
                  'by_route': {'quotes': 10}, 'times': [],
                  'updated_at': (now - timedelta(minutes=30)).isoformat()}

        class Store:
            def get_budget(self, trial=False):
                return dict(stored)

            def put_budget(self, state, trial=False):
                stored.update(state)

        budget = e.RequestBudget(clock=lambda: clock[0],
                                 token_store=Store(), trial=False)
        with self.assertRaisesRegex(
                RuntimeError, 'market_data_budget_restart_safety'):
            budget.check('quotes')
        clock[0] = now + timedelta(
            seconds=float(e.MD['restart_safety_latch_seconds']) + 0.1)
        budget.check('quotes')  # no raise after the latch


class DockerNodeDepsTests(unittest.TestCase):
    def test_dockerfile_installs_paper_trading_lockfile(self):
        text = (ROOT / 'deploy' / 'render' / 'Dockerfile').read_text()
        self.assertIn(
            'COPY automation/paper-trading/package.json '
            'automation/paper-trading/package-lock.json '
            './automation/paper-trading/', text)
        self.assertIn(
            'RUN cd automation/paper-trading && npm ci --omit=dev', text)
        # Install happens before the source COPY that merges over it.
        self.assertLess(
            text.index('cd automation/paper-trading && npm ci'),
            text.index('COPY automation/paper-trading/ '
                       './automation/paper-trading/'))
        # The pinned client the engine expects is in that lockfile.
        lock = json.loads((HERE.parent / 'package-lock.json').read_text())
        pkg = lock['packages']['node_modules/@libsql/client']
        self.assertEqual(pkg['version'], '0.18.0')
        manifest = json.loads((HERE.parent / 'package.json').read_text())
        self.assertEqual(manifest['dependencies']['@libsql/client'],
                         pkg['version'])

    def test_node_ok_walks_ancestors_like_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / 'app'
            paper = app / 'automation' / 'paper-trading'
            paper.mkdir(parents=True)
            cfg = {'_root': paper,
                   'required_node_packages': ['@libsql/client']}
            with patch.dict('os.environ', {}, clear=True):
                ok, reason = rd._node_ok(cfg)
                self.assertFalse(ok)
                self.assertIn('@libsql/client', reason)
                # Root-only install (the old Render image): Node
                # resolves it from db.mjs, so node_ok must say ok.
                client = app / 'node_modules' / '@libsql' / 'client'
                client.mkdir(parents=True)
                (client / 'package.json').write_text('{"name":"x"}')
                self.assertEqual(rd._node_ok(cfg), (True, 'ok'))


class ScanFinaliseSkipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp
    WED_0910 = datetime(2026, 11, 11, 9, 10, tzinfo=e.IST)
    TARGET = '2026-11-09'  # completed_day(Wed 11 Nov morning); 10th holiday

    def seed_batch(self, status='ok', scanned='2026-11-11T08:45:00+05:30'):
        self.db.batch([(
            'INSERT OR REPLACE INTO paper_scan_batches'
            '(namespace,bar_date,scanned_at,status,report_json) '
            'VALUES(?,?,?,?,?)',
            (e.NS, self.TARGET, scanned, status,
             json.dumps({'signals_queued': 5,
                         'expected_excluded_symbols': ['HINDWAREAP-EQ']})))])

    def seed_final(self, strategies=range(1, 8)):
        self.db.batch([(
            'INSERT OR REPLACE INTO paper_top_picks'
            '(namespace,bar_date,strategy,rank,state,label,'
            'components_json,candidates_n,signals_n,ranking_version,'
            'created_at,finalized_at) VALUES(?,?,?,1,?,?,?,?,?,?,?,?)',
            (e.NS, self.TARGET, s, 'FINAL', 'TOP_PICK', '{}', 1, 1,
             'top_pick_v1', '2026-11-11T08:45:00+05:30',
             '2026-11-11T08:45:00+05:30')) for s in strategies])

    def test_already_final_skips_scan_entirely(self):
        self.seed_batch()
        self.seed_final()
        with patch.object(e, 'now', return_value=self.WED_0910), \
                patch.object(e, 'scan', side_effect=AssertionError(
                    'scan(do_sync=True) must not run when already FINAL')):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(out['status'], 'ok')
        self.assertTrue(out['skipped_already_final'])
        self.assertEqual(out['target_completed_bar'], self.TARGET)
        self.assertEqual(out['final_strategies'], list(range(1, 8)))
        self.assertEqual(out['signals_queued'], 5)
        self.assertEqual(out['sync_requests'], 0)
        rows = self.db.query(
            "SELECT status FROM paper_runs WHERE namespace=? "
            "AND kind='scan-finalise'", (e.NS,))
        self.assertEqual(rows[-1]['status'], 'ok')

    def test_missing_or_partial_runs_normal_path(self):
        calls = []

        def fake_scan(db, api, do_sync=False):
            calls.append(do_sync)
            return {'target_completed_bar': self.TARGET,
                    'unavailable_current_symbols': [],
                    'expected_excluded_symbols': [],
                    'signals_queued': 0, 'sync': {'requests': 2}}

        # No batch at all.
        with patch.object(e, 'now', return_value=self.WED_0910), \
                patch.object(e, 'scan', side_effect=fake_scan):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(calls, [True])
        self.assertNotIn('skipped_already_final', out)
        # Partial batch even with FINAL rows (FINAL by clock, missing
        # symbols): normal path.
        self.seed_batch(status='partial')
        self.seed_final()
        with patch.object(e, 'now', return_value=self.WED_0910), \
                patch.object(e, 'scan', side_effect=fake_scan):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(calls, [True, True])
        self.assertNotIn('skipped_already_final', out)
        # Ok batch but a strategy not FINAL: normal path.
        self.seed_batch(status='ok')
        self.db.batch([('DELETE FROM paper_top_picks WHERE namespace=? '
                        'AND strategy=7', (e.NS,))])
        with patch.object(e, 'now', return_value=self.WED_0910), \
                patch.object(e, 'scan', side_effect=fake_scan):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(calls, [True, True, True])
        # Yesterday's batch for the same target bar: not today's scan.
        self.seed_final()
        self.seed_batch(scanned='2026-11-09T08:45:00+05:30')
        with patch.object(e, 'now', return_value=self.WED_0910), \
                patch.object(e, 'scan', side_effect=fake_scan):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(len(calls), 4)
        self.assertNotIn('skipped_already_final', out)


class FillWithoutDecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(Path(self.tmp.name) / 'm.sqlite')
        rs.migrate(self.store)
        for stmt in (
                'CREATE TABLE IF NOT EXISTS paper_positions'
                '(namespace TEXT,strategy INTEGER,symbol TEXT,qty INTEGER,'
                'mark_price REAL,mark_at TEXT,high_water REAL,'
                'updated_at TEXT)',
                'CREATE TABLE IF NOT EXISTS paper_decisions'
                '(namespace TEXT,seq INTEGER,correlation_id TEXT,'
                'decision_type TEXT,strategy INTEGER,symbol TEXT,'
                'signal_id TEXT,source_at TEXT,recorded_at TEXT,'
                'prev_hash TEXT,entry_hash TEXT,payload_json TEXT)',
                'CREATE TABLE IF NOT EXISTS paper_fills'
                '(id INTEGER PRIMARY KEY AUTOINCREMENT,namespace TEXT,'
                'signal_id TEXT,strategy INTEGER,symbol TEXT,side TEXT,'
                'qty INTEGER,price REAL,quote_at TEXT,filled_at TEXT,'
                'reason TEXT,realized_pnl REAL,cashflow REAL,'
                'execution_path TEXT,UNIQUE(namespace,signal_id))',
                'CREATE TABLE IF NOT EXISTS paper_monitor_health'
                '(namespace TEXT PRIMARY KEY,pid INTEGER,'
                'heartbeat_at TEXT,status TEXT,detail_json TEXT)',
                'CREATE TABLE IF NOT EXISTS paper_equity_closes'
                '(namespace TEXT,book TEXT,strategy INTEGER,day TEXT,'
                'equity_paise INTEGER)'):
            self.store.execute(stmt, ())
        self.now = datetime(2026, 11, 23, 10, 30, tzinfo=e.IST)
        self.config = {'namespace': 'paper_v2',
                       'calendar_valid_from': '2026-11-01',
                       'calendar_valid_through': '2026-12-31',
                       'regular_session': ['09:15', '15:30'],
                       'holidays': [], 'special_sessions': {}}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add_fill(self, signal_id, side):
        self.store.execute(
            'INSERT INTO paper_fills(namespace,signal_id,strategy,symbol,'
            'side,qty,price,quote_at,filled_at,reason,realized_pnl,'
            'cashflow,execution_path) VALUES(?,?,1,?,?,10,100,?,?,?,0,0,?)',
            ('paper_v2', signal_id, 'INFY-EQ', side,
             self.now.isoformat(), self.now.isoformat(),
             'exit' if side == 'SELL' else 'entry', 'FEED_OPEN'))

    def add_decision(self, signal_id, decision_type, seq):
        self.store.execute(
            'INSERT INTO paper_decisions(namespace,seq,correlation_id,'
            'decision_type,strategy,symbol,signal_id,source_at,'
            'recorded_at,prev_hash,entry_hash,payload_json) '
            'VALUES(?,?,?,?,1,?,?,?,?,?,?,?)',
            ('paper_v2', seq, 'c' + str(seq), decision_type, 'INFY-EQ',
             signal_id, self.now.isoformat(), self.now.isoformat(),
             '0' * 64, '0' * 64, '{}'))

    def flagged(self):
        snap, _reads = sm.fetch_snapshot(
            self.store, 'paper_v2', 'paper_v2', self.config,
            {'ok': True}, self.now)
        return snap['fills_without_decision']

    def test_sell_with_exit_decision_no_alarm(self):
        self.add_fill('sig-sell-ok', 'SELL')
        self.add_decision('sig-sell-ok', 'EXIT', 1)
        self.assertEqual(self.flagged(), [])

    def test_sell_without_exit_still_alarms(self):
        self.add_fill('sig-sell-bare', 'SELL')
        # An ENTRY decision does not cover a SELL fill.
        self.add_decision('sig-sell-bare', 'ENTRY', 1)
        rows = self.flagged()
        self.assertEqual([r['signal_id'] for r in rows], ['sig-sell-bare'])
        self.assertEqual(rows[0]['side'], 'SELL')

    def test_buy_unchanged_entry_required(self):
        self.add_fill('sig-buy-ok', 'BUY')
        self.add_decision('sig-buy-ok', 'ENTRY', 1)
        self.add_fill('sig-buy-bare', 'BUY')
        self.add_decision('sig-buy-bare', 'EXIT', 2)
        rows = self.flagged()
        self.assertEqual([r['signal_id'] for r in rows], ['sig-buy-bare'])
        self.assertEqual(rows[0]['side'], 'BUY')


class ChildStderrTests(unittest.TestCase):
    SECRET = 'sk-live-1234567890abcdef'

    def test_redaction_patterns(self):
        raw = (
            'Traceback ... token=%s password: hunter2secret '
            'Authorization: Bearer abc.def.ghi '
            'https://user:p4ssw0rd@example.com/x '
            'libsql://db.example.com?authToken=%s '
            '"api_key": "%s" FYERS_PIN=123456 '
            'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart'
            % (self.SECRET, self.SECRET, self.SECRET))
        out = ra.sanitize_child_stderr(raw, env={})
        self.assertNotIn(self.SECRET, out)
        self.assertNotIn('hunter2secret', out)
        self.assertNotIn('p4ssw0rd', out)
        self.assertNotIn('abc.def.ghi', out)
        self.assertNotIn('123456', out)
        self.assertIn('[redacted]', out)
        self.assertIn('https://[redacted]@example.com/x', out)

    def test_exact_secret_env_value_scrubbed(self):
        out = ra.sanitize_child_stderr(
            'boom %s end' % self.SECRET,
            env={'TURSO_AUTH_TOKEN': self.SECRET})
        self.assertNotIn(self.SECRET, out)

    def test_cap_keeps_tail_and_is_bounded(self):
        raw = 'x' * 5000 + 'FINAL_ERROR_LINE'
        out = ra.sanitize_child_stderr(raw, cap=100, env={})
        self.assertEqual(len(out), 100)
        self.assertTrue(out.endswith('FINAL_ERROR_LINE'))
        # Env cap honoured but never above the hard max.
        self.assertEqual(
            ra.child_stderr_tail_cap(
                {'RENDER_CHILD_STDERR_TAIL_CHARS': '50'}), 50)
        self.assertEqual(
            ra.child_stderr_tail_cap(
                {'RENDER_CHILD_STDERR_TAIL_CHARS': '99999'}),
            ra.CHILD_STDERR_TAIL_CHARS_MAX)
        self.assertEqual(
            ra.child_stderr_tail_cap(
                {'RENDER_CHILD_STDERR_TAIL_CHARS': 'junk'}),
            ra.CHILD_STDERR_TAIL_CHARS_DEFAULT)

    def test_emit_only_on_nonzero(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertIsNone(ra.emit_child_failure_stderr(
                'scan', {'exit_code': 0, 'stderr_tail': 'all good'},
                env={}))
            self.assertIsNone(ra.emit_child_failure_stderr(
                'scan', None, env={}))
            self.assertIsNone(ra.emit_child_failure_stderr(
                'scan', {'exit_code': 1, 'stderr_tail': '  '}, env={}))
        self.assertEqual(buf.getvalue(), '')
        buf = io.StringIO()
        with redirect_stdout(buf):
            payload = ra.emit_child_failure_stderr(
                'adaptive_paper_morning_fill',
                {'exit_code': 1,
                 'stderr_tail': 'RuntimeError: latch token=%s' % self.SECRET},
                env={})
        line = json.loads(buf.getvalue())
        self.assertEqual(line['event'], 'scheduled_child_failed')
        self.assertEqual(line['job'], 'adaptive_paper_morning_fill')
        self.assertEqual(line['exit_code'], 1)
        self.assertNotIn(self.SECRET, line['stderr_tail'])
        self.assertEqual(payload['stderr_tail'], line['stderr_tail'])


if __name__ == '__main__':
    unittest.main()
