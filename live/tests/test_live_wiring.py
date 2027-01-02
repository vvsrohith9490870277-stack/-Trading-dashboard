"""Tests for the adaptive-live sidecar wiring (offline: no Turso, no NSE, no Track A writes)."""
import io, json, os, subprocess, sys, tempfile, time, unittest, zipfile
from pathlib import Path
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import adaptive_daily as ad, adaptive_engine as ae, adaptive_guard as ag, adaptive_policy as apol
import bhavcopy_backfill as bb

def ist_today():
    # Runner report dirs are keyed by IST session_day; date.today()
    # is the host-local date and disagrees under TZ=UTC between
    # 18:30 and 24:00 UTC (IST already on the next day).
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()

def node_ro(sql):
    js = f"import('{HERE / 'turso_ro.mjs'}').then(m=>{{try{{m.assertReadOnly({json.dumps(sql)});console.log('ALLOWED')}}catch(e){{console.log(e.message)}}}})"
    return subprocess.run(['node', '-e', js], capture_output=True, text=True, cwd=HERE).stdout.strip()

def libsql_available():
    """True only if turso_ro.mjs can resolve @libsql/client from this machine."""
    js = f"import('{HERE / 'turso_ro.mjs'}').then(()=>console.log('OK')).catch(()=>console.log('MISSING'))"
    r = subprocess.run(['node', '-e', js], capture_output=True, text=True, cwd=HERE)
    return r.stdout.strip() == 'OK'

class ReadOnlyClient(unittest.TestCase):
    def test_select_allowed(self):
        if not libsql_available():
            self.skipTest('@libsql/client not resolvable on this machine (run npm ci in the repo root or automation/paper-trading)')
        self.assertEqual(node_ro('SELECT COUNT(*) FROM paper_fills WHERE namespace=?'), 'ALLOWED')
        self.assertEqual(node_ro("WITH x AS (SELECT 1) SELECT * FROM x"), 'ALLOWED')
    def test_writes_refused(self):
        if not libsql_available():
            self.skipTest('@libsql/client not resolvable on this machine (run npm ci in the repo root or automation/paper-trading)')
        for sql in ('DELETE FROM paper_fills', 'INSERT INTO paper_runs VALUES(1)', 'UPDATE paper_positions SET qty=0',
                    'SELECT 1; DROP TABLE paper_fills', 'PRAGMA writable_schema=1', 'ATTACH DATABASE x AS y',
                    'WITH a AS (SELECT 1) DELETE FROM paper_fills', 'REPLACE INTO paper_meta VALUES(1)'):
            self.assertNotEqual(node_ro(sql), 'ALLOWED', sql)
    def test_python_wrapper_refuses_batch(self):
        from ro_client import TursoRO
        with self.assertRaises(PermissionError): TursoRO().batch([('DELETE FROM paper_fills', ())])
    def _run(self, outcomes):
        calls = []
        def run(*a, **k):
            calls.append(1); o = outcomes[len(calls) - 1]
            if o == 'timeout': raise subprocess.TimeoutExpired('node', 1)
            return subprocess.CompletedProcess(a, 0 if o == 'ok' else 2, stdout='[[{"d":1}]]' if o == 'ok' else '', stderr=json.dumps({'code': o}) if o != 'ok' else '')
        return run, calls
    def test_transient_read_failures_are_retried(self):
        from ro_client import TursoRO
        run, calls = self._run(['turso_read_failed', 'timeout', 'ok']); slept = []
        self.assertEqual(TursoRO(run=run, sleep=slept.append).query('SELECT 1'), [{'d': 1}])
        self.assertEqual(len(calls), 3); self.assertEqual(len(slept), 2)
        self.assertEqual(slept, [3.0, 6.0])
    def test_retries_are_bounded_and_guard_refusals_not_retried(self):
        from ro_client import TursoRO
        run, calls = self._run(['turso_read_failed'] * 3)
        with self.assertRaises(RuntimeError): TursoRO(run=run, sleep=lambda s: None).query('SELECT 1')
        self.assertEqual(len(calls), 3)
        run, calls = self._run(['ro_write_refused', 'ok'])
        with self.assertRaises(RuntimeError): TursoRO(run=run, sleep=lambda s: None).query('SELECT 1')
        self.assertEqual(len(calls), 1)
    def test_batch_still_raises_permission_error(self):
        from ro_client import TursoRO
        with self.assertRaises(PermissionError): TursoRO().batch([('DELETE FROM paper_fills', ())])
    def test_broken_pipe_on_final_print_is_not_a_failure(self):
        import adaptive_runner as ar
        class BrokenPipeStdout:
            def write(self, s): raise BrokenPipeError('broken pipe')
            def flush(self): raise BrokenPipeError('broken pipe')
        with tempfile.TemporaryDirectory() as t:
            old_env = os.environ.get('ADAPTIVE_REPORT_DIR')
            os.environ['ADAPTIVE_REPORT_DIR'] = t
            old_out = sys.stdout
            sys.stdout = BrokenPipeStdout()
            try:
                with self.assertRaises(SystemExit) as ctx:
                    ar.main(['status'])
            finally:
                sys.stdout = old_out
                if old_env is None: os.environ.pop('ADAPTIVE_REPORT_DIR', None)
                else: os.environ['ADAPTIVE_REPORT_DIR'] = old_env
            self.assertEqual(ctx.exception.code, 0)
            today = ist_today()
            self.assertTrue((Path(t) / today / 'runner-status.json').exists())

