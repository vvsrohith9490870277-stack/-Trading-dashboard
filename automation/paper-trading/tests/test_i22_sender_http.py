"""Task D: Telegram/Resend mocked HTTP handling. No live send, fake secrets."""
import io, sys, unittest, urllib.error
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent)); sys.path.insert(0, str(HERE))
import support_agent as sa, i22_alert
NS='paper_v2'; DAY='2026-12-26'; NOW='2026-12-26T09:15:00+05:30'
TG={'ALERT_CHANNELS':'telegram','TELEGRAM_BOT_TOKEN':'fake-token-1234','TELEGRAM_CHAT_ID':'fake-chat'}
RS={'ALERT_CHANNELS':'resend','RESEND_API_KEY':'fake-resend-key-1234','RESEND_TO':'owner@example.com'}
def finding(): return {'finding_id':'f1','detector':'det','correlation_id':'det:'+DAY,'session_day':DAY,'severity':'SEV1','status':'OPEN','details':{'reason':'x'}}
def http_err(code, body=b'', retry_after=None):
    h={} if retry_after is None else {'Retry-After':str(retry_after)}
    return urllib.error.HTTPError('https://example.invalid/x',code,'fake',h,io.BytesIO(body))
class FakeClock:
    def __init__(self): self.t=1000.0
    def clock(self): return self.t
    def sleep(self,s): self.t+=s
class Transport:
    def __init__(self,error=None,fail_times=99): self.calls=[];self.error=error;self.fail_times=fail_times
    def __call__(self,channel,message,target):
        self.calls.append(channel)
        if self.error is not None and len(self.calls)<=self.fail_times: raise self.error
        return True
class SenderHttpTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state(); self.db=sa.SupportStore(':memory:'); self.clock=FakeClock()
    def tearDown(self): self.db.close()
    def send(self,env,transport,now=NOW):
        return i22_alert.send_alert(self.db,NS,finding(),env=env,transport=transport,now=now,sleep_fn=self.clock.sleep,clock_fn=self.clock.clock)
    def failed_error(self):
        rows=self.db.query("SELECT error FROM support_alert_deliveries WHERE status='failed'")
        return rows[0]['error'] if rows else ''
    def test_telegram_429_body_retry_after_honoured(self):
        body=b'{"ok":false,"error_code":429,"parameters":{"retry_after":7200}}'
        t=Transport(http_err(429,body)); res=self.send(TG,t)
        self.assertEqual(res['status'],'failed'); self.assertEqual(len(t.calls),1)
        self.assertIn('retry_after=7200',self.failed_error())
        self.assertNotIn('fake-token-1234',str(res)+self.failed_error())
        # still throttled after 1h, allowed after Retry-After
        self.assertEqual(self.send(TG,t,'2026-12-26T10:16:00+05:30')['status'],'throttled')
        self.assertEqual(len(t.calls),1)
    def test_resend_429_header_retry_after(self):
        t=Transport(http_err(429,b'{"name":"rate_limit_exceeded"}',120)); res=self.send(RS,t)
        self.assertEqual(len(t.calls),1); self.assertIn('retry_after=120',self.failed_error())
        self.assertNotIn('fake-resend-key-1234',str(res)+self.failed_error())
    def test_resend_503_retry_after_no_immediate_retry(self):
        t=Transport(http_err(503,b'unavailable',7200)); res=self.send(RS,t)
        self.assertEqual(res['status'],'failed'); self.assertEqual(len(t.calls),1)
        self.assertIn('retry_after=7200',self.failed_error())
        self.assertEqual(self.send(RS,t,'2026-12-26T09:30:00+05:30')['status'],'throttled')
    def test_telegram_500_one_retry_then_fail(self):
        t=Transport(http_err(500,b'boom')); res=self.send(TG,t)
        self.assertEqual(res['status'],'failed'); self.assertEqual(len(t.calls),2)
        self.assertIn('500',self.failed_error())
    def test_5xx_recovers_on_retry(self):
        t=Transport(http_err(502,b'bad gw'),fail_times=1); res=self.send(RS,t)
        self.assertTrue(res['delivered']); self.assertEqual(len(t.calls),2)
    def test_4xx_secret_echo_redacted(self):
        t=Transport(http_err(401,b'bad token fake-token-1234')); res=self.send(TG,t)
        self.assertEqual(len(t.calls),1); self.assertNotIn('fake-token-1234',str(res)+self.failed_error())
        i22_alert._reset_delivery_state()
        t=Transport(http_err(403,b'key fake-resend-key-1234 rejected')); res=self.send(RS,t)
        self.assertNotIn('fake-resend-key-1234',str(res)+self.failed_error())
    def test_retry_after_beyond_200_char_snippet(self):
        import json as _json
        body=_json.dumps({'ok':False,'error_code':429,'description':'x'*400,'parameters':{'retry_after':7200}}).encode()
        self.assertGreater(body.index(b'retry_after'),200)
        t=Transport(http_err(429,body)); res=self.send(TG,t)
        self.assertEqual(res['status'],'failed'); self.assertEqual(len(t.calls),1)
        self.assertIn('retry_after=7200',self.failed_error())
    def test_huge_retry_after_capped_24h(self):
        t=Transport(http_err(429,b'{}',10**9)); self.send(RS,t)
        self.assertIn('retry_after=86400',self.failed_error())
        i22_alert._reset_delivery_state()
        body=b'{"parameters":{"retry_after":999999999}}'
        t=Transport(http_err(429,body)); self.send(TG,t)
        self.assertIn('retry_after=86400',self.failed_error())
    def test_missing_config_no_attempt(self):
        for env in ({'ALERT_CHANNELS':'telegram'},{'ALERT_CHANNELS':'telegram','TELEGRAM_BOT_TOKEN':'fake-token-1234'},
                    {'ALERT_CHANNELS':'resend'},{'ALERT_CHANNELS':'resend','RESEND_API_KEY':'fake-resend-key-1234'},{}):
            i22_alert._reset_delivery_state(); t=Transport(); res=self.send(env,t)
            self.assertEqual(res['status'],'unconfigured',env); self.assertEqual(t.calls,[])
if __name__=='__main__': unittest.main()
