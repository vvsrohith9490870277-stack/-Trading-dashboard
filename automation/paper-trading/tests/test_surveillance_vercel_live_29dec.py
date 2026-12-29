"""Tests for NSE ASM/GSM Vercel live fallback, fail-fast Akamai 403,
evening snapshot fallback, Fyers excluded-symbol handling, safe 403 diagnostics,
and /health surveillance_test reporting (29 Dec 2026).
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine as e
import reference_feeds as rf
import render_health as rh
import render_schedule as rsch
import test_reference_feeds as base

CFG = e.CFG['reference_feeds']
IST = e.IST


class FakeResp:
    def __init__(self, status, body='', headers=None):
        self.status_code = status
        self._body = body
        self.headers = dict(headers or {})

    @property
    def text(self):
        return self._body if isinstance(self._body, str) else json.dumps(self._body)

    def json(self):
        if isinstance(self._body, str):
            raise ValueError('not json')
        return self._body


class FakeSession:
    def __init__(self, script, log, cookies=None):
        self.script = list(script)
        self.log = log
        self.cookies = dict(cookies or {})

    def get(self, url, headers=None, timeout=None):
        self.log.append((url, headers))
        return self.script.pop(0)

    def close(self):
        pass


def _valid_vercel_payload(asm_syms, fetched_at, asm_extra=105, gsm_rows=80, files=None):
    asm = [{'symbol': s.rsplit('-', 1)[0]} for s in asm_syms]
    asm += [{'symbol': f'DUMMYASM{i}'} for i in range(asm_extra)]
    gsm = [{'symbol': f'DUMMYGSM{i}'} for i in range(gsm_rows)]
    if files is None:
        lt_n = min(87, len(asm))
        files = [
            {'name': 'Long_Term_ASM.csv', 'host': 'nsearchives.nseindia.com', 'rows': lt_n, 'sha256': 'a' * 64},
            {'name': 'Short_Term_ASM.csv', 'host': 'nsearchives.nseindia.com', 'rows': max(0, len(asm) - lt_n), 'sha256': 'b' * 64},
            {'name': 'GSM.csv', 'host': 'nsearchives.nseindia.com', 'rows': gsm_rows, 'sha256': 'c' * 64},
        ]
    return {'asm': asm, 'gsm': gsm, 'files': files, 'fetched_at': fetched_at}


def _all_nse_403(url, as_json=True):
    if url == CFG['fyers_symbol_master_url']:
        return base.fixture_fetch(url, as_json)
    raise RuntimeError('http_403')


class ConfigPolicyTests(unittest.TestCase):
    def test_config_reference_feeds_keys(self):
        self.assertEqual(CFG['vercel_surveillance_mode'], 'live')
        self.assertEqual(CFG['max_attempts'], 2)
        self.assertEqual(CFG['archive_max_attempts'], 1)
        self.assertLess(CFG['archive_max_attempts'], CFG['max_attempts'])
        self.assertEqual(CFG['vercel_surveillance_max_age_seconds'], 600)
        self.assertTrue(CFG['evening_snapshot_fallback_enabled'])

    def test_schedule_has_evening_surveillance_snapshot_job(self):
        raw = json.loads((ROOT / 'render_schedule.json').read_text())
        live = {j['name']: j for j in raw['jobs']}
        trial = {j['name']: j for j in raw['modes']['trial']['jobs']}
        self.assertIn('surveillance_snapshot', live)
        self.assertEqual(live['surveillance_snapshot']['time'], '18:45')
        self.assertEqual(live['surveillance_snapshot']['command'], 'surveillance-snapshot')
        self.assertTrue(live['surveillance_snapshot']['enabled'])
        self.assertIn('surveillance_snapshot', trial)
        self.assertFalse(trial['surveillance_snapshot']['enabled'])
        self.assertFalse(e.uses_engine_lock('surveillance-snapshot'))
        # Loadable by render_schedule without error.
        loaded = rsch.load_schedule(mode='live')
        self.assertIn('surveillance_snapshot', [j['name'] for j in loaded['jobs']])


class VercelLiveFallbackTests(base.ReferenceFeedTests):
    def test_official_403_valid_fresh_vercel_clears_and_blocks_16_asm(self):
        universe = e.universe()
        asm_16 = sorted(universe[:16])
        allowed_sym = universe[16]
        now_ist = datetime(2026, 12, 29, 8, 15, 0, tzinfo=IST)
        fetched_at = (now_ist - timedelta(seconds=30)).astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
        payload = _valid_vercel_payload(asm_16, fetched_at=fetched_at, asm_extra=105, gsm_rows=80)

        with patch.object(e, 'now', return_value=now_ist):
            r = rf.refresh(
                e, self.db, '2026-12-29',
                fetch=_all_nse_403,
                surveillance_http2_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                fyers_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                vercel_fetch=lambda u: payload,
            )
            e.record_reference_status(self.db, '2026-12-29', r)

        self.assertEqual(r['sources']['asm']['status'], 'ok')
        self.assertEqual(r['sources']['asm']['via'], 'vercel_egress')
        self.assertEqual(r['sources']['asm']['universe_symbols_flagged'], 16)
        self.assertEqual(r['sources']['gsm']['status'], 'ok')
        self.assertEqual(r['sources']['gsm']['via'], 'vercel_egress')
        self.assertEqual(r['sources']['gsm']['rows_received'], 80)
        self.assertEqual(r['sources']['gsm']['universe_symbols_flagged'], 0)
        self.assertEqual(r['sources']['series']['status'], 'ok')

        e._SURV_CACHE.clear()
        with patch.dict(e.CFG, {'surveillance_fail_closed': True, 'surveillance_fail_closed_in_tests': True}):
            ready = e.surveillance_ready(self.db, '2026-12-29')
        self.assertTrue(ready['ready'])

        # All 16 ASM symbols are blocked in paper_price_bands; other symbols are not.
        for sym in asm_16:
            band = e.band_for(self.db, sym, '2026-12-29')
            self.assertIsNotNone(band)
            self.assertEqual(band['surveillance'], 'ASM')
        other_band = e.band_for(self.db, allowed_sym, '2026-12-29')
        self.assertTrue(other_band is None or other_band.get('surveillance') is None)

    def _run_bad_vercel(self, payload, now_ist):
        with patch.object(e, 'now', return_value=now_ist):
            r = rf.refresh(
                e, self.db, '2026-12-29',
                fetch=_all_nse_403,
                surveillance_http2_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                fyers_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                vercel_fetch=lambda u: payload,
            )
            e.record_reference_status(self.db, '2026-12-29', r)
        self.assertEqual(r['sources']['asm']['status'], 'unavailable')
        self.assertEqual(r['sources']['gsm']['status'], 'unavailable')
        e._SURV_CACHE.clear()
        with patch.dict(e.CFG, {'surveillance_fail_closed': True, 'surveillance_fail_closed_in_tests': True}):
            self.assertFalse(e.surveillance_ready(self.db, '2026-12-29')['ready'])
        return r

    def test_vercel_stale_missing_absent_fetched_at_fails_closed(self):
        now_ist = datetime(2026, 12, 29, 8, 15, 0, tzinfo=IST)
        stale_at = (now_ist - timedelta(seconds=601)).astimezone(timezone.utc).isoformat()
        r_stale = self._run_bad_vercel(_valid_vercel_payload(['INFY-EQ'], fetched_at=stale_at), now_ist)
        self.assertIn('stale', r_stale['vercel_shadow']['error'])

        p_missing = _valid_vercel_payload(['INFY-EQ'], fetched_at='')
        r_miss = self._run_bad_vercel(p_missing, now_ist)
        self.assertIn('missing_fetched_at', r_miss['vercel_shadow']['error'])

        p_absent = _valid_vercel_payload(['INFY-EQ'], fetched_at=now_ist.isoformat())
        del p_absent['fetched_at']
        r_abs = self._run_bad_vercel(p_absent, now_ist)
        self.assertIn('missing_fetched_at', r_abs['vercel_shadow']['error'])

    def test_vercel_missing_file_and_insane_counts_fail_closed(self):
        now_ist = datetime(2026, 12, 29, 8, 15, 0, tzinfo=IST)
        fresh = now_ist.astimezone(timezone.utc).isoformat()

        # Only 2 of 3 files present
        two_files = [
            {'name': 'Long_Term_ASM.csv', 'rows': 87},
            {'name': 'GSM.csv', 'rows': 80},
        ]
        r_files = self._run_bad_vercel(_valid_vercel_payload(['INFY-EQ'], fetched_at=fresh, files=two_files), now_ist)
        self.assertIn('missing_files', r_files['vercel_shadow']['error'])

        # Insane ASM count (too low: 10 < 80)
        r_low_asm = self._run_bad_vercel(_valid_vercel_payload(['INFY-EQ'], fetched_at=fresh, asm_extra=9, gsm_rows=80), now_ist)
        self.assertIn('count_insane', r_low_asm['vercel_shadow']['error'])

        # Insane GSM count (too high: 500 > 150)
        r_hi_gsm = self._run_bad_vercel(_valid_vercel_payload(['INFY-EQ'], fetched_at=fresh, asm_extra=105, gsm_rows=500), now_ist)
        self.assertIn('count_insane', r_hi_gsm['vercel_shadow']['error'])


class EveningSnapshotFallbackTests(base.ReferenceFeedTests):
    def _write_snap(self, key_day, snap_dict):
        self.db.batch([(
            'INSERT INTO paper_meta(namespace,key,value) VALUES(?,?,?) '
            'ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value',
            (e.NS, rf.SURVEILLANCE_NEXT_SESSION_KEY + key_day, json.dumps(snap_dict)),
        )])

    def test_evening_capture_writes_one_row_and_clears_next_session(self):
        # Mon 2026-12-28 18:45 IST -> next trading day is Tue 2026-12-29
        mon_eve = datetime(2026, 12, 28, 18, 45, 0, tzinfo=IST)
        fresh = mon_eve.astimezone(timezone.utc).isoformat()
        payload = _valid_vercel_payload(['INFY-EQ', 'TCS-EQ'], fetched_at=fresh, asm_extra=105, gsm_rows=80)

        with patch.object(e, 'now', return_value=mon_eve):
            cap = rf.capture_evening_snapshot(
                e, self.db,
                fetch=_all_nse_403,
                surveillance_http2_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                fyers_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                vercel_fetch=lambda u: payload,
            )
        self.assertTrue(cap['evening_snapshot']['written'])
        self.assertEqual(cap['evening_snapshot']['valid_for_trade_day'], '2026-12-29')
        rows = self.db.query(
            "SELECT key, value FROM paper_meta WHERE namespace=? AND key LIKE ?",
            (e.NS, rf.SURVEILLANCE_NEXT_SESSION_KEY + '%'),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['key'], 'surveillance_next_session:2026-12-29')

        # Tue 2026-12-29 08:15 IST: both official NSE and Vercel fail -> evening snapshot clears!
        tue_morn = datetime(2026, 12, 29, 8, 15, 0, tzinfo=IST)
        with patch.object(e, 'now', return_value=tue_morn):
            r = rf.refresh(
                e, self.db, '2026-12-29',
                fetch=_all_nse_403,
                surveillance_http2_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                fyers_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                vercel_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_502')),
            )
            e.record_reference_status(self.db, '2026-12-29', r)

        self.assertEqual(r['sources']['asm']['status'], 'ok')
        self.assertEqual(r['sources']['asm']['via'], 'evening_snapshot')
        self.assertEqual(r['sources']['gsm']['status'], 'ok')
        self.assertEqual(r['sources']['gsm']['via'], 'evening_snapshot')
        self.assertEqual(r['sources']['asm']['flagged_symbols'], ['INFY-EQ', 'TCS-EQ'])
        e._SURV_CACHE.clear()
        with patch.dict(e.CFG, {'surveillance_fail_closed': True, 'surveillance_fail_closed_in_tests': True}):
            self.assertTrue(e.surveillance_ready(self.db, '2026-12-29')['ready'])

    def _expect_snapshot_rejected(self, snap_dict, expected_reason_sub, key_day='2026-12-29'):
        self._write_snap(key_day, snap_dict)
        tue_morn = datetime(2026, 12, 29, 8, 15, 0, tzinfo=IST)
        with patch.object(e, 'now', return_value=tue_morn):
            r = rf.refresh(
                e, self.db, '2026-12-29',
                fetch=_all_nse_403,
                surveillance_http2_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                fyers_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_403')),
                vercel_fetch=lambda u: (_ for _ in ()).throw(RuntimeError('http_502')),
            )
        self.assertEqual(r['sources']['asm']['status'], 'unavailable')
        self.assertEqual(r['sources']['gsm']['status'], 'unavailable')
        self.assertIn(expected_reason_sub, r['evening_snapshot_fallback']['reason'])

    def test_snapshot_invalid_cases_fail_closed(self):
        good = {
            'valid_for_trade_day': '2026-12-29',
            'captured_at': '2026-12-28T18:45:00+05:30',
            'source': {'asm': 'VERCEL_NSE_ARCHIVE', 'gsm': 'VERCEL_NSE_ARCHIVE'},
            'flagged': {'asm': ['INFY-EQ'], 'gsm': []},
            'counts': {'asm': 121, 'gsm': 80},
        }
        # 1. 2+ sessions old (Thu 2026-12-24 -> Mon 28 -> Tue 29)
        old = dict(good, captured_at='2026-12-24T18:45:00+05:30')
        self._expect_snapshot_rejected(old, 'not_previous_session')

        # 2. Captured before 15:30 IST on previous session
        early = dict(good, captured_at='2026-12-28T14:30:00+05:30')
        self._expect_snapshot_rejected(early, 'before_1530')

        # 3. Wrong valid_for_trade_day inside payload
        wrong_day = dict(good, valid_for_trade_day='2026-12-30')
        self._expect_snapshot_rejected(wrong_day, 'wrong_trade_day')

        # 4. Partial snapshot (missing gsm flagged list)
        partial = dict(good, flagged={'asm': ['INFY-EQ']})
        self._expect_snapshot_rejected(partial, 'partial')

    def test_save_evening_snapshot_refuses_before_1530_ist(self):
        mon_noon = datetime(2026, 12, 28, 12, 0, 0, tzinfo=IST)
        report = {
            'sources': {
                'asm': {'status': 'ok', 'via': 'vercel_egress', 'source': 'VERCEL_NSE_ARCHIVE', 'rows_received': 121, 'flagged_symbols': ['INFY-EQ']},
                'gsm': {'status': 'ok', 'via': 'vercel_egress', 'source': 'VERCEL_NSE_ARCHIVE', 'rows_received': 80, 'flagged_symbols': []},
            }
        }
        with patch.object(e, 'now', return_value=mon_noon):
            res = rf.save_evening_snapshot(e, self.db, report)
        self.assertFalse(res['written'])
        self.assertEqual(res['reason'], 'before_1530_ist')


class FyersExcludedSymbolTests(base.ReferenceFeedTests):
    def _build_fyers_payload(self, drop_syms=(), updated='2026-12-28'):
        out = {}
        drop_set = set(drop_syms)
        for sym in e.universe():
            if sym in drop_set:
                continue
            b = sym.rsplit('-', 1)[0]
            out['NSE:' + sym] = {
                'symTicker': 'NSE:' + sym, 'exSymbol': b, 'exSeries': 'EQ',
                'isin': e.ISINS.get(sym), 'lastUpdate': updated,
                'asmGsmVal': 'LTASM - I' if sym == 'INFY-EQ' else '',
            }
        for i in range(110):
            out[f'NSE:DA{i}-EQ'] = {'symTicker': f'NSE:DA{i}-EQ', 'exSymbol': f'DA{i}', 'exSeries': 'EQ', 'isin': 'X', 'lastUpdate': updated, 'asmGsmVal': 'STASM - I'}
        for i in range(60):
            out[f'NSE:DG{i}-EQ'] = {'symTicker': f'NSE:DG{i}-EQ', 'exSymbol': f'DG{i}', 'exSeries': 'EQ', 'isin': 'X', 'lastUpdate': updated, 'asmGsmVal': 'GSM - I'}
        return out

    def test_excluded_hindwareap_ignored_active_missing_still_raises(self):
        # HINDWAREAP-EQ is excluded effective 2026-12-11 -> absent on 2026-12-29 passes cleanly.
        payload_no_hind = self._build_fyers_payload(drop_syms=('HINDWAREAP-EQ',))
        res = rf.fyers_surveillance(payload_no_hind, e.universe(), e.ISINS, CFG, '2026-12-29', e)
        self.assertIn('HINDWAREAP-EQ', res['excluded_ignored'])
        self.assertEqual(res['flagged']['asm'], ['INFY-EQ'])

        # Missing an active symbol (INFY-EQ) still fails closed with missing_1.
        payload_no_infy = self._build_fyers_payload(drop_syms=('HINDWAREAP-EQ', 'INFY-EQ'))
        with self.assertRaisesRegex(RuntimeError, 'fyers_asm_gsm_universe_missing_1'):
            rf.fyers_surveillance(payload_no_infy, e.universe(), e.ISINS, CFG, '2026-12-29', e)


class FailFastAndDiagnosticsTests(unittest.TestCase):
    def test_akamai_403_stops_early_and_diagnostics_omit_cookie_values(self):
        secret_cookie_val = 'SUPER_SECRET_COOKIE_VALUE_987654'
        full_body = '<html><head><title>Access Denied</title></head><body>Reference #18.2a3b4c5d.1735437761.1234abcd UNIQUE_FULL_BODY_MARKER</body></html>'
        headers = {
            'Server': 'AkamaiGHost',
            'Akamai-GRN': '0.2a3b4c5d.1735437761.1234abcd',
            'Set-Cookie': f'ak_bmsc={secret_cookie_val}; Path=/; HttpOnly, bm_sz=ANOTHER_SECRET_VAL; Path=/',
            'Content-Type': 'text/html',
        }
        log = []
        sleeps = []
        script = [
            FakeResp(403, full_body, headers),
            FakeResp(403, full_body, headers),
        ]
        sess = FakeSession(script, log, cookies={'nsit': 'SECRET_NSIT_VAL', 'ak_bmsc': secret_cookie_val})
        f = rf.NseFetcher(CFG, lambda: sess, sleeps.append)

        with self.assertRaisesRegex(RuntimeError, 'http_403'):
            f('https://www.nseindia.com/api/reportASM')

        # Akamai 403 failed fast on attempt 1 (no retry, no sleep, 1 session).
        self.assertEqual(f.attempts, 1)
        self.assertEqual(f.sessions, 1)
        self.assertEqual(sleeps, [])
        self.assertGreaterEqual(len(f.diagnostics), 1)
        d = f.diagnostics[-1]
        self.assertEqual(d['status'], 403)
        self.assertEqual(d['server'], 'AkamaiGHost')
        self.assertTrue(d['akamai_grn'])
        self.assertEqual(d['akamai_ref'], '18.2a3b4c5d.1735437761.1234abcd')
        self.assertIn('ak_bmsc', d['cookie_names'])
        self.assertIn('bm_sz', d['cookie_names'])
        self.assertIn('nsit', d['cookie_names'])

        serialized = json.dumps(f.diagnostics)
        self.assertNotIn(secret_cookie_val, serialized)
        self.assertNotIn('ANOTHER_SECRET_VAL', serialized)
        self.assertNotIn('SECRET_NSIT_VAL', serialized)
        self.assertNotIn('UNIQUE_FULL_BODY_MARKER', serialized)

    def test_curl_http2_diagnostics_omit_cookie_values(self):
        secret_jar_val = 'CURL_JAR_SECRET_XYZ_999'
        secret_sc_val = 'CURL_SC_SECRET_ABC_111'
        with tempfile.TemporaryDirectory() as tmp:
            def fake_run(cmd, capture_output=True, text=True):
                hdr_path = Path(cmd[cmd.index('-D') + 1])
                out_path = Path(cmd[cmd.index('-o') + 1])
                jar_path = Path(cmd[cmd.index('-c') + 1])
                hdr_path.write_text(
                    'HTTP/2 403\r\n'
                    'Server: AkamaiGHost\r\n'
                    'Akamai-GRN: 0.aaaa.1111\r\n'
                    f'Set-Cookie: bm_sv={secret_sc_val}; Path=/\r\n\r\n'
                )
                jar_path.write_text(
                    '# Netscape HTTP Cookie File\n'
                    f'#HttpOnly_.nseindia.com\tTRUE\t/\tTRUE\t0\tak_bmsc\t{secret_jar_val}\n'
                )
                out_path.write_text('<html>Access Denied Reference #18.deadbeef.1234 CURL_BODY_SECRET</html>')
                class R:
                    returncode = 0
                    stdout = '403'
                    stderr = ''
                return R()

            diag = []
            with patch.object(rf.shutil, 'which', return_value='/usr/bin/curl'),                  patch.object(rf.subprocess, 'run', side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, 'http_403'):
                    rf._curl_http2(CFG, 'https://www.nseindia.com/api/reportASM', cookie_dir=tmp, diag_out=diag)

            self.assertGreaterEqual(len(diag), 1)
            d = diag[-1]
            self.assertEqual(d['status'], 403)
            self.assertEqual(d['server'], 'AkamaiGHost')
            self.assertTrue(d['akamai_grn'])
            self.assertEqual(d['akamai_ref'], '18.deadbeef.1234')
            self.assertIn('ak_bmsc', d['cookie_names'])
            self.assertIn('bm_sv', d['cookie_names'])
            serialized = json.dumps(diag)
            self.assertNotIn(secret_jar_val, serialized)
            self.assertNotIn(secret_sc_val, serialized)
            self.assertNotIn('CURL_BODY_SECRET', serialized)


class HealthSurveillanceTestReporting(unittest.TestCase):
    def test_shadow_test_and_health_show_vercel_mode_and_outcomes(self):
        now_ist = datetime(2026, 12, 29, 8, 15, 0, tzinfo=IST)
        fresh = now_ist.astimezone(timezone.utc).isoformat()
        vpayload = _valid_vercel_payload(['INFY-EQ'], fetched_at=fresh, asm_extra=105, gsm_rows=80)

        def fake_surv(eng, cfg, fetch, fetcher, h2, syms, isins, report, **kw):
            report['sources']['asm'] = {'status': 'ok', 'via': 'vercel_egress', 'universe_symbols_flagged': 1}
            report['sources']['gsm'] = {'status': 'ok', 'via': 'vercel_egress', 'universe_symbols_flagged': 0}
            report['vercel_shadow'] = {'mode': cfg['vercel_surveillance_mode'], 'status': 'ok', 'fetched_at': vpayload['fetched_at']}
            report['fyers_shadow'] = {'mode': 'shadow', 'counts': {'asm': 110, 'gsm': 60}}
            return {}

        with patch.object(rf, '_surveillance', side_effect=fake_surv):
            st = rf.shadow_test()
        self.assertEqual(st['vercel_mode'], 'live')
        self.assertEqual(st['outcomes']['vercel']['mode'], 'live')
        self.assertEqual(st['outcomes']['vercel']['status'], 'ok')
        self.assertEqual(st['outcomes']['asm']['via'], 'vercel_egress')
        self.assertEqual(st['outcomes']['gsm']['via'], 'vercel_egress')

        snap = rh.build_snapshot(
            'live', 'paper_v2', True, True, {}, {}, {}, 10.0, 50.0,
            role='active', calendar_valid_through='2027-12-31',
            surveillance_test=st,
        )
        self.assertEqual(snap['surveillance_test']['vercel_mode'], 'live')
        self.assertEqual(snap['surveillance_test']['outcomes']['vercel']['mode'], 'live')


if __name__ == '__main__':
    unittest.main()