class Candidates(unittest.TestCase):
    def test_parameter_only_and_capped(self):
        for s in ae.BASELINE_PARAMS:
            cands = ad.candidate_params(s)
            self.assertTrue(1 <= len(cands) <= apol.POLICY['max_track_b_challengers'])
            for p in cands:
                self.assertEqual(set(p), set(ae.BASELINE_PARAMS[s]))
                self.assertEqual(sum(p[k] != ae.BASELINE_PARAMS[s][k] for k in p), 1)
                self.assertNotEqual(p, ae.BASELINE_PARAMS[s])

class Isolation(unittest.TestCase):
    def test_namespace_not_protected(self):
        self.assertNotIn(ad.NS, ad.CFG['protected_namespaces'])
    def test_protected_namespace_refused(self):
        old = ad.NS
        try:
            ad.NS = 'paper_v1'
            with self.assertRaises(RuntimeError): ad.open_adaptive_db()
        finally:
            ad.NS = old
    def test_adaptive_db_has_no_track_a_tables(self):
        with tempfile.TemporaryDirectory() as t:
            old = ad.CFG['adaptive_db']; ad.CFG['adaptive_db'] = str(Path(t) / 'a.sqlite')
            try:
                db = ad.open_adaptive_db()
                names = {r['name'] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                ad.CFG['adaptive_db'] = old
        self.assertFalse([n for n in names if n.startswith('paper_') or n.startswith('support_')])
        self.assertIn('adaptive_spawns', names)
    def test_no_forbidden_imports_in_library(self):
        self.assertEqual(ag.forbidden_import_violations()['violations'], [])
    def test_daily_step_imports_no_db_client_or_broker(self):
        src = (HERE / 'adaptive_daily.py').read_text()
        for bad in ('ro_client', 'libsql', 'fyers', 'requests', 'import engine', 'subprocess'):
            self.assertNotIn(bad, src)
    def test_scrubbed_env_has_no_credentials(self):
        env = ag.scrubbed_env({'PATH': '/bin', 'TURSO_AUTH_TOKEN': 'x', 'FYERS_ACCESS_TOKEN': 'y', 'HOME': '/h'})
        self.assertEqual(ag.credential_like_keys(env), []); self.assertEqual(env['TZ'], 'Asia/Kolkata')
    def test_live_runtime_paths_never_written(self):
        for f in ('adaptive_daily.py', 'adaptive_runner.py', 'support_runner.py', 'bhavcopy_backfill.py', 'market_snapshot.py', 'snapshot.py'):
            src = (HERE / f).read_text()
            self.assertNotIn("'/workspace/paper-trading/", src.replace("'/workspace/paper-trading'", ''), f)

class Backfill(unittest.TestCase):
    def _zip(self, rows):
        hdr = ['TradDt', 'FinInstrmTp', 'TckrSymb', 'SctySrs', 'ISIN', 'OpnPric', 'HghPric', 'LwPric', 'ClsPric', 'TtlTradgVol', 'TtlTrfVal']
        s = io.StringIO(); s.write(','.join(hdr) + '\n')
        for r in rows: s.write(','.join(r) + '\n')
        b = io.BytesIO()
        with zipfile.ZipFile(b, 'w') as z: z.writestr('BhavCopy.csv', s.getvalue())
        return b.getvalue()
    def test_parse_keeps_stock_series_with_priority(self):
        z = self._zip([['2026-11-11', 'STK', 'AAA', 'EQ', 'IN1', '1', '2', '1', '2', '10', '20'],
                       ['2026-11-11', 'STK', 'AAA', 'BL', 'IN1', '1', '2', '1', '2', '10', '20'],
                       ['2026-11-11', 'STK', 'BBB', 'BE', 'IN2', '1', '2', '1', '2', '10', '20'],
                       ['2026-11-11', 'IDX', 'NIFTY', 'EQ', '', '1', '2', '1', '2', '10', '20']])
        rows, raw = bb.parse_udiff(z, '2026-11-11')
        self.assertEqual(raw, 4)
        self.assertEqual(sorted((r['TckrSymb'], r['SctySrs']) for r in rows), [('AAA', 'EQ'), ('BBB', 'BE')])
    def test_date_mismatch_fails_closed(self):
        z = self._zip([['2026-11-12', 'STK', 'AAA', 'EQ', 'IN1', '1', '2', '1', '2', '10', '20']])
        with self.assertRaises(ValueError): bb.parse_udiff(z, '2026-11-11')
    def test_gate_closed_before_wed_eod(self):
        with tempfile.TemporaryDirectory() as t:
            # no reconciled EOD artifact >= not_before_session in a clean state dir -> refused
            old = bb.HERE; bb.HERE = Path(t) / 'live'; (Path(t) / 'state').mkdir()
            try:
                with self.assertRaises(RuntimeError): bb.gate_open(['2026-11-11'])
            finally:
                bb.HERE = old

    def test_compare_hyphenated_and_be_keys_match_ohlcv(self):
        # The six 2026-11-06 Turso daily_ohlcv symbols that previously missed the bhavcopy map.
        rows = [
            {'TckrSymb': 'BAJAJ-AUTO', 'SctySrs': 'EQ', 'OpnPric': '1', 'ClsPric': '1'},
            {'TckrSymb': 'NAM-INDIA', 'SctySrs': 'EQ', 'OpnPric': '2', 'ClsPric': '2'},
            {'TckrSymb': 'HFCL', 'SctySrs': 'BE', 'OpnPric': '3', 'ClsPric': '3'},
            {'TckrSymb': 'RELINFRA', 'SctySrs': 'BE', 'OpnPric': '4', 'ClsPric': '4'},
            {'TckrSymb': 'STLTECH', 'SctySrs': 'BE', 'OpnPric': '5', 'ClsPric': '5'},
            {'TckrSymb': 'TVSHLTD', 'SctySrs': 'BE', 'OpnPric': '6', 'ClsPric': '6'},
        ]
        ohlcv = {
            'BAJAJ-AUTO-EQ': {'open': 1, 'close': 1},
            'NAM-INDIA-EQ': {'open': 2, 'close': 2},
            'HFCL-BE': {'open': 3, 'close': 3},
            'RELINFRA-BE': {'open': 4, 'close': 4},
            'STLTECH-BE': {'open': 5, 'close': 5},
            'TVSHLTD-BE': {'open': 6, 'close': 6},
        }
        cmp = bb.compare_to_ohlcv(rows, '2026-11-06', ohlcv)
        self.assertEqual(cmp['compared'], 6)
        self.assertEqual(cmp['open_match'], 6)
        self.assertEqual(cmp['close_match'], 6)
        self.assertEqual(cmp['missing_in_bhav'], 0)
        self.assertEqual(cmp['missing_in_ohlcv'], 0)
        self.assertEqual(cmp['mismatches'], [])


class PortableSidecar(unittest.TestCase):
    """Task 1: no /workspace assumptions. Import must not crash when the Track A root is missing;
    TRACK_A_ROOT / ADAPTIVE_REPORT_DIR env overrides must be honoured; defaults unchanged."""
    def _run_py(self, code, env_extra=None, cwd=None):
        env = dict(os.environ)
        env.pop('TRACK_A_ROOT', None); env.pop('ADAPTIVE_REPORT_DIR', None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                              cwd=cwd or HERE, env=env)

    def test_import_with_fake_track_a_root(self):
        with tempfile.TemporaryDirectory() as t:
            Path(t, 'config.json').write_text(json.dumps({'namespace': 'paper_v1'}))
            r = self._run_py("import adaptive_runner as ar; print(ar.get_track_a_namespace())",
                             env_extra={'TRACK_A_ROOT': t})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), 'paper_v1')

    def test_import_with_missing_track_a_root_and_preflight_error(self):
        missing = '/nonexistent-track-a-root-xyz'
        r = self._run_py("import adaptive_runner as ar; print('imported', ar.TRACK_A)",
                         env_extra={'TRACK_A_ROOT': missing})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('imported', r.stdout)
        r = self._run_py("import adaptive_runner as ar; ar.preflight()",
                         env_extra={'TRACK_A_ROOT': missing})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('track_a_root_not_found', r.stderr)

    def test_report_dir_env_override_and_default(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / 'reports'
            r = self._run_py(
                "import adaptive_runner as ar; print(ar.report_dir())",
                env_extra={'ADAPTIVE_REPORT_DIR': str(out)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), str(out))
            r = self._run_py("import adaptive_runner as ar; print(ar.report_dir())")
            self.assertEqual(r.stdout.strip(), '/workspace/reports/adaptive')
            # A real `status` run honours the override (writes runner-status.json under it).
            r = self._run_py("import adaptive_runner as ar; ar.main(['status'])",
                             env_extra={'ADAPTIVE_REPORT_DIR': str(out)})
            self.assertEqual(r.returncode, 0, r.stderr)
            today = ist_today()
            self.assertTrue((out / today / 'runner-status.json').exists())

    def test_adaptive_daily_report_dir_default_uses_env(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / 'reports'
            r = self._run_py(
                "import adaptive_daily as ad; print(ad.report_dir_default())",
                env_extra={'ADAPTIVE_REPORT_DIR': str(out)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), str(out))


class StructuredFailureReports(unittest.TestCase):
    """Task 3: any phase failure writes runner-<phase>-FAILED.json with a short
    error_code and a non-secret detail; a clean run writes no FAILED file."""
    def _track_a_root(self, t, alter=False):
        root = Path(t) / 'track-a'
        root.mkdir()
        lib = HERE.parent / 'automation' / 'paper-trading'
        (root / 'config.json').write_text((lib / 'config.json').read_text())
        for name in ('capital_policy.json', 'charge_policy.json', 'charge_rates.json'):
            (root / name).write_text((lib / name).read_text())
        if alter:
            p = root / 'capital_policy.json'
            data = json.loads(p.read_text()); data['master_capital_inr'] = int(data['master_capital_inr']) + 1
            p.write_text(json.dumps(data))
        return root

    def _run_main(self, args, env_extra):
        env = dict(os.environ)
        env.pop('TRACK_A_ROOT', None); env.pop('ADAPTIVE_REPORT_DIR', None)
        env.update(env_extra)
        return subprocess.run([sys.executable, str(HERE / 'adaptive_runner.py')] + args,
                              capture_output=True, text=True, cwd=HERE, env=env)

    def test_preflight_frozen_mismatch_writes_failed_report(self):
        with tempfile.TemporaryDirectory() as t:
            root = self._track_a_root(t, alter=True)
            reports = Path(t) / 'reports'
            secret = 's3cr3t-marker-xyz-123'
            r = self._run_main(['preflight'], {'TRACK_A_ROOT': str(root),
                                               'ADAPTIVE_REPORT_DIR': str(reports),
                                               'ADAPTIVE_TEST_SECRET': secret})
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            today = ist_today()
            failed = reports / today / 'runner-preflight-FAILED.json'
            self.assertTrue(failed.exists(), r.stdout + r.stderr)
            rep = json.loads(failed.read_text())
            self.assertEqual(rep['phase'], 'preflight')
            self.assertEqual(rep['status'], 'FAILED')
            self.assertEqual(rep['error_code'], 'frozen_file_hash_mismatch')
            self.assertFalse(rep['ok'])
            self.assertIn('capital_policy.json', rep['detail'])
            self.assertIn('installed', rep['detail'])
            self.assertIn('expected=', rep['detail'])
            self.assertIn('actual=', rep['detail'])
            self.assertNotIn(secret, failed.read_text())
            self.assertNotIn('traceback', failed.read_text().lower())

    def test_clean_status_run_writes_normal_report_and_no_failed(self):
        with tempfile.TemporaryDirectory() as t:
            reports = Path(t) / 'reports'
            r = self._run_main(['status'], {'ADAPTIVE_REPORT_DIR': str(reports)})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            today = ist_today()
            self.assertTrue((reports / today / 'runner-status.json').exists())
            self.assertFalse((reports / today / 'runner-status-FAILED.json').exists())


class MarketHoursAndLockRefusal(unittest.TestCase):
    """R5: a market-hours refusal and a held sidecar lock must write
    runner-eod-FAILED.json and exit 1 — never raise uncaught with no report."""
    def _run_eod_main(self, reports):
        import adaptive_runner as ar
        old_env = os.environ.get('ADAPTIVE_REPORT_DIR')
        os.environ['ADAPTIVE_REPORT_DIR'] = str(reports)
        try:
            with self.assertRaises(SystemExit) as ctx:
                ar.main(['eod', '--session', '2026-11-11', '--no-wait'])
        finally:
            if old_env is None:
                os.environ.pop('ADAPTIVE_REPORT_DIR', None)
            else:
                os.environ['ADAPTIVE_REPORT_DIR'] = old_env
        return ctx.exception.code

    def test_market_hours_refusal_writes_failed_report(self):
        import adaptive_runner as ar
        with tempfile.TemporaryDirectory() as t:
            reports = Path(t) / 'reports'
            old = ar.in_market_quiet_window
            ar.in_market_quiet_window = lambda now=None: True
            try:
                code = self._run_eod_main(reports)
            finally:
                ar.in_market_quiet_window = old
            self.assertEqual(code, 1)
            failed = reports / '2026-11-11' / 'runner-eod-FAILED.json'
            self.assertTrue(failed.exists())
            rep = json.loads(failed.read_text())
            self.assertEqual(rep['status'], 'FAILED')
            self.assertEqual(rep['error_code'], 'adaptive_eod_refused_in_market_hours_0900_1535_IST')
            self.assertFalse(rep['ok'])

    def test_lock_held_writes_failed_report(self):
        import adaptive_runner as ar
        import fcntl
        with tempfile.TemporaryDirectory() as t:
            reports = Path(t) / 'reports'
            old = ar.in_market_quiet_window
            ar.in_market_quiet_window = lambda now=None: False
            lock_existed = ar.LOCK_PATH.exists()
            try:
                ar.LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(ar.LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o644)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    code = self._run_eod_main(reports)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
            finally:
                ar.in_market_quiet_window = old
                if not lock_existed:
                    ar.LOCK_PATH.unlink(missing_ok=True)
            self.assertEqual(code, 1)
            failed = reports / '2026-11-11' / 'runner-eod-FAILED.json'
            self.assertTrue(failed.exists())
            rep = json.loads(failed.read_text())
            self.assertEqual(rep['status'], 'FAILED')
            self.assertEqual(rep['error_code'], 'adaptive_sidecar_already_running')
            self.assertFalse(rep['ok'])


def _newest_mtime_under(root):
    """Newest mtime of any file under root, or None if root has no files
    (or does not exist). T1: read-only snapshot of /workspace state."""
    newest = None
    try:
        for p in Path(root).rglob('*'):
            try:
                if p.is_file():
                    m = p.stat().st_mtime
                    if newest is None or m > newest:
                        newest = m
            except OSError:
                pass
    except OSError:
        pass
    return newest


def _safe_mtime(path):
    """mtime of path, or None if it cannot be statted (absent, or gone
    between the exists() check and the stat — the snapshot must not crash
    the test over external state)."""
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def _non_regime_calls(calls):
    # Cleanup W52: once Junior J1 merges, live/regime_daily.py exists and
    # eod() spawns it as an extra child. These tests assert on the
    # daily/shadow children only, so regime calls are filtered out;
    # the assertions then hold with or without regime_daily.py present.
    return [c for c in calls if 'regime_daily.py' not in c[1]]


class EodReportDirPassthrough(unittest.TestCase):
    """R6: eod() must launch adaptive_daily.py with --report-dir <override>,
    so the child writes to ADAPTIVE_REPORT_DIR, not to /workspace."""
    def test_daily_child_gets_report_dir_override(self):
        import adaptive_runner as ar
        import types
        from unittest import mock
        day = '2026-11-11'
        # T1: machine-independent — a real 11 Nov report may already exist
        # (Grok's box has one), so asserting the dir "does not exist" fails
        # although the code is right. Snapshot the /workspace state first
        # and assert it is unchanged at the end; nothing is created or
        # deleted under /workspace by this test.
        ws_root = Path('/workspace/reports/adaptive')
        ws_day = ws_root / day
        started = time.time()
        before_exists = ws_day.exists()
        before_mtime = _safe_mtime(ws_day) if before_exists else None
        before_newest = _newest_mtime_under(ws_root)
        with tempfile.TemporaryDirectory() as t:
            reports = Path(t) / 'reports'
            state = Path(t) / 'state'
            old_state, old_env = ar.STATE, os.environ.get('ADAPTIVE_REPORT_DIR')
            os.environ['ADAPTIVE_REPORT_DIR'] = str(reports)
            ar.STATE = state
            stub = types.ModuleType('market_snapshot')
            stub.refresh = lambda ro: {'stubbed': True}
            old_ms = sys.modules.get('market_snapshot')
            sys.modules['market_snapshot'] = stub
            old_runnable = ar.ag.assert_runnable
            ar.ag.assert_runnable = lambda **kw: True
            old_counts = ar.protected_counts
            ar.protected_counts = lambda ro: {}
            old_ns = ar.get_track_a_namespace
            ar.get_track_a_namespace = lambda: 'paper_v1'
            calls = []
            def fake_run(argv, **kw):
                calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, stdout='{"session_day": "%s"}\n' % day, stderr='')
            class FakeRO:
                def query(self, sql, args=()):
                    if 'paper_eod' in sql:
                        return [{'report_json': json.dumps({'ledger_reconciled': True})}]
                    return []
                def many(self, qs):
                    return [[{'n': 0}] for _ in qs]
            try:
                with mock.patch('subprocess.run', side_effect=fake_run):
                    out = ar.eod(day, no_wait=True, ro=FakeRO())
            finally:
                ar.STATE = old_state
                ar.ag.assert_runnable = old_runnable
                ar.protected_counts = old_counts
                ar.get_track_a_namespace = old_ns
                if old_ms is None:
                    sys.modules.pop('market_snapshot', None)
                else:
                    sys.modules['market_snapshot'] = old_ms
                if old_env is None:
                    os.environ.pop('ADAPTIVE_REPORT_DIR', None)
                else:
                    os.environ['ADAPTIVE_REPORT_DIR'] = old_env
            self.assertEqual(out['status'], 'OK')
            calls = _non_regime_calls(calls)
            self.assertEqual(len(calls), 1)
            argv = calls[0]
            self.assertIn('--report-dir', argv)
            self.assertEqual(argv[argv.index('--report-dir') + 1], str(reports))
            # T1: the /workspace state must be exactly as before the run —
            # and no file under it may be newer than the test start.
            self.assertEqual(ws_day.exists(), before_exists,
                             '/workspace report dir must be unchanged by the run')
            if before_exists:
                self.assertEqual(_safe_mtime(ws_day), before_mtime)
            self.assertEqual(_newest_mtime_under(ws_root), before_newest,
                             'no file under /workspace/reports/adaptive may be written')
            after_newest = _newest_mtime_under(ws_root)
            self.assertTrue(after_newest is None or after_newest <= started,
                            'no file under /workspace/reports/adaptive may be newer than the test start')


class ShadowStepInEod(unittest.TestCase):
    """The eod phase runs the registry-candidate shadow step (with the Turso
    mirror) only after a SIMULATED daily step; a shadow failure is recorded
    but never flips the eod status."""

    def _run_eod(self, daily_report, shadow=None):
        import adaptive_runner as ar
        import types
        from unittest import mock
        day = '2026-11-11'
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            if 'adaptive_daily.py' in argv[1]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(daily_report) + '\n', stderr='')
            if 'regime_daily.py' in argv[1]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'regime': 'bull', 'regime_raw': 'bull'}) + '\n', stderr='')
            if 'candidate_shadow.py' in argv[1]:
                if shadow is None:
                    raise AssertionError('shadow step must not run')
                return subprocess.CompletedProcess(argv, shadow.get('returncode', 0),
                                                  stdout=shadow.get('stdout', ''),
                                                  stderr=shadow.get('stderr', ''))
            raise AssertionError('unexpected subprocess: %r' % (argv,))

        class FakeRO:
            def query(self, sql, args=()):
                if 'paper_eod' in sql:
                    return [{'report_json': json.dumps({'ledger_reconciled': True})}]
                return []
            def many(self, qs):
                return [[{'n': 0}] for _ in qs]

        with tempfile.TemporaryDirectory() as t:
            reports = Path(t) / 'reports'
            state = Path(t) / 'state'
            old_state, old_env = ar.STATE, os.environ.get('ADAPTIVE_REPORT_DIR')
            os.environ['ADAPTIVE_REPORT_DIR'] = str(reports)
            ar.STATE = state
            stub = types.ModuleType('market_snapshot')
            stub.refresh = lambda ro: {'stubbed': True}
            old_ms = sys.modules.get('market_snapshot')
            sys.modules['market_snapshot'] = stub
            old_runnable = ar.ag.assert_runnable
            ar.ag.assert_runnable = lambda **kw: True
            old_counts = ar.protected_counts
            ar.protected_counts = lambda ro: {}
            old_ns = ar.get_track_a_namespace
            ar.get_track_a_namespace = lambda: 'paper_v1'
            try:
                with mock.patch('subprocess.run', side_effect=fake_run):
                    out = ar.eod(day, no_wait=True, ro=FakeRO())
            finally:
                ar.STATE = old_state
                ar.ag.assert_runnable = old_runnable
                ar.protected_counts = old_counts
                ar.get_track_a_namespace = old_ns
                if old_ms is None:
                    sys.modules.pop('market_snapshot', None)
                else:
                    sys.modules['market_snapshot'] = old_ms
                if old_env is None:
                    os.environ.pop('ADAPTIVE_REPORT_DIR', None)
                else:
                    os.environ['ADAPTIVE_REPORT_DIR'] = old_env
        return out, calls

    def test_shadow_runs_after_simulated_daily(self):
        shadow_summary = {'session_day': '2026-11-11', 'namespace': 'adaptive_v1', 'mode': 'shadow',
                          'turso_mirrored': True, 'results': {'102': {'status': 'SHADOW_SIMULATED'}}}
        out, calls = self._run_eod({'session_day': '2026-11-11', 'simulation_status': 'SIMULATED'},
                                   shadow={'stdout': json.dumps(shadow_summary) + '\n'})
        self.assertEqual(out['status'], 'OK')
        calls = _non_regime_calls(calls)
        self.assertEqual(len(calls), 3)  # daily + shadow 101-109 + pack 201-208
        shadow_argv = calls[1]
        self.assertIn('candidate_shadow.py', shadow_argv[1])
        self.assertIn('--turso', shadow_argv)
        self.assertIn('--market-sqlite', shadow_argv)
        self.assertIn('--session', shadow_argv)
        self.assertEqual(shadow_argv[shadow_argv.index('--session') + 1], '2026-11-11')
        self.assertTrue(shadow_argv[shadow_argv.index('--db') + 1].endswith('adaptive.sqlite'))
        self.assertEqual(out['shadow']['status'], 'OK')
        self.assertEqual(out['simulation_status'], 'SIMULATED')
        self.assertTrue(out['shadow']['turso_mirrored'])
        self.assertEqual(out['shadow']['strategies'], {'102': 'SHADOW_SIMULATED'})

    def test_shadow_skipped_when_daily_blocked(self):
        out, calls = self._run_eod({'session_day': '2026-11-11', 'simulation_status': 'BLOCKED_STALE_INPUT'},
                                   shadow=None)
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(len(_non_regime_calls(calls)), 1)
        self.assertEqual(out['shadow']['status'], 'SKIPPED')
        self.assertEqual(out['shadow']['reason'], 'daily_not_simulated')
        # JM-8: hoisted top-level so the supervisor tail parse sees it.
        self.assertEqual(out['simulation_status'], 'BLOCKED_STALE_INPUT')

    def test_shadow_failure_flips_eod_status_to_failed(self):
        # WP-A: a failed shadow step is a failed job, not ok.
        out, calls = self._run_eod({'session_day': '2026-11-11', 'simulation_status': 'SIMULATED'},
                                   shadow={'returncode': 1, 'stdout': '', 'stderr': 'boom\nline2\n'})
        self.assertEqual(out['status'], 'FAILED')
        self.assertEqual(len(_non_regime_calls(calls)), 3)
        self.assertEqual(out['shadow']['status'], 'FAILED')
        self.assertEqual(out['shadow']['exit_code'], 1)
        self.assertIn('boom', ' '.join(out['shadow']['stderr_tail']))

    def test_shadow_child_env_has_no_credentials(self):
        import adaptive_runner as ar
        old = {k: os.environ.get(k) for k in ('TURSO_AUTH_TOKEN', 'FYERS_ACCESS_TOKEN', 'PAPER_ENV_FILE')}
        os.environ['TURSO_AUTH_TOKEN'] = 'x'
        os.environ['FYERS_ACCESS_TOKEN'] = 'y'
        os.environ['PAPER_ENV_FILE'] = '/tmp/env-file'
        try:
            env = ar.shadow_child_env()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(ag.credential_like_keys(env), [])
        self.assertEqual(env['TZ'], 'Asia/Kolkata')
        # Only a file PATH crosses into the child (db.mjs reads the secrets
        # from that file itself); no credential value does.
        self.assertEqual(env.get('PAPER_ENV_FILE'), '/tmp/env-file')


class BackfillRetryPassthrough(unittest.TestCase):
    """R9: run_adaptive.sh backfill can pass --retry-missing through the runner."""
    def test_parser_accepts_retry_missing(self):
        import adaptive_runner as ar
        a = ar.build_parser().parse_args(['backfill', '--from', '2026-07-23', '--to', '2026-07-24',
                                          '--retry-missing'])
        self.assertTrue(a.retry_missing)

    def test_backfill_passes_retry_missing_to_child(self):
        import adaptive_runner as ar
        from unittest import mock
        calls = []
        def fake_run(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout='{"days_requested": 0}\n', stderr='')
        with mock.patch('subprocess.run', side_effect=fake_run):
            out = ar.backfill('2026-07-23', '2026-07-24', retry_missing=True)
        self.assertEqual(len(calls), 1)
        self.assertIn('--retry-missing', calls[0])
        self.assertEqual(out['status'], 'OK')
        with mock.patch('subprocess.run', side_effect=fake_run):
            calls.clear()
            ar.backfill('2026-07-23', '2026-07-24')
        self.assertNotIn('--retry-missing', calls[0])


class RegimeHookInEod(unittest.TestCase):
    """WP-52.4 (S3): eod() calls live/regime_daily.py (contract C1 CLI)
    right after market_snapshot.refresh, fail-soft and reported. A
    missing module (Junior Muse WP-52.6a not merged yet) reports
    {"regime": "pending WP-52.6a"} and never fails the job.
    simulation_status stays the LAST key of the final JSON."""

    def _run_eod(self, regime_script=None, daily_status='BLOCKED_STALE_INPUT'):
        import adaptive_runner as ar
        import types
        from unittest import mock
        day = '2026-11-11'
        order = []
        with tempfile.TemporaryDirectory() as t:
            reports = Path(t) / 'reports'
            state = Path(t) / 'state'
            order_file = Path(t) / 'order.txt'
            regime_path = Path(t) / 'regime_daily.py'
            if regime_script is not None:
                regime_path.write_text(
                    regime_script.replace('__ORDER_FILE__', str(order_file)))
            old_state, old_env = ar.STATE, os.environ.get('ADAPTIVE_REPORT_DIR')
            os.environ['ADAPTIVE_REPORT_DIR'] = str(reports)
            ar.STATE = state
            stub = types.ModuleType('market_snapshot')
            def fake_refresh(ro):
                with open(order_file, 'a') as fh:
                    fh.write('snapshot\n')
                return {'stubbed': True}
            stub.refresh = fake_refresh
            old_ms = sys.modules.get('market_snapshot')
            sys.modules['market_snapshot'] = stub
            old_runnable = ar.ag.assert_runnable
            ar.ag.assert_runnable = lambda **kw: True
            old_counts = ar.protected_counts
            ar.protected_counts = lambda ro: {}
            old_ns = ar.get_track_a_namespace
            ar.get_track_a_namespace = lambda: 'paper_v1'
            old_regime_path = getattr(ar, 'REGIME_DAILY_PATH', None)
            ar.REGIME_DAILY_PATH = regime_path
            calls = []
            real_run = subprocess.run
            def fake_run(argv, **kw):
                calls.append(list(argv))
                if 'adaptive_daily.py' in argv[1]:
                    return subprocess.CompletedProcess(
                        argv, 0,
                        stdout=json.dumps({'session_day': day,
                                           'simulation_status': daily_status}) + '\n',
                        stderr='')
                return real_run(argv, **kw)
            class FakeRO:
                def query(self, sql, args=()):
                    if 'paper_eod' in sql:
                        return [{'report_json': json.dumps({'ledger_reconciled': True})}]
                    return []
                def many(self, qs):
                    return [[{'n': 0}] for _ in qs]
            try:
                with mock.patch('subprocess.run', side_effect=fake_run):
                    out = ar.eod(day, no_wait=True, ro=FakeRO())
            finally:
                ar.STATE = old_state
                ar.ag.assert_runnable = old_runnable
                ar.protected_counts = old_counts
                ar.get_track_a_namespace = old_ns
                if old_regime_path is None:
                    if hasattr(ar, 'REGIME_DAILY_PATH'):
                        del ar.REGIME_DAILY_PATH
                else:
                    ar.REGIME_DAILY_PATH = old_regime_path
                if old_ms is None:
                    sys.modules.pop('market_snapshot', None)
                else:
                    sys.modules['market_snapshot'] = old_ms
                if old_env is None:
                    os.environ.pop('ADAPTIVE_REPORT_DIR', None)
                else:
                    os.environ['ADAPTIVE_REPORT_DIR'] = old_env
            if order_file.exists():
                order = order_file.read_text().split()
        return out, calls, order

    def test_regime_hook_runs_after_snapshot_and_is_reported(self):
        script = (
            "import json, sys\n"
            "open('__ORDER_FILE__', 'a').write('regime\\n')\n"
            "open('__ORDER_FILE__' + '.argv', 'w').write(json.dumps(sys.argv))\n"
            "print(json.dumps({'status': 'ok', 'trade_date': '2026-11-11',"
            " 'regime_raw': 'bull', 'regime': 'bull', 'inputs': {},"
            " 'policy_version': 'fake-1'}))\n")
        out, calls, order = self._run_eod(regime_script=script)
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(order, ['snapshot', 'regime'])
        self.assertEqual(out['regime']['status'], 'ok')
        self.assertEqual(out['regime']['regime'], 'bull')
        regime_calls = [c for c in calls if 'regime_daily.py' in c[1]]
        self.assertEqual(len(regime_calls), 1)
        argv = regime_calls[0]
        self.assertIn('--market-sqlite', argv)
        self.assertTrue(argv[argv.index('--market-sqlite') + 1]
                        .endswith('market.sqlite'))
        self.assertEqual(argv[argv.index('--date') + 1], '2026-11-11')
        self.assertEqual(list(out)[-1], 'simulation_status')

    def test_regime_hook_failure_never_fails_job(self):
        script = ("import sys\n"
                  "print('boom-regime', file=sys.stderr)\n"
                  "sys.exit(3)\n")
        out, calls, order = self._run_eod(regime_script=script)
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(out['regime']['status'], 'failed')
        self.assertEqual(out['regime']['exit_code'], 3)
        self.assertIn('boom-regime', ' '.join(out['regime']['stderr_tail']))
        self.assertEqual(list(out)[-1], 'simulation_status')

    def test_regime_hook_missing_reports_pending(self):
        out, calls, order = self._run_eod(regime_script=None)
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(out['regime'], {'regime': 'pending WP-52.6a'})
        self.assertEqual([c for c in calls if 'regime_daily.py' in c[1]], [])
        self.assertEqual(list(out)[-1], 'simulation_status')

    def test_main_final_json_simulation_status_last(self):
        import adaptive_runner as ar
        from unittest import mock
        import contextlib
        with tempfile.TemporaryDirectory() as t:
            old_env = os.environ.get('ADAPTIVE_REPORT_DIR')
            os.environ['ADAPTIVE_REPORT_DIR'] = t
            buf = io.StringIO()
            try:
                with mock.patch.object(ar, 'assert_not_market_hours',
                                       lambda phase: None), \
                     mock.patch.object(ar, 'acquire_run_lock',
                                       lambda: None), \
                     mock.patch.object(
                         ar, 'eod_catch_up',
                         lambda *a, **k: {'phase': 'eod', 'status': 'OK',
                                          'simulation_status': 'BLOCKED_X'}), \
                     contextlib.redirect_stdout(buf):
                    with self.assertRaises(SystemExit) as ctx:
                        ar.main(['eod', '--catch-up', '--from', '2026-11-11',
                                 '--session', '2026-11-11'])
            finally:
                if old_env is None:
                    os.environ.pop('ADAPTIVE_REPORT_DIR', None)
                else:
                    os.environ['ADAPTIVE_REPORT_DIR'] = old_env
            self.assertEqual(ctx.exception.code, 0)
            out = json.loads(buf.getvalue())
            self.assertIn('timings_seconds', out)
            self.assertEqual(list(out)[-1], 'simulation_status')
            self.assertEqual(out['simulation_status'], 'BLOCKED_X')


class MarketSnapshotColdStart(unittest.TestCase):
    """WP-52.4 (S3): market_snapshot.refresh reports a cold-start
    counter (cumulative in the local snapshot DB) so evening read
    waste from cold containers is measurable."""

    DDL = {
        'daily_ohlcv': 'CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT,'
                       ' open REAL, high REAL, low REAL, close REAL,'
                       ' volume INTEGER, turnover REAL, source TEXT,'
                       ' loaded_at TEXT)',
        'index_ohlcv': 'CREATE TABLE index_ohlcv(trade_date TEXT)',
        'paper_corporate_actions':
            'CREATE TABLE paper_corporate_actions(ex_date TEXT)',
        'paper_price_bands': 'CREATE TABLE paper_price_bands(trade_date TEXT)',
    }

    def test_cold_start_counter_in_report(self):
        import sqlite3
        import market_snapshot as ms
        class FakeRO:
            def query(self, sql, args=()):
                if 'sqlite_master' in sql:
                    return [{'name': n, 'sql': s}
                            for n, s in MarketSnapshotColdStart.DDL.items()]
                return []
        with tempfile.TemporaryDirectory() as t:
            old_path = ms.DB_PATH
            ms.DB_PATH = Path(t) / 'state' / 'market.sqlite'
            try:
                first = ms.refresh(FakeRO())
                self.assertTrue(first['cold_start'])
                self.assertEqual(first['cold_start_count'], 1)
                # Still empty (nothing copied): cold again, counter grows.
                second = ms.refresh(FakeRO())
                self.assertTrue(second['cold_start'])
                self.assertEqual(second['cold_start_count'], 2)
                # Warm: a local daily row exists.
                conn = sqlite3.connect(ms.DB_PATH)
                conn.execute("INSERT INTO daily_ohlcv(trade_date, symbol)"
                             " VALUES ('2026-12-16', 'TCS')")
                conn.commit(); conn.close()
                third = ms.refresh(FakeRO())
                self.assertFalse(third['cold_start'])
                self.assertEqual(third['cold_start_count'], 2)
            finally:
                ms.DB_PATH = old_path


class RowsReadTelemetry(unittest.TestCase):
    """WP-52.4 (S3): rows-read capture if the libsql client exposes it;
    otherwise documented not-exposed + dashboard-delta method. The
    capture helper must accept rowsRead / rows_read and reject junk."""

    def test_turso_ro_rows_read_helper(self):
        if not libsql_available():
            self.skipTest('@libsql/client not resolvable on this machine')
        js = (f"import('{HERE / 'turso_ro.mjs'}').then(m=>{{"
              "console.log(JSON.stringify(["
              "m.rowsReadOf({rowsRead: 42}),"
              "m.rowsReadOf({rows_read: 7}),"
              "m.rowsReadOf({rows: []}),"
              "m.rowsReadOf(null),"
              "m.rowsReadOf({rowsRead: 'x'}),"
              "m.rowsReadOf({rowsRead: -1})]))})")
        r = subprocess.run(['node', '-e', js], capture_output=True,
                           text=True, cwd=HERE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip()),
                         [42, 7, None, None, None, None])

    def test_rows_read_not_exposed_documented(self):
        for rel in ('turso_ro.mjs',):
            src = (HERE / rel).read_text()
            self.assertIn('not exposed', src, rel)
            self.assertIn('dashboard-delta', src, rel)
        db_src = (HERE.parent / 'automation' / 'paper-trading'
                  / 'db.mjs').read_text()
        self.assertIn('not exposed', db_src)
        self.assertIn('dashboard-delta', db_src)

    def test_db_mjs_telemetry_stderr_opt_in(self):
        # Local-file libsql only; stdout shape unchanged, telemetry on
        # stderr only when TURSO_ROWS_READ_TELEMETRY=1.
        root = HERE.parent / 'automation' / 'paper-trading'
        if not (root / 'node_modules' / '@libsql' / 'client').exists():
            self.skipTest('@libsql/client not installed in '
                          'automation/paper-trading (npm ci)')
        fd, name = tempfile.mkstemp(prefix='test_w52_telemetry_',
                                    suffix='.sqlite',
                                    dir=str(root / 'tests'))
        os.close(fd)
        try:
            env = dict(os.environ, TURSO_ROWS_READ_TELEMETRY='1')
            r = subprocess.run(
                ['node', 'db.mjs'],
                input=json.dumps({'action': 'query',
                                  'sql': 'SELECT 1 AS ok', 'args': [],
                                  'test_database': name}),
                capture_output=True, text=True, cwd=root, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout), [{'ok': 1}])
            telemetry = json.loads(r.stderr.strip().splitlines()[-1])
            self.assertEqual(telemetry['rows_read_source'], 'not_exposed')
            self.assertIsNone(telemetry['rows_read'])
        finally:
            os.unlink(name)


if __name__ == '__main__':
    unittest.main()
