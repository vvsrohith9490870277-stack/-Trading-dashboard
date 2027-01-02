#!/usr/bin/env python3
"""PAPER ONLY: allowlisted read-only market data; no broker order methods."""
import argparse,ast,contextlib,csv,fcntl,hashlib,io,json,math,os,subprocess,sys,time
from datetime import datetime,date,timedelta,time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests
import automation as au
import prefilter as pf
import session_inputs as si
import audit as al
import runtime_mode as rm
import guardian as gd
import history_repair as hr
import capital as cap
import corporate_actions as ca
import pauses as pz
import protective_stops as ps
import sector_cap as sc
import top_picks as tp
import untradeable as ut
import symbol_series as d12
import support_agent as sa
import reference_feeds as rf
import exit_selftest as xst
import db_helper as dbh
import bar_snapshot as bsnap
ROOT=Path(__file__).resolve().parent; LEGACY=Path('/workspace/sahil-fyers-turso')  # box default; render mode never reads it
IST=ZoneInfo('Asia/Kolkata'); CFG=json.loads((ROOT/'config.json').read_text()); PY=sys.executable
RULES=json.loads((ROOT/'strategy_rules.json').read_text());ISINS={r['db_symbol']:r['ISIN Code'] for r in csv.DictReader((ROOT/'universe.csv').open())}
RULE_HASH={str(k):hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':')).encode()).hexdigest() for k,v in RULES.items() if str(k).isdigit()}
if rm.is_render():
 for folder in ['logs','out']:(rm.state_dir(ROOT)/folder).mkdir(parents=True,exist_ok=True)
else:
 for folder in ['logs','out','tests']:(ROOT/folder).mkdir(exist_ok=True)
if CFG.get('paper_only') is not True:raise SystemExit('PAPER_ONLY_MODE_REQUIRED')
cap.assert_freeze()
NS=rm.resolve_namespace(CFG); MD=CFG['market_data']; AUTH_ROUTES=dict(MD['routes'])
REGULAR_SESSION=tuple(dt_time.fromisoformat(x) for x in CFG['regular_session']); COMPLETED_CUTOFF=dt_time.fromisoformat(CFG['completed_bar_cutoff'])
# Strategy 07 trail: the fraction is config, but it must equal the frozen rule text (".9*H" for 0.9), so a config edit cannot silently change the frozen formula.
TRAIL=float(CFG['strategy_07_trail_fraction'])
if not 0<TRAIL<1 or (('%g'%TRAIL).lstrip('0')+'*H') not in RULES['7']['trailing_update']:raise SystemExit('STRATEGY_07_TRAIL_CONFIG_DISAGREES_WITH_FROZEN_RULE')
STOP_FILL=CFG['strategy_07_stop_fill']
if STOP_FILL!='intraday_cross_fixed_prior_close_level' or 'trail_touch' not in RULES['7']['execution_priority'] or 'trail_gap' not in RULES['7']['execution_priority']:raise SystemExit('STRATEGY_07_STOP_FILL_CONFIG_DISAGREES_WITH_FROZEN_RULE')
def trail_level(high_water):return round(TRAIL*high_water,2)
def now():return datetime.now(IST)
def js(v):return json.dumps(v,default=str,allow_nan=False)
LOG_ROTATE_BYTES=20*1024*1024
def log(kind,**data):
 r={'at_IST':now().isoformat(),'namespace':NS,'kind':kind,**data}
 line=js(r)+'\n'
 p=rm.state_path(ROOT,('logs/tests.jsonl' if NS.startswith('test_') else 'logs/engine.jsonl'))
 p.parent.mkdir(parents=True,exist_ok=True)
 if rm.is_render():
  # Render mode: also mirror each JSON line to stdout (structured logs) and
  # rotate the ephemeral file at 20 MB so the small disk never fills.
  try:
   if p.exists() and p.stat().st_size>=LOG_ROTATE_BYTES:p.replace(Path(str(p)+'.1'))
  except OSError:pass
  sys.stdout.write(line);sys.stdout.flush()
 with p.open('a') as f:f.write(line)
 return r
class DB:
 def __init__(self,test_database=None):self.test_database=test_database;self.helper=None
 def enable_helper(self):
  """Long-running callers (the worker) route query/batch through one persistent connection; see db_helper.py."""
  if self.helper is None and CFG.get('db_helper',{}).get('enabled'):self.helper=dbh.Helper(ROOT,self.test_database,CFG['db_helper'],self._call_per_process,log)
  return self.helper
 def close_helper(self):
  h,self.helper=self.helper,None
  if h is not None:h.close()
 def helper_stats(self):return dict(self.helper.stats) if self.helper is not None else None
 def reset_helper(self,reason='reset'):
  """Drop the persistent connection (e.g. after a host freeze); the next query/batch starts a fresh helper."""
  h=self.helper
  if h is not None:h.reset(reason)
 def call(self,a):
  # A tuples query bypasses the persistent helper: the helper protocol
  # returns row objects only, and the scan (the only tuples caller)
  # never enables the helper. The helper contract is unchanged.
  if self.helper is not None and a.get('action') in ('query','batch') and not a.get('tuples'):return self.helper.call(a)
  return self._call_per_process(a)
 def _call_timeout(self):
  h=CFG.get('db_helper') or {}
  return float(h.get('per_call_timeout_seconds') or h.get('batch_timeout_seconds') or 30)
 def _call_per_process(self,a):
  if self.test_database:a={**a,'test_database':self.test_database}
  try:r=subprocess.run(['node',str(ROOT/'db.mjs')],input=js(a),text=True,capture_output=True,timeout=self._call_timeout())
  except subprocess.TimeoutExpired as ex:raise RuntimeError('HELPER_TIMEOUT') from ex
  if r.returncode:
   try:code=json.loads(r.stderr).get('code','Turso_operation_failed')
   except (ValueError,AttributeError):code='Turso_operation_failed'
   raise RuntimeError(code if len(code)<90 and all(c.isalnum() or c=='_' for c in code) else 'Turso_operation_failed')
  return json.loads(r.stdout)
 def query(self,sql,args=(),tuples=False):
  """Query rows. With tuples=True the node helper returns
  {'columns': [...], 'rows': [[...], ...]} instead of a list of dicts:
  the scan reads history this way so a chunk's rows never become a
  per-row dict list (render-deploy-03 Task 1)."""
  if tuples:return self.call({'action':'query','sql':sql,'args':list(args),'tuples':True})
  return self.call({'action':'query','sql':sql,'args':list(args)})
 def batch(self,statements):
  if statements:self.call({'action':'batch','statements':[{'sql':s,'args':list(a)} for s,a in statements]})
 def run(self,kind,run_status,**detail):self.batch([('INSERT INTO paper_runs(namespace,kind,at,status,details_json) VALUES(?,?,?,?,?)',(NS,kind,now().isoformat(),run_status,js(detail)))])
 def positions(self):return self.query('SELECT * FROM paper_positions WHERE namespace=? AND qty>0 AND strategy BETWEEN 1 AND 7',(NS,))
def session(d):
 key=d.isoformat()
 if not CFG['calendar_valid_from']<=key<=CFG['calendar_valid_through']:return None
 if key in CFG['special_sessions']:return tuple(dt_time.fromisoformat(t) for t in CFG['special_sessions'][key])
 if d.weekday()>=5 or key in CFG['holidays']:return ()
 return REGULAR_SESSION
def is_open(t):
 s=session(t.date());return bool(s and s[0]<=t.timetz().replace(tzinfo=None)<s[1])
def next_session(d):
 for k in range(1,370):
  t=d+timedelta(days=k);s=session(t)
  if s is None:raise RuntimeError('calendar_unverified_next_session')
  if s:return t
 raise RuntimeError('no_session')
def completed_day(t):
 for k in range(370):
  d=t.date()-timedelta(days=k);s=session(d)
  if s is None:raise RuntimeError('calendar_unverified_completed_session')
  if s and (d<t.date() or t.timetz().replace(tzinfo=None)>=COMPLETED_CUTOFF):return d
 raise RuntimeError('no_completed_session')
def _range_has_trading_day(start,target):
 """True if any day in [start, target] is a trading day (truthy session()).
 Scans back from target, so the common case (target is a trading day)
 answers on the first check. Weekends, holidays and unverified days
 (session() None) do not count."""
 d=target
 while d>=start:
  if session(d):return True
  d-=timedelta(days=1)
 return False
def reference_day(t):
 """Session the guards apply to: today until today's close, otherwise the next verified session."""
 s=session(t.date())
 return t.date() if s and t.timetz().replace(tzinfo=None)<s[1] else next_session(t.date())
def load_env():
 if rm.is_render():
  # Render mode: Fyers values come from process.env, plus the stored token
  # from the Turso token store when FYERS_ACCESS_TOKEN is not seeded in env.
  # The legacy .env file is never read.
  env={k:v for k,v in ((k,os.environ.get(k)) for k in rm.FYERS_ENV_NAMES) if v is not None}
  if 'FYERS_ACCESS_TOKEN' not in env:
   try:
    import token_store as ts
    tok=ts.open_token_store().get_token()
    if tok:
     env['FYERS_ACCESS_TOKEN']=tok['access_token']
     if tok.get('refresh_token'):env['FYERS_REFRESH_TOKEN']=tok['refresh_token']
   except Exception:
    pass  # fail closed: no stored token; the login gate decides
  return env
 sys.path.insert(0,str(LEGACY));from fyers_auth import load_env as f
 return f(LEGACY/'.env')
def auth_circuit_path():return rm.state_path(ROOT,'auth_circuit.json')
def _circuit_open():
 """True when the auth circuit is open (render: Turso kv; box: file)."""
 if rm.is_render():
  try:
   import token_store as ts
   c=ts.open_token_store().get_circuit()
   if c.get('until'):
    return bool(c.get('open')) and now()<datetime.fromisoformat(c['until'])
   return bool(c.get('open')) and bool(c.get('at')) and (now()-datetime.fromisoformat(c['at'])).total_seconds()<MD['auth_circuit_open_seconds']
  except Exception:
   return False
 p=auth_circuit_path()
 if not p.exists():return False
 try:c=json.loads(p.read_text())
 except Exception:return False
 return bool(c.get('open')) and (now()-datetime.fromisoformat(c['at'])).total_seconds()<MD['auth_circuit_open_seconds']
def _circuit_set(is_open):
 if rm.is_render():
  try:
   import token_store as ts
   store=ts.open_token_store();until=None
   if is_open:
    # Preserve a still-active 6-hour OTP cooldown `until` so a later
    # engine write (refresh failure / single-refresh latch) cannot
    # replace it with a 30-minute `at`-only record. Clear `until` when
    # closing, and do not copy an already-expired `until` forward.
    try:existing=store.get_circuit() or {}
    except Exception:existing={}
    u=existing.get('until')
    if u and now()<datetime.fromisoformat(u):until=u
   store.put_circuit(is_open,now().isoformat(),until=until)
  except Exception:pass
 else:
  auth_circuit_path().write_text(js({'open':bool(is_open),'at':now().isoformat()}))
def last_trade_stamp(ltt):
 """Exchange last-traded epoch seconds -> IST ISO string; None (fail closed) when missing/invalid."""
 if isinstance(ltt,bool) or ltt is None:return None
 try:v=float(ltt)
 except (TypeError,ValueError):return None
 if not math.isfinite(v) or v<=946684800 or v>=4102444800:return None
 return datetime.fromtimestamp(v,IST).isoformat()
def best_level(levels):
 """Best book price from a Fyers depth side; an empty side (price 0) stays 0 so market_guard can read a lock."""
 if not isinstance(levels,list) or not levels or not isinstance(levels[0],dict):return None
 return book_price(levels[0].get('price'))
def fyers_quote_symbol(symbol,day=None):
 """Fyers quote symbol for a DB symbol on a session day (D12).

 symbol_series overrides apply here and only here: RAYMOND-EQ is
 quoted as NSE:RAYMOND-BE on/after 2026-12-11, every other symbol
 keeps its plain NSE:<db_symbol> form. Callers keep keying quotes
 by the DB symbol, so positions/signals never change identity."""
 return d12.resolve_quote_symbol('NSE:'+symbol,day or now().date())
def depth_quote(sym,d,quote_symbol=None):
 """Map one Fyers /data/depth row. price=ltp, quote_at=exchange ltt (never the midnight quotes `tt`).
 o/h/l feed the upgrade's open-price path; best bid/ask and upper/lower circuit feed market_guard.
 quote_symbol is the resolved Fyers symbol the depth row is keyed by
 when it differs from the DB symbol (D12 RAYMOND-BE); the mapped row
 still carries the DB symbol."""
 x=(d.get('d') or {}).get(quote_symbol or ('NSE:'+sym)) or {}
 p=x.get('ltp')
 try:p=float(p);p=p if math.isfinite(p) else None
 except (TypeError,ValueError):p=None
 row={'symbol':sym,'price':p,'quote_at':last_trade_stamp(x.get('ltt')),'provider_status':'ok' if x else 'missing','source':'FYERS_DEPTH_LTT','open':positive_price(x.get('o')),'high':positive_price(x.get('h')),'low':positive_price(x.get('l')),'ask':best_level(x.get('ask')),'bid':best_level(x.get('bids'))}
 upper,lower=positive_price(x.get('upper_ckt')),positive_price(x.get('lower_ckt'))
 if upper is not None and lower is not None and upper>lower:row['upper_band']=upper;row['lower_band']=lower
 return row

class RequestBudget:
 """Shared IST-day Fyers Data API budget. Counts every HTTP attempt, including 429s.

 Box mode keeps the file backend (flock) exactly as before. In render mode
 (token_store given) the counters live in Turso (_global/fyers_budget, or
 fyers_budget_trial in trial mode): loaded once at start, written behind
 every 5 s when changed and on flush() (SIGTERM). A cold start with stored
 state older than 10 s adds restart_safety_requests=20 and treats the
 per-minute window as full for 5 s. Trial mode enforces min(config, trial cap).
 """
 RESTART_SAFETY_REQUESTS=20
 # Phantom restart-safety padding is capped at this many requests in
 # total per IST day (Grok decision 2026-12-04): a cold start adds at
 # most RESTART_SAFETY_REQUESTS, and the day's adds stop at the cap.
 RESTART_SAFETY_CAP_REQUESTS=100
 def __init__(self,path=None,clock=None,token_store=None,trial=None):
  self.path=Path(path or MD.get('budget_state_path') or 'fyers_request_budget.json')
  if not self.path.is_absolute():self.path=rm.state_dir(ROOT)/self.path
  self.clock=clock or now
  self.token_store=token_store
  self.trial=trial if trial is not None else (rm.is_render() and rm.render_mode()=='trial')
  self._mem=None;self._last_flush=0.0;self._dirty=False
  if token_store is not None:self._mem=self._load_store()
 def _limits(self):
  day=int(MD.get('budget_requests_per_day',4000));minute=int(MD.get('budget_requests_per_minute',40));second=int(MD.get('budget_requests_per_second',4));reserve=int(MD.get('budget_reserve_for_session_monitor',1500))
  if self.trial:
   import render_trial as rt
   caps=rt.trial_caps()
   day=min(day,caps['day']);minute=min(minute,caps['minute']);second=min(second,caps['second']);reserve=0
  return day,minute,second,reserve
 def _load_store(self):
  empty={'day':self._day(self.clock()),'requests':0,'by_route':{},'times':[]}
  try:state=self.token_store.get_budget(trial=self.trial)
  except Exception:state=None
  if not isinstance(state,dict):return dict(empty)
  if state.get('day')!=empty['day']:return dict(empty)
  state.setdefault('by_route',{});state.setdefault('times',[]);state.setdefault('requests',0);state.setdefault('restart_safety_added',0)
  # Phantom restart-safety padding is capped at 100 per IST day: a
  # stored counter already inflated by phantom from before the cap is
  # reconciled on load (only the first 100 counts), so a day inflated
  # by repeated cold starts does not eat the session monitor's
  # reserve. by_route is the authoritative record of real calls
  # (record() writes requests and by_route together), so the clamp
  # only ever removes phantom, never real usage.
  real=sum(int(v) for v in (state['by_route'] or {}).values())
  implied=max(0,int(state['requests'] or 0)-real)
  if implied>self.RESTART_SAFETY_CAP_REQUESTS:
   state['requests']=real+self.RESTART_SAFETY_CAP_REQUESTS;implied=self.RESTART_SAFETY_CAP_REQUESTS;self._dirty=True
  if int(state['restart_safety_added'] or 0)!=implied:
   state['restart_safety_added']=implied;self._dirty=True
  try:age=(self.clock()-datetime.fromisoformat(state['updated_at'])).total_seconds() if state.get('updated_at') else 9999
  except Exception:age=9999
  if age>10:
   add=min(self.RESTART_SAFETY_REQUESTS,self.RESTART_SAFETY_CAP_REQUESTS-int(state['restart_safety_added'] or 0))
   if add>0:
    state['requests']=int(state.get('requests') or 0)+add;state['restart_safety_added']=int(state['restart_safety_added'] or 0)+add
   # The restart-safety latch still applies on every cold start,
   # even once the cap is reached (the wait is never weakened).
   state['minute_full_until']=(self.clock()+timedelta(seconds=float(MD.get('restart_safety_latch_seconds') or 5))).isoformat()
   self._dirty=True
  return state
 def _save_store(self,state):
  try:self.token_store.put_budget(state,trial=self.trial)
  except Exception:pass
  self._dirty=False
 def flush(self):
  """Write the in-memory counters to Turso now (SIGTERM path). File backend: no-op."""
  if self.token_store is not None and self._mem is not None and self._dirty:
   self._mem['updated_at']=self.clock().isoformat();self._save_store(self._mem);self._last_flush=time.monotonic()
 def snapshot(self):
  state=self._load();day,minute,second,reserve=self._limits()
  return {'day':state['day'],'requests':state['requests'],'by_route':state['by_route'],'per_minute':self._window(state,60),'per_second':self._window(state,1),'limits':{'per_second':second,'per_minute':minute,'per_day':day,'reserve_for_session_monitor':reserve},'remaining_today':max(0,day-state['requests'])}
 def _day(self,t):return t.astimezone(IST).date().isoformat()
 def _load(self):
  if self.token_store is not None:
   if self._mem is None:self._mem=self._load_store()
   if self._mem.get('day')!=self._day(self.clock()):
    self._mem={'day':self._day(self.clock()),'requests':0,'by_route':{},'times':[]};self._dirty=True
   return self._mem
  empty={'day':self._day(self.clock()),'requests':0,'by_route':{},'times':[]}
  if not self.path.exists():return empty
  try:
   state=json.loads(self.path.read_text())
  except Exception:
   return empty
  if state.get('day')!=empty['day']:return empty
  state.setdefault('by_route',{});state.setdefault('times',[]);state.setdefault('requests',0)
  return state
 def _window(self,state,seconds):
  t=self.clock();cut=t.timestamp()-seconds
  return sum(1 for x in state.get('times') or [] if x>cut)
 def check(self,route,purpose=None):
  """Raise market_data_budget_exhausted before sending if this request would breach a cap.
  The last budget_reserve_for_session_monitor requests of the day are kept for the live
  session monitor (purpose='monitor', I20): every other caller and route (history, probes,
  self-tests, depth outside the monitor) stops at day - reserve."""
  state=self._load();t=self.clock()
  day,minute,second,reserve=self._limits()
  used=int(state['requests']);per_min=self._window(state,60);per_sec=self._window(state,1)
  full_until=state.get('minute_full_until')
  if full_until:
   try:
    latched=t<datetime.fromisoformat(full_until)
   except Exception:
    latched=False
   if latched:
    raise RuntimeError('market_data_budget_restart_safety')
  if per_sec>=second:raise RuntimeError('market_data_budget_exhausted_second')
  if per_min>=minute:raise RuntimeError('market_data_budget_exhausted_minute')
  if used>=day:raise RuntimeError('market_data_budget_exhausted_day')
  if purpose!='monitor' and used>=max(0,day-reserve):raise RuntimeError('market_data_budget_exhausted_reserve')
 def record(self,route):
  if self.token_store is not None:
   state=self._load();t=self.clock();day=self._day(t)
   if state.get('day')!=day:state={'day':day,'requests':0,'by_route':{},'times':[]}
   state['requests']=int(state.get('requests') or 0)+1
   state.setdefault('by_route',{});state['by_route'][route]=int(state['by_route'].get(route) or 0)+1
   times=[x for x in (state.get('times') or []) if x>t.timestamp()-120];times.append(t.timestamp());state['times']=times
   state['updated_at']=t.isoformat();self._mem=state;self._dirty=True
   if time.monotonic()-self._last_flush>=5:self.flush()
   return state
  self.path.parent.mkdir(parents=True,exist_ok=True)
  with self.path.open('a+') as fh:
   fcntl.flock(fh,fcntl.LOCK_EX)
   fh.seek(0);raw=fh.read()
   t=self.clock();day=self._day(t)
   try:state=json.loads(raw) if raw else {}
   except Exception:state={}
   if state.get('day')!=day:state={'day':day,'requests':0,'by_route':{},'times':[]}
   state['requests']=int(state.get('requests') or 0)+1
   state.setdefault('by_route',{});state['by_route'][route]=int(state['by_route'].get(route) or 0)+1
   times=[x for x in (state.get('times') or []) if x>t.timestamp()-120];times.append(t.timestamp());state['times']=times
   state['updated_at']=t.isoformat()
   fh.seek(0);fh.truncate();fh.write(js(state));fh.flush()
   return state
def quote_trade_stamp(v):
 """Exchange last-traded time from a quotes payload. Never uses `tt` (session midnight)."""
 v=v or {}
 for key in ('ltt','last_traded_time','exch_t'):
  stamp=last_trade_stamp(v.get(key))
  if stamp:return stamp
 return None
class MarketData:
 def __init__(self):
  self.env=load_env();self.refreshed=False;self.last=0
  if rm.is_render():
   # Render mode: budget counters live in Turso; fall back to the file
   # backend (under state_dir) only if the store cannot be opened.
   try:
    import token_store as ts
    self.budget=RequestBudget(token_store=ts.open_token_store())
   except Exception:
    self.budget=RequestBudget()
  else:
   self.budget=RequestBudget()
 def budget_snapshot(self):return self.budget.snapshot()
 def _refresh_grant_only(self):
  """Refresh-token grant while the OTP circuit is open. Never send_otp.

  Returns True after writing the new access token and closing the
  circuit. Returns False (and leaves the store circuit untouched)
  when no refresh token is available or the grant fails.
  """
  if not rm.is_render():
   return False
  env=getattr(self,'env',None) or {}
  rt=env.get('FYERS_REFRESH_TOKEN')
  if not rt:
   try:
    import token_store as ts
    tok=ts.open_token_store().get_token() or {}
    rt=tok.get('refresh_token')
   except Exception:
    rt=None
  if not rt:
   return False
  try:
   import render_fyers_auth as rfa
   import token_store as ts
   creds=dict(env);creds['FYERS_REFRESH_TOKEN']=rt
   result=rfa.refresh_via_refresh_token(creds)
   store=ts.open_token_store()
   try:existing=store.get_token() or {}
   except Exception:existing={}
   data=dict(existing);data['access_token']=result['access_token']
   if result.get('refresh_token'):data['refresh_token']=result['refresh_token']
   elif rt:data['refresh_token']=rt
   store.put_token(data)
  except Exception:
   return False
  self.env=load_env();self.env['FYERS_ACCESS_TOKEN']=result['access_token']
  if result.get('refresh_token'):self.env['FYERS_REFRESH_TOKEN']=result['refresh_token']
  elif rt:self.env['FYERS_REFRESH_TOKEN']=rt
  _circuit_set(False);log('auth_refresh',success=True);return True
 def refresh(self):
  if self.refreshed:
   _circuit_set(True);raise RuntimeError('auth_failed_after_single_refresh')
  if _circuit_open():
   # OTP-429 cooldown: try the refresh-token grant only, never TOTP.
   if self._refresh_grant_only():
    self.refreshed=True;return
   raise RuntimeError('auth_circuit_open_30min')
  if rm.is_render():
   # No Fyers login in trial mode, ever: the gate refuses before any
   # refresh attempt and without changing the circuit.
   import render_trial as rt
   if not rt.login_allowed(rm.render_mode(),os.environ):raise RuntimeError('token_unavailable_no_login')
  self.refreshed=True
  if rm.is_render():
   try:
    import fyers_auth as fa
    import token_store as ts
    result=fa.refresh_token(self.env)
    ts.open_token_store().put_token(result)
   except Exception as ex:
    _circuit_set(True);err=RuntimeError('token_refresh_failed');err.detail=al.error_detail(ex);raise err from None
   self.env=load_env();_circuit_set(False);log('auth_refresh',success=True);return
  circuit=auth_circuit_path()
  src=(LEGACY/'fyers_auth.py').read_text().replace('for url, payload in otp_urls:','for url, payload in otp_urls[:1]:').replace('for label, ident in (("b64", pin_b64), ("sha256", pin_sha), ("raw", pin)):', 'for label, ident in (("b64", pin_b64),):')
  ns={'__file__':str(LEGACY/'fyers_auth.py'),'__name__':'paper_authorized_refresh'};exec(compile(src,str(LEGACY/'fyers_auth.py'),'exec'),ns)
  try:
   with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):code=ns['main']()
  except Exception as ex:
   circuit.write_text(js({'open':True,'at':now().isoformat()}));err=RuntimeError('token_refresh_failed');err.detail=al.error_detail(ex);raise err from None
  if code:
   circuit.write_text(js({'open':True,'at':now().isoformat()}));raise RuntimeError('token_refresh_failed')
  self.env=load_env();circuit.write_text(js({'open':False,'at':now().isoformat()}));log('auth_refresh',success=True)
 def get(self,route,params):
  has_token=bool((getattr(self,'env',None) or {}).get('FYERS_ACCESS_TOKEN'))
  # An open auth circuit blocks a new login, not quote fetches that
  # already have a same-day access token.
  if _circuit_open() and not has_token:raise RuntimeError('auth_circuit_open_30min')
  if not has_token:
   err=RuntimeError('token_unavailable');err.detail='no FYERS_ACCESS_TOKEN in env or token store';raise err
  assert route in AUTH_ROUTES
  attempts=int(MD['max_attempts'])
  for attempt in range(attempts):
   if not hasattr(self,'budget'):self.budget=RequestBudget()
   self.budget.check(route,purpose=getattr(self,'budget_purpose',None))
   wait=MD['min_request_interval_seconds']-(time.monotonic()-self.last)
   if wait>0:time.sleep(wait)
   self.last=time.monotonic()
   try:r=requests.get(AUTH_ROUTES[route],params=params,headers={'Authorization':self.env['FYERS_APP_ID']+':'+self.env['FYERS_ACCESS_TOKEN']},timeout=MD['request_timeout_seconds']);d=r.json()
   except Exception as ex:
    # The transport error is the diagnosis (connection refused,
    # timeout, DNS, proxy 502...). Keep the allowlisted error_code
    # ('market_data_transport_failed') but attach the real, redacted
    # message so quote_batch_failed can record it — previously the
    # `from None` re-raise discarded it and classified_error could
    # only report the bare type name 'RuntimeError'.
    self.budget.record(route);err=RuntimeError('market_data_transport_failed');err.detail=al.error_detail(ex);raise err from None
   self.budget.record(route)
   if r.status_code in (401,403) or d.get('code') in (-8,-15,-16,-17):
    # refresh() is grant-only while the OTP circuit is open (never TOTP).
    self.refresh();continue
   if r.status_code==429 or d.get('code')==-360:
    if attempt<attempts-1 and not MD.get('rate_limit_fail_fast',True):time.sleep(MD['rate_limit_backoff_seconds']);continue
    raise RuntimeError('market_data_rate_limit')
   if d.get('s')!='ok':raise RuntimeError('market_data_error_'+str(d.get('code')))
   return d
  raise RuntimeError('market_data_request_failed')
 def quotes(self,symbols):
  # Primary path: one /data/quotes request (chunked). Never use midnight `tt` as trade time.
  # If exchange ltt is absent during a verified open session, quote_at is the response time.
  # Depth is used only when official open or auction price is missing.
  symbols=list(symbols);out={};batch_at=now();clock=time.monotonic();batch_id=al.run_id()+':quotes';observed=now()
  if MD.get('quotes_batch_first',True) and symbols:
   al.note('quote_batch_request',batch_id=batch_id,symbols=list(symbols),request_started_at=batch_at,symbols_count=len(symbols),source='FYERS_QUOTES')
   # I20: each chunk is isolated. A failed chunk marks only its own symbols as provider
   # errors (no price, so no fill and no mark) and the remaining chunks are still requested,
   # so one bad batch cannot stop every exit in the poll. A systemic failure (auth, rate
   # limit, budget) stops further requests this poll but keeps the chunks already answered.
   # Only when no chunk was answered does the error propagate (worker backoff/auth pause).
   chunk=int(MD.get('quotes_max_symbols_per_request',50) or 50);answered=0;first_error=None;failed=[]
   for i in range(0,len(symbols),chunk):
    part=symbols[i:i+chunk]
    # D12: request the resolved series symbol (RAYMOND-BE), remember
    # which DB symbol(s) each resolved symbol answers for.
    resolved={s:fyers_quote_symbol(s,batch_at.date()) for s in part}
    answers={}
    for s in part:answers.setdefault(resolved[s].replace('NSE:','',1),[]).append(s)
    try:
     d=self.get('quotes',{'symbols':','.join(resolved[s] for s in part)})
     observed=now();answered+=1
    except Exception as ex:
     code=al.classified_error(ex);first_error=first_error or ex;failed+=part
     al.note('quote_batch_failed',outcome='failed',severity='ERROR',error_code=code,error_detail=al.error_detail(ex),duration_ms=round((time.monotonic()-clock)*1000),batch_id=batch_id,symbols=list(part),symbols_count=len(part),chunk_index=i//chunk)
     for s in part:out[s]={'symbol':s,'price':None,'quote_at':None,'provider_status':'error','source':'FYERS_QUOTES','error_code':code}
     if _systemic_quote_error(ex):
      for s in symbols[i+chunk:]:out.setdefault(s,{'symbol':s,'price':None,'quote_at':None,'provider_status':'error','source':'FYERS_QUOTES','error_code':'not_requested_after_'+code});failed.append(s)
      break
     continue
    for x in (d.get('d') or []):
     v=x.get('v') or {};stamp=quote_trade_stamp(v);q=quote_from_fyers(x,stamp=stamp)
     if stamp is None:
      if MD.get('quotes_freshness')=='exchange_ltt_or_session_observation' and is_open(observed) and positive_price(q.get('price')) is not None:
       q['quote_at']=observed.isoformat();q['freshness']='session_observation'
      else:
       q['quote_at']=None
     sym=q.get('symbol')
     if sym:
      # Key the quote by the requested DB symbol, never by the
      # resolved series symbol, or held RAYMOND-EQ positions would
      # lose their mark/exit quote. quote_symbol records the wire
      # symbol only when D12 changed it.
      for db_sym in answers.get(sym,[sym]):
       row=dict(q);row['symbol']=db_sym
       if resolved.get(db_sym) not in (None,'NSE:'+db_sym):row['quote_symbol']=resolved[db_sym]
       out[db_sym]=row
   if not answered and first_error is not None:raise first_error
   if failed:al.note('quote_batch_partial',outcome='failed',severity='WARN',batch_id=batch_id,symbols=failed[:50],symbols_count=len(failed))
   al.note('quote_batch_response',batch_id=batch_id,request_started_at=batch_at,response_received_at=observed,duration_ms=round((time.monotonic()-clock)*1000),symbols_count=len(symbols),fyers_budget=(self.budget.snapshot() if hasattr(self,'budget') else None))
  depth_when=set(MD.get('depth_when') or [])
  need_depth=[]
  if not MD.get('quotes_batch_first',True):
   need_depth=list(symbols)
  elif 'official_open_or_auction_missing' in depth_when:
   for sym in symbols:
    q=out.get(sym) or {}
    if q.get('price') and positive_price(q.get('open')) is None and positive_price(q.get('auction_price')) is None:
     need_depth.append(sym)
  if need_depth:
   depth_id=al.run_id()+':depth';depth_at=now();al.note('quote_batch_request',batch_id=depth_id,symbols=list(need_depth),request_started_at=depth_at,symbols_count=len(need_depth),source='FYERS_DEPTH_LTT',reason='official_open_or_auction_missing')
   for sym in need_depth:
    wire=fyers_quote_symbol(sym,batch_at.date())
    try:d=self.get('depth',{'symbol':wire,'ohlcv_flag':'1'})
    except RuntimeError as ex:
     if str(ex).startswith('market_data_error_'):
      al.note('quote_symbol_failed',outcome='failed',severity='WARN',symbol=sym,error_code=str(ex));out[sym]={'symbol':sym,'price':None,'quote_at':None,'provider_status':'error','source':'FYERS_DEPTH_LTT'};continue
     al.note('quote_batch_failed',outcome='failed',severity='ERROR',error_code=al.classified_error(ex),error_detail=al.error_detail(ex),duration_ms=round((time.monotonic()-clock)*1000));raise
    except Exception as ex:
     al.note('quote_batch_failed',outcome='failed',severity='ERROR',error_code=al.classified_error(ex),error_detail=al.error_detail(ex),duration_ms=round((time.monotonic()-clock)*1000));raise
    dq=depth_quote(sym,d,quote_symbol=wire)
    if wire!='NSE:'+sym:dq['quote_symbol']=wire
    base=out.get(sym) or {};base.update({k:dq[k] for k in dq if dq.get(k) is not None or k not in base});out[sym]=base
   al.note('quote_batch_response',batch_id=depth_id,request_started_at=depth_at,response_received_at=now(),duration_ms=round((time.monotonic()-clock)*1000),symbols_count=len(need_depth),fyers_budget=(self.budget.snapshot() if hasattr(self,'budget') else None))
  for sym in symbols:out.setdefault(sym,{'symbol':sym,'price':None,'quote_at':None,'provider_status':'missing','source':'FYERS_QUOTES'})
  return out
 def history(self,symbol,start,end):
  return self.get('history',{'symbol':'NSE:'+symbol,'resolution':'1D','date_format':'1','range_from':str(start),'range_to':str(end) }).get('candles') or []
def _systemic_quote_error(ex):
 """Errors that make every further request this poll pointless or harmful (I20)."""
 s=str(ex)
 return any(k in s for k in ('auth','token','rate_limit','budget_exhausted'))
def quotes_waiting_out_restart_latch(api,symbols,sleep=time.sleep):
 """Quotes for a one-shot cold-start job (adaptive paper morning fill).

 Root cause 24 Dec 2026: the scheduled child is a fresh process, so
 MarketData()->RequestBudget loads stored budget state older than
 10 s and latches requests for restart_safety_latch_seconds; the
 fill's first quotes() raised market_data_budget_restart_safety and
 the child exited 1. Every supervisor retry was another fresh
 process whose stored updated_at was still old (nothing was recorded
 before the raise), so it re-latched and failed identically 3 times.
 Waiting the latch out in-process, bounded by config, is the fix:
 the latch still protects the per-minute window, the read is
 idempotent, and any other error (or a latch outliving the bound)
 propagates unchanged. Simulated adaptive_paper_v1 only at the call
 site; this helper touches no book."""
 max_wait=float(MD.get('restart_safety_wait_max_seconds') or 0)
 step=float(MD.get('restart_safety_wait_step_seconds') or 1)
 if step<=0:step=1.0
 waited=0.0
 while True:
  try:
   return api.quotes(symbols)
  except RuntimeError as ex:
   if str(ex)!='market_data_budget_restart_safety' or waited+step>max_wait:raise
   sleep(step);waited+=step
def positive_price(raw):
 try:v=float(raw)
 except (TypeError,ValueError):return None
 return v if math.isfinite(v) and v>0 else None
def quote_from_fyers(x,stamp=None):
 """Map one Fyers quote. open_price is the session open. indicative_price is an auction only while reference_price is positive; otherwise Fyers repeats the last trade."""
 v=x.get('v') or {};sym=(x.get('n') or v.get('symbol') or '').replace('NSE:','')
 if stamp is None:
  tt=v.get('tt')
  try:stamp=datetime.fromtimestamp(float(tt),IST).isoformat() if str(tt).replace('.','',1).isdigit() else datetime.fromisoformat(str(tt)).astimezone(IST).isoformat()
  except Exception:stamp=None
 official=positive_price(v.get('open_price'));indicative=positive_price(v.get('indicative_price'));cas=positive_price(v.get('reference_price'))
 row={'symbol':sym,'price':positive_price(v.get('lp')),'quote_at':stamp,'provider_status':x.get('s'),'source':'FYERS_QUOTES','open':official,'high':positive_price(v.get('high_price')),'low':positive_price(v.get('low_price')),'ask':book_price(v.get('ask')),'bid':book_price(v.get('bid'))}
 if official is None and indicative is not None and cas is not None:row['auction_price']=indicative
 return row
def entry_open_window_open(t):
 """True while an entry may still take the session's official open: from the open until entry_open_fill_window_seconds after it.
 Unknown time (legacy callers) keeps the old behaviour."""
 if t is None:return True
 ss=session(t.date())
 if not ss:return False
 opened=datetime.combine(t.date(),ss[0],tzinfo=IST)
 return (t-opened).total_seconds()<=float(CFG['entry_open_fill_window_seconds'])
def execution_reference(q,stop=False,stop_level=None,pending_exit=False,at=None,side='BUY'):
 """Next-open orders use the official open. Strategy 07 stops fill at the open on a gap through the prior stop (trail_gap) or at the stop level when the bar low touches it (trail_touch).
 A BUY attempted after the entry window (entry_open_fill_window_seconds past the open) uses the actual last-traded price of that quote, never the earlier open."""
 if not q:return None,'LTP_LEGACY'
 if side=='BUY' and not stop and not entry_open_window_open(at):return positive_price(q.get('price')),'LTP_LEGACY'
 if stop and not pending_exit:
  official=positive_price(q.get('open'));low=positive_price(q.get('low'));level=positive_price(stop_level)
  if official is not None and level is not None and official<=level:return official,'FEED_OPEN'
  if low is not None and level is not None and low<=level:return round(level,2),'LTP_LEGACY'
  return positive_price(q.get('price')),'LTP_LEGACY'
 official=positive_price(q.get('open'))
 if official is not None:return official,'FEED_OPEN'
 auction=positive_price(q.get('auction_price'))
 if auction is not None:return auction,'AUCTION_CAPTURE'
 first=positive_price(q.get('first_trade'))
 if first is not None:return first,'FALLBACK_OPEN'
 return positive_price(q.get('price')),'LTP_LEGACY'
def book_price(raw):
 if raw is None or raw=='':return None
 try:v=float(raw)
 except (TypeError,ValueError):return None
 return v if math.isfinite(v) and v>=0 else None
def market_guard(q,band=None):
 """Upper blocks buys and lower blocks sells. A missing band is not a lock. LOCK_UNKNOWN is a flag, not a skip.
 The circuit decision records how it was made (circuit_source), in this order: the explicit feed flag,
 then the depth band (upper_band/lower_band on the quote), then the paper_price_bands row, and only then the
 book heuristic — a zero side of the book with no band anywhere is kept as a fail-closed lock, labelled
 book_heuristic_unconfirmed, never silently treated as a confirmed lock."""
 q=q or {};band=band or {};series=str(q.get('series') or band.get('series') or 'EQ').upper();surveillance=str(q.get('surveillance') or band.get('surveillance') or '').upper();surveillance=surveillance if surveillance in ('ASM','GSM') else None
 fo=bool(q.get('fo_eligible') or band.get('fo_eligible'));explicit=str(q.get('circuit') or '').upper()
 if explicit in ('UPPER','LOWER','NONE'):state=explicit;source='explicit'
 else:
  px=positive_price(q.get('price'));upper=positive_price(q.get('upper_band'));lower=positive_price(q.get('lower_band'))
  if upper and lower and upper>lower and px:state='UPPER' if px>=upper else 'LOWER' if px<=lower else 'NONE';source='depth_band'
  else:
   upper=positive_price(band.get('upper_price'));lower=positive_price(band.get('lower_price'))
   if upper and lower and upper>lower and px:state='UPPER' if px>=upper else 'LOWER' if px<=lower else 'NONE';source='price_bands'
   else:
    ask,bid=q.get('ask'),q.get('bid')
    if ask==0 and isinstance(bid,(int,float)) and not isinstance(bid,bool) and bid>0:state='UPPER';source='book_heuristic_unconfirmed'
    elif bid==0 and isinstance(ask,(int,float)) and not isinstance(ask,bool) and ask>0:state='LOWER';source='book_heuristic_unconfirmed'
    else:state='NONE';source='book_heuristic'
 has_band=positive_price(band.get('upper_price')) is not None or q.get('upper_band') is not None
 prices=[positive_price(q.get(k)) for k in ('open','high','low','price')]
 unknown=state=='NONE' and not fo and not has_band and all(v is not None for v in prices) and len(set(prices))==1
 return {'circuit':state,'circuit_source':source,'series':series if series in ('EQ','BE','BZ') else 'EQ','surveillance':surveillance,'lock_unknown':unknown}
def circuit_haircut(locked_price,locked_days):
 """Additional capital_policy circuit_lock_haircut_pct_per_extra_day of the locked price for each locked session after the first."""
 pct=cap.POLICY['circuit_lock_haircut_pct_per_extra_day'];cut=max(0,int(locked_days)-1)*pct
 if cut>=100:return None
 reduced=int(cap.price_paise(locked_price)*(100-cut)//100)
 if reduced<=0:return None
 return reduced/100
def band_for(db,symbol,day):
 try:rows=db.query('SELECT * FROM paper_price_bands WHERE symbol=? AND trade_date=?',(symbol,day))
 except Exception:return None
 return rows[0] if rows else None
def valid_quote(q,t):
 if not is_open(t):return False,'market_closed_or_unverified'
 if q and q.get('provider_status','ok')!='ok':return False,'provider_quote_error'
 if not q or q.get('price') is None or not math.isfinite(q['price']) or q['price']<=0:return False,'nonpositive_or_missing_price'
 if not q.get('quote_at'):return False,'missing_exchange_timestamp'
 qt=datetime.fromisoformat(q['quote_at']);age=(t-qt).total_seconds()
 if qt.date()!=t.date() or age>CFG['quote_max_age_seconds'] or age< -5:return False,'stale_or_future_quote'
 if not is_open(qt):return False,'quote_outside_verified_session'
 return True,'fresh'
def audit_quotes(db,quotes,t):
 rows=[]
 for sym,q in quotes.items():
  ok,why=valid_quote(q,t);rows.append(('INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,price,accepted,reason) VALUES(?,?,?,?,?,?,?)',(NS,sym,t.isoformat(),q.get('quote_at'),q.get('price'),int(ok),why)))
 db.batch(rows)
def stable_id(*parts):return hashlib.sha256('|'.join(map(str,parts)).encode()).hexdigest()
def decide(db,s,t,decision_type,cause,rule,payload=None,execution_path='LTP_LEGACY'):
 correlation=s.get('id') or stable_id(decision_type,cause,s.get('strategy'),s.get('symbol'),t.isoformat())
 db.call({'action':'decision','namespace':NS,'correlation_id':correlation,'decision_type':decision_type,'strategy':s.get('strategy'),'symbol':s.get('symbol'),'signal_id':s.get('id'),'cause':cause,'rule':rule,'execution_path':execution_path,'source_at':t.isoformat(),'payload':{'strategy_version':RULE_HASH.get(str(s.get('strategy'))),**(payload or {})}})
REFERENCE_STATUS_KEY='reference_feeds_status:'
_SURV_CACHE={}
def _reference_sources(report):
 src=(report or {}).get('sources') or {}
 return {k:(src.get(k) or {}).get('status','missing') for k in CFG['surveillance_required_sources']}
def _reference_all_ok(status):
 return all(status.get(k)=='ok' for k in CFG['surveillance_required_sources'])
def _stored_reference_status(db,day):
 try:rows=db.query('SELECT value FROM paper_meta WHERE namespace=? AND key=?',(NS,REFERENCE_STATUS_KEY+str(day)))
 except Exception:return None
 if not rows:return None
 try:stored=json.loads(rows[0]['value'])
 except Exception:return None
 return stored if isinstance(stored,dict) else None
def record_reference_status(db,day,report):
 """Persist which surveillance/series sources loaded for a session, so the BUY gate can fail closed when they did not.

 A later bad refresh never overwrites a stored all-ok status for the
 same day: preflight may load ASM/GSM/series cleanly and the 08:45
 scan refresh then 403 -- the gate must keep the good proof, not
 re-block entries on the worse sample. A bad status is still stored
 when no good one exists, so the unavailable sources stay visible."""
 status=_reference_sources(report)
 row={'day':str(day),'sources':status,'dry_run':bool((report or {}).get('dry_run')),'recorded_at':now().isoformat()}
 if row['dry_run']:return row
 if not _reference_all_ok(status):
  stored=_stored_reference_status(db,day)
  if stored is not None and _reference_all_ok(stored.get('sources') or {}):
   _SURV_CACHE.clear()
   return {**stored,'kept_existing_good':True,'rejected_sources':status}
 db.batch([('INSERT INTO paper_meta(namespace,key,value) VALUES(?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value',(NS,REFERENCE_STATUS_KEY+str(day),js(row)))]);_SURV_CACHE.clear();return row
def record_reference_status_if_ready(db,day,report):
 """Scan/scan-finalise persistence: write reference_feeds_status:<day>
 only when ASM+GSM+series all loaded. Anything else leaves paper_meta
 untouched (entries stay fail-closed) and is reported, not stored
 over a good status. Reports without a sources dict (legacy/mocked
 refresh) persist nothing."""
 if not isinstance(report,dict) or 'sources' not in report:
  return {'day':str(day),'persisted':False,'reason':'no_sources_in_report'}
 status=_reference_sources(report)
 if report.get('dry_run') or not _reference_all_ok(status):
  return {'day':str(day),'sources':status,'persisted':False,'unavailable':sorted(k for k in CFG['surveillance_required_sources'] if status.get(k)!='ok')}
 row=record_reference_status(db,day,report)
 return {**row,'persisted':True}
_PREOPEN_ALERTED=set()
def reference_feeds_preopen_alert(db,day,report,sender=None):
 """Pre-open alert when ASM/GSM/series are still unavailable after a
 refresh, so a 403 morning is known before 09:15 instead of looking
 like a quiet no-entry day. Entries stay fail-closed either way.
 One alert per (namespace, day, unavailable-set) in-process; the i22
 sender dedupes across processes and reminds per its SEV1 interval.
 Returns the sender result (or None when all sources loaded); a
 sender failure is returned and logged, never swallowed."""
 if not isinstance(report,dict) or 'sources' not in report:return None
 status=_reference_sources(report)
 bad=sorted(k for k in CFG['surveillance_required_sources'] if status.get(k)!='ok')
 if not bad:return None
 key=(NS,str(day),tuple(bad))
 if key in _PREOPEN_ALERTED:return {'status':'already_alerted','unavailable':bad}
 _PREOPEN_ALERTED.add(key)
 try:al.emit(sys.modules[__name__],db,'surveillance_data_missing',outcome='failed',severity='ERROR',reason='source_unavailable',unavailable=bad,trade_day=str(day),status='preopen')
 except Exception as ex:log('reference_feeds_preopen_alert_audit_failed',error=type(ex).__name__,unavailable=bad)
 finding={'severity':'SEV1','detector':'reference_feeds_unavailable','correlation_id':str(day)+':'+','.join(bad),'session_day':str(day),'details':{'reason':'reference feeds unavailable pre-open: '+','.join(bad)+' (new entries fail-closed)'}}
 try:
  if sender is None:
   import i22_alert
   sender=lambda finding: i22_alert.send_alert(db,NS,finding,now=now())
  result=sender(finding)
 except Exception as ex:
  result={'status':'failed','delivered':False,'error':type(ex).__name__}
 log('reference_feeds_preopen_alert',trade_day=str(day),unavailable=bad,alert_status=(result or {}).get('status'),delivered=bool((result or {}).get('delivered')))
 return {**(result or {}),'unavailable':bad}
def _reference_report_outcome(db,day,report):
 """Persist-if-ready + pre-open alert for one refresh report, in
 place. A persistence failure is recorded on the report and logged;
 the gate stays fail-closed because nothing good was stored."""
 if not isinstance(report,dict) or 'sources' not in report:return report
 try:
  report['surveillance_status']=record_reference_status_if_ready(db,day,report)
 except Exception as ex:
  report['surveillance_status']={'day':str(day),'persisted':False,'error':au.safe_error(ex)}
  log('reference_status_persist_failed',trade_day=str(day),error=au.safe_error(ex))
 alert=reference_feeds_preopen_alert(db,day,report)
 if alert is not None:report['preopen_alert']=alert
 return report
def refresh_reference(db,day=None):
 """Run the reference feeds for a session (ASM, GSM, series, corporate actions) and record their load status."""
 day=day or reference_day(now());out=rf.refresh(sys.modules[__name__],db,day)
 out['surveillance_status']=record_reference_status(db,out.get('trade_day') or day,out)
 alert=reference_feeds_preopen_alert(db,out.get('trade_day') or day,out)
 if alert is not None:out['preopen_alert']=alert
 return out
def surveillance_ready(db,day):
 """Fail-closed gate input: True only when ASM, GSM and series all loaded for this session."""
 if not CFG.get('surveillance_fail_closed'):return {'ready':True,'reason':'gate_disabled'}
 if NS.startswith('test_') and not CFG.get('surveillance_fail_closed_in_tests'):return {'ready':True,'reason':'test_namespace'}
 hit=_SURV_CACHE.get((NS,day))
 if hit and time.monotonic()-hit[0]<float(CFG['surveillance_status_cache_seconds']):return hit[1]
 try:rows=db.query('SELECT value FROM paper_meta WHERE namespace=? AND key=?',(NS,REFERENCE_STATUS_KEY+str(day)))
 except Exception:rows=[]
 if not rows:r={'ready':False,'reason':'reference_feed_not_loaded_for_session','day':str(day)}
 else:
  st=json.loads(rows[0]['value']).get('sources') or {};bad=sorted(k for k in CFG['surveillance_required_sources'] if st.get(k)!='ok')
  r={'ready':not bad,'reason':'loaded' if not bad else 'source_unavailable','unavailable':bad,'day':str(day),'sources':st}
 _SURV_CACHE[(NS,day)]=(time.monotonic(),r);return r
_SURV_ALERTED=set()
def _surveillance_alert(db,t,ready):
 key=(NS,t.date().isoformat())
 if key in _SURV_ALERTED:return
 _SURV_ALERTED.add(key)
 try:al.emit(sys.modules[__name__],db,'surveillance_data_missing',outcome='failed',severity='ERROR',reason=ready.get('reason'),unavailable=ready.get('unavailable'),trade_day=t.date().isoformat())
 except Exception:pass
def _fill(db,s,q,t):
 # C6: a stock flagged untradeable takes no new entries until it quotes
 # cleanly again. A valid quote here clears the flag and the entry
 # proceeds; without one the fill is skipped with the C6 reason. Exits
 # are never blocked by the flag (a SELL still needs its own valid quote).
 if s.get('side')=='BUY':
  # D12: an excluded symbol (HINDWAREAP) or one whose series move
  # blocks new entries (RAYMOND in BE) never fills as a new buy,
  # however clean its quote. SELLs skip this guard entirely, so an
  # existing position can still exit and be marked normally.
  d12_blocked,d12_reason=d12.is_new_entry_blocked(s['symbol'],t.date())
  if d12_blocked:
   cause='SYMBOL_EXCLUDED_D12' if d12.is_excluded(s['symbol'],t.date())[0] else 'SYMBOL_SERIES_ENTRY_BLOCKED_D12'
   decide(db,s,t,'SKIP',cause,'d12_symbol_series_blocks_new_entries',{'price':q.get('price') if q else None,'d12_reason':d12_reason},'LTP_LEGACY');return {'filled':False,'reason':cause,'execution_path':'LTP_LEGACY'}
  blocked=ut.blocked(sys.modules[__name__],db,s['symbol'],q,t)
  if blocked:
   decide(db,s,t,'SKIP',blocked,'untradeable_stock_blocks_new_entries',{'price':q.get('price') if q else None},'LTP_LEGACY');return {'filled':False,'reason':blocked,'execution_path':'LTP_LEGACY'}
 ok,why=valid_quote(q,t);reference,path=execution_reference(q,stop=bool(s.get('stop')),stop_level=s.get('stop_level'),pending_exit=bool(s.get('pending_exit')),at=t,side=s.get('side'));guard=market_guard(q,band_for(db,s['symbol'],t.date().isoformat()) if q else None)
 if not ok:
  decide(db,s,t,'SKIP',why,'quote_not_fillable',{'price':q.get('price') if q else None},path);return {'filled':False,'reason':why,'execution_path':path}
 if book_price(q.get('bid'))==0 and book_price(q.get('ask'))==0:
  # M6: bid AND ask both zero is an empty book: no counterparty on either side, so no paper fill
  # (entry or exit). The signal stays pending and is retried on the next quote; nothing is assumed.
  decide(db,s,t,'SKIP','EMPTY_ORDER_BOOK','bid_and_ask_both_zero_no_fill',{'price':q.get('price'),'bid':0,'ask':0},path)
  log('order_skipped',strategy=s['strategy'],symbol=s['symbol'],signal_id=s.get('id'),cause='EMPTY_ORDER_BOOK',price=q.get('price'),quantity=0)
  return {'filled':False,'reason':'EMPTY_ORDER_BOOK','quantity':0,'execution_path':path}
 if s['eligible_date']>t.date().isoformat():
  decide(db,s,t,'HOLD','not_yet_eligible','entry_waits_for_eligible_session',{},path);return {'filled':False,'reason':'not_yet_eligible','execution_path':path}
 if s['side']=='SELL':
  # Exits sell the whole open position; db.mjs sells the stored quantity. Never a fixed 1-share default.
  held=db.query('SELECT qty FROM paper_positions WHERE namespace=? AND strategy=? AND symbol=? AND qty>0',(NS,s['strategy'],s['symbol']))
  quantity=int(held[0]['qty']) if held else 0
 elif s.get('stop'):
  decide(db,s,t,'SKIP','invalid_stop_side','stops_are_sell_only',{},path);return {'filled':False,'reason':'invalid_stop_side','execution_path':path}
 else:quantity=None
 if s['side']=='BUY':
  # A delayed pending entry must not turn into an arbitrarily old new entry.
  eligible=date.fromisoformat(s['eligible_date'])
  if eligible<t.date():
   db.batch([("UPDATE paper_signals SET status='expired' WHERE namespace=? AND id=?",(NS,s['id']))]);decide(db,s,t,'SKIP','expired_entry_signal','entry_expires_after_eligible_session',{},path);return {'filled':False,'reason':'expired_entry_signal','execution_path':path}
  try:quantity=cap.integer_shares(reference)
  except ValueError:
   decide(db,s,t,'SKIP','nonpositive_price','price_requires_positive_paise',{'price':reference},path);return {'filled':False,'reason':'nonpositive_price','quantity':0,'execution_path':path}
  if quantity<1:
   log('order_skipped',strategy=s['strategy'],symbol=s['symbol'],signal_id=s['id'],cause='UNAFFORDABLE_ZERO_SHARES',price=reference,target_notional_inr=cap.POLICY['target_notional_inr'],quantity=0)
   decide(db,s,t,'SKIP','UNAFFORDABLE_ZERO_SHARES','floor_notional_over_fill_price_is_zero',{'price':reference,'quantity':0,'target_notional_inr':cap.POLICY['target_notional_inr']},path)
   return {'filled':False,'reason':'UNAFFORDABLE_ZERO_SHARES','quantity':0,'execution_path':path}
 if s['side']=='BUY':
  ready=surveillance_ready(db,t.date().isoformat())
  if not ready['ready']:
   decide(db,s,t,'SKIP','SURVEILLANCE_DATA_MISSING','new_entries_blocked_until_asm_gsm_series_loaded_for_session',{'price':reference,'quantity':0,'reference_feeds':ready},path)
   log('order_skipped',strategy=s['strategy'],symbol=s['symbol'],signal_id=s['id'],cause='SURVEILLANCE_DATA_MISSING',price=reference,reference_feeds=ready,quantity=0)
   _surveillance_alert(db,t,ready)
   return {'filled':False,'reason':'SURVEILLANCE_DATA_MISSING','quantity':0,'execution_path':path}
 r=db.call({'action':'fill','namespace':NS,'signal':s,'quantity':quantity,'price':reference,'isin':ISINS.get(s['symbol']),'quote_at':q['quote_at'],'at':t.isoformat(),'audit_run_id':al.run_id(),'execution_path':path,'strategy_version':RULE_HASH.get(str(s['strategy'])),'circuit':guard['circuit'],'circuit_source':guard['circuit_source'],'series':guard['series'],'surveillance':guard['surveillance'],'lock_unknown':guard['lock_unknown']});log('paper_fill_attempt',strategy=s['strategy'],symbol=s['symbol'],result=r)
 if isinstance(r,dict) and r.get('reason') in ('SLEEVE_SLOT_FULL','ISIN_CAP','INSUFFICIENT_CASH','ADV_FILTER_SKIP','ADV_PARTICIPATION_CAP','CIRCUIT_LOCKED','SERIES_TRANSITION_BE_BZ','ASM_GSM_RESTRICTION','KILL_PAUSE','POST_FILL_NOTIONAL_CAP','MASTER_CAPITAL_CAP'):
  log('order_skipped',strategy=s['strategy'],symbol=s['symbol'],signal_id=s['id'],cause=r['reason'],price=reference,open_positions=r.get('open_positions'),max_positions_per_sleeve=cap.POLICY['max_positions_per_sleeve'],max_strategies_per_isin=cap.POLICY['max_strategies_per_isin'],quantity=0)
 if isinstance(r,dict) and 'qty' in r:r['quantity']=r['qty']
 return r
STRATEGY_SOURCES={2:'02_supertrend/2026-11-07_run/run_strategy2.py',3:'03_rsi_pullback/2026-11-07_run/run_strategy3.py',4:'04_dual_ma/2026-11-07_run/run_strategy4.py',5:'05_bollinger_reversion/2026-11-07_run/run_strategy5.py',6:'06_macd_trend/2026-11-07_run/run_strategy6.py',7:'07_52week_momentum/2026-11-07_run/run_strategy7.py'}
def fill(db,s,q,t):
 e=sys.modules[__name__];began=now()
 with al.scope(e,db,'paper_order'):
  al.emit(e,db,'paper_order_attempt',strategy=s.get('strategy'),symbol=s.get('symbol'),signal_id=s.get('id'),bar_date=s.get('bar_date'),side=s.get('side'),price=q.get('price') if q else None,quote_at=q.get('quote_at') if q else None)
  r=_fill(db,s,q,t+max(now()-began,timedelta(0)))
  extra={}
  if r.get('open_positions') is not None:extra['open_positions']=r['open_positions']
  if r.get('execution_path'):extra['execution_path']=r['execution_path']
  if r.get('correlation_id'):extra['correlation_id']=r['correlation_id']
  al.emit(e,db,'paper_order_result',outcome='filled' if r.get('filled') else 'blocked',strategy=s.get('strategy'),symbol=s.get('symbol'),signal_id=s.get('id'),reason=r.get('reason','ok'),fills=int(bool(r.get('filled'))),quantity=r.get('quantity'),**extra)
  return r

def fill_shadow_stop(db,signal,q,t):
 """Fill one pending C1 shadow stop SELL at the next open (shadow only).

 Prices the exit with execution_reference(stop=True): a gap-down open below
 the stop fills at the open (FEED_OPEN), a low touching the stop fills at
 the stop level, otherwise the last-traded price. The close is recorded by
 the db.mjs 'shadow_sell' action in the shadow book only (paper_shadow_costs
 / paper_shadow_positions / paper_closed_trades book='shadow'); live
 positions, signals and fills are never touched. Never raises: any failure
 is returned as {'filled': False, 'reason': ...} so a shadow problem can
 never break the live monitor.
 """
 if signal.get('eligible_date') and str(signal['eligible_date'])>t.date().isoformat():return {'filled':False,'reason':'not_yet_eligible'}
 ok,why=valid_quote(q,t)
 if not ok:return {'filled':False,'reason':why}
 reference,path=execution_reference(q,stop=True,stop_level=signal.get('stop_level'),pending_exit=False,at=t,side='SELL')
 if reference is None:return {'filled':False,'reason':'no_reference_price'}
 try:r=db.call({'action':'shadow_sell','namespace':NS,'signal_id':signal['id'],'strategy':signal['strategy'],'symbol':signal['symbol'],'price':reference,'at':t.isoformat(),'execution_path':path})
 except Exception as ex:return {'filled':False,'reason':'shadow_sell_failed','error':type(ex).__name__}
 if not isinstance(r,dict) or not r.get('recorded'):return {'filled':False,'reason':(r.get('reason') if isinstance(r,dict) else None) or 'shadow_not_recorded'}
 try:al.emit(sys.modules[__name__],db,'shadow_stop_filled',strategy=signal['strategy'],symbol=signal['symbol'],signal_id=signal['id'],bar_date=signal.get('bar_date'),price=reference,execution_path=path,quantity=r.get('qty'),reason='filled')
 except Exception:pass
 return {'filled':True,'reason':'shadow_exit','price':reference,'execution_path':path,'quantity':r.get('qty'),'net_pnl_paise':r.get('net_pnl_paise')}
def fill_shadow_stops(db,quotes,t):
 """Fill every due pending C1 shadow stop SELL with the current quotes.
 Shadow only; returns {'fills': n, 'skipped': [(signal_id, reason)]}.
 Never raises."""
 try:due=db.query("SELECT * FROM paper_shadow_signals WHERE namespace=? AND status='pending' AND eligible_date<=?",(NS,t.date().isoformat()))
 except Exception:return {'fills':0,'skipped':[('query','shadow_signals_unreadable')]}
 fills=0;skipped=[]
 for s in due:
  q=quotes.get(s['symbol'])
  if not q or not isinstance(q,dict):skipped.append((s['id'],'no_quote'));continue
  r=fill_shadow_stop(db,s,q,t)
  if r.get('filled'):fills+=1
  else:skipped.append((s['id'],r.get('reason')))
 return {'fills':fills,'skipped':skipped}

# Explicit calendar exclusions (freeze plan A9) come from config.json, never a date literal in code.
MUHURAT_INDICATOR_EXCLUDED=frozenset(CFG['indicator_excluded_sessions'])
def indicator(strategy,g):
 if isinstance(g,pd.DataFrame) and 'trade_date' in g.columns:
  m=g.trade_date.astype(str).isin(MUHURAT_INDICATOR_EXCLUDED)
  if m.any():
   clean=g.loc[~m].reset_index(drop=True)
   if len(clean)==0:return g.assign(entry_condition=False,exit_condition=False)
   base=indicator(strategy,clean);base.index=g.index[~m];out=g.copy()
   for c in [c for c in base.columns if c not in g.columns]:
    if base[c].dtype==bool:out[c]=False;out.loc[~m,c]=base[c]
    else:
     s=base[c].reindex(out.index);s.loc[m]=s.ffill().bfill().loc[m]
     if not s.isna().any():s=s.astype(base[c].dtype)
     out[c]=s
   out.loc[m,'entry_condition']=False;out.loc[m,'exit_condition']=False
   return out
 if strategy==1:
  f=g.copy();f['entry_condition']=f.close>f.high.shift().rolling(20).max();f['exit_condition']=f.close<f.low.shift().rolling(10).min();return f
 import strategy_indicators
 return getattr(strategy_indicators,'strategy_'+str(strategy))(g)
def universe():
 return sorted(pd.read_csv(ROOT/'universe.csv').db_symbol.tolist())
def sync(db,api,target,symbols,max_requests=None,sleep=time.sleep,wait_budget=False):
 """Fetch only symbols still missing the target bar. max_requests caps calls (morning fallback). Stops on the day/reserve budget or a Fyers rate limit.
 The uncapped evening job waits out the shared per-second/per-minute window (bounded by history_sync_max_budget_wait_seconds) instead of
 stopping after one minute's worth of requests, and defers a symbol on an isolated transport failure instead of aborting the whole sync."""
 cv=hr.coverage_extremes(db,symbols,'MAX');n=0;invalid=[];pending_sync=[];requests=0;deferred=[];stopped=None
 empty_trading_days=[];fetched=0;fetched_trading_day=False
 waited=0.0;wait_cap=float(CFG.get('history_sync_max_budget_wait_seconds') or 0) if wait_budget and max_requests is None else 0.0;step=float(CFG.get('history_sync_budget_wait_step_seconds') or 5)
 transport=0;transport_max=int(CFG.get('history_sync_transport_failures_max') or 0);transport_failed=[]
 missing=[sym for sym in symbols if cv.get(sym,'')<str(target)]
 for sym in symbols:
  if cv.get(sym,'')>=str(target):continue
  if not cv.get(sym):invalid.append({'symbol':sym,'reason':'no_existing_history_unverified_identity'});continue
  if (max_requests is not None and requests>=max_requests) or stopped:
   deferred.append(sym);continue
  start=max(date.fromisoformat(cv[sym])+timedelta(days=1),target-timedelta(days=CFG['history_sync_lookback_days']))
  candles=None
  while True:
   try:
    candles=api.history(sym,start,target);requests+=1;transport=0;break
   except RuntimeError as e:
    err=str(e)
    if err in ('market_data_budget_exhausted_minute','market_data_budget_exhausted_second','market_data_budget_restart_safety','market_data_rate_limit') and waited+step<=wait_cap:
     # Weekend/evening catch-up pacing (2 Jan 2027): a provider 429
     # during the uncapped sync waits out the same bounded budget
     # window as the per-minute cap and retries THIS symbol, instead
     # of stopping the whole sync partial (1 Jan 19:41 run). The
     # morning capped sync (wait_cap=0) still stops at once.
     sleep(step);waited+=step;continue
    if err.startswith('market_data_error_') and '300' in err:invalid.append({'symbol':sym,'reason':'invalid_symbol'});requests+=1;break
    if 'budget_exhausted' in err or err=='market_data_rate_limit':
     stopped=err;deferred.append(sym);break
    if err=='market_data_transport_failed' and transport+1<transport_max:
     transport+=1;transport_failed.append(sym);deferred.append(sym);break
    raise
  if candles is None:continue
  # O-4/Q3: an empty candle list on a range that includes a trading
  # day is a real hole (the symbol is silently skipped); on a
  # holiday/weekend-only range it is expected and not a failure.
  # fetched/fetched_trading_day let sync_history tell the two apart
  # when nothing was resolved at all.
  has_trading_day=_range_has_trading_day(start,target);fetched+=1
  if has_trading_day:fetched_trading_day=True
  if not candles and has_trading_day:
   empty_trading_days.append({'symbol':sym,'reason':'empty_candles_on_trading_day','start':str(start),'target':str(target)})
  st=[]
  for c in candles:
   ts,o,h,l,cl,v=c[:6];d=datetime.fromtimestamp(ts,IST).date()
   if d>target:continue
   if not session(d):
    st.append(('INSERT OR IGNORE INTO paper_data_audit(namespace,symbol,bar_date,reason,observed_at) VALUES(?,?,?,?,?)',(NS,sym,str(d),'unverified_or_closed_session_candle',now().isoformat())));continue
   if not all(math.isfinite(float(x)) and x>0 for x in [o,h,l,cl]) or not (h>=max(o,l,cl) and l<=min(o,h,cl)):
    st.append(('INSERT OR IGNORE INTO paper_data_audit(namespace,symbol,bar_date,reason,observed_at) VALUES(?,?,?,?,?)',(NS,sym,str(d),'invalid_Fyers_OHLC',now().isoformat())));continue
   st.append(('INSERT OR IGNORE INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',(str(d),sym,o,h,l,cl,v,float(cl)*float(v),'FYERS_PAPER_SYNC',now().isoformat())));n+=1
  pending_sync.extend(st)
  if len(pending_sync)>=150:db.batch(pending_sync);pending_sync=[]
 db.batch(pending_sync)
 budget=api.budget_snapshot() if hasattr(api,'budget_snapshot') else None
 log('history_sync',candidate_candles=n,unavailable=invalid,requests=requests,deferred=len(deferred),stopped=stopped,fyers_budget=budget,budget_wait_seconds=round(waited,1),transport_failed=transport_failed,empty_trading_days=empty_trading_days)
 return {'candidate_candles':n,'unavailable':invalid,'requests':requests,'missing_before':len(missing),'deferred':len(deferred),'stopped':stopped,'fyers_budget':budget,'budget_wait_seconds':round(waited,1),'transport_failed':transport_failed,'empty_trading_days':empty_trading_days,'all_fetched_ranges_non_trading':bool(fetched and not fetched_trading_day)}

def _drain_minute_window(api,sleep=time.sleep):
 """Let the shared per-minute Fyers window empty (at most ~61s) so the benchmark/repair requests that follow the stock sync are not refused."""
 if not hasattr(api,'budget_snapshot'):return 0.0
 step=float(CFG.get('history_sync_budget_wait_step_seconds') or 5);waited=0.0
 while waited<=60:
  try:snap=api.budget_snapshot();busy=int(snap['per_minute'])+int(CFG.get('history_sync_post_sync_headroom') or 10)>int(snap['limits']['per_minute'])
  except Exception:return waited
  if not busy:break
  sleep(step);waited+=step
 return waited
def sync_history(db,api=None):
 """Evening job: sync completed bars for the universe (and the benchmark) under the shared Fyers budget."""
 e=sys.modules[__name__];api=api or MarketData();t=now()
 if session(t.date()) is None:return {'status':'calendar_unverified','requests':0}
 target=completed_day(t);syms=sorted(set(universe())|{p['symbol'] for p in db.positions()})
 al.emit(e,db,'sync_started',target_completed_bar=str(target),symbols_count=len(syms),job='sync-history')
 stock=sync(db,api,target,syms,wait_budget=True)
 _drain_minute_window(api)
 try:benchmark=pf.benchmark(e,db,target,api,True);benchmark_error=None
 except RuntimeError:benchmark=__import__('pandas').DataFrame();benchmark_error='benchmark_sync_unavailable'
 if benchmark_error is None and len(benchmark)==0:
  # An empty benchmark frame with no raise is an unresolved sync,
  # not a clean one: name it instead of recording 'ok' silently.
  benchmark_error='benchmark_sync_empty'
 repair=hr.repair(e,db,api,target) if len(benchmark)>0 else None
 budget=api.budget_snapshot() if hasattr(api,'budget_snapshot') else None
 # P5-03: a sync that resolved nothing is 'partial', not 'ok' — a
 # 0-candle sync with symbols still missing (e.g. every symbol
 # invalid) must not look done. A universe already up to date
 # (missing_before == 0) stays 'ok'.
 # O-4/Q3: a mixed sync is 'partial' too when any symbol came back
 # empty on a trading day (empty_trading_days), even though other
 # symbols resolved. And a 0-candle sync whose every fetched range
 # had no trading day (holiday/weekend-only) is 'ok', not 'partial'.
 unresolved = (stock.get('missing_before') or 0) > 0 and (stock.get('candidate_candles') or 0) == 0 and not stock.get('all_fetched_ranges_non_trading')
 report={'status':'partial' if stock.get('deferred') or stock.get('stopped') or benchmark_error or unresolved or stock.get('empty_trading_days') else 'ok','target_completed_bar':str(target),'sync':stock,'benchmark_sync_error':benchmark_error,'history_repair':repair,'fyers_budget':budget,'universe_symbols':len(syms)}
 al.emit(e,db,'sync_completed',target_completed_bar=str(target),symbols_count=len(syms),job='sync-history',requests=stock.get('requests'),deferred=stock.get('deferred'),stopped=stock.get('stopped'),fyers_budget=budget)
 log('sync_history',**{k:report[k] for k in report if k!='history_repair'});db.run('sync-history',report['status'],**{k:v for k,v in report.items() if k!='history_repair'});return report
_HISTORY_COLS=['symbol','trade_date','open','high','low','close','volume']
def read_history(db,symbols,target):
 """One chunk's history as a DataFrame (render-deploy-03 Task 1).

 The caller streams symbols in RENDER_SCAN_CHUNK_SYMBOLS-sized chunks
 and frees each chunk frame, so the full universe is never held at
 once (the base version built one 1M-row dict list, ~854 MiB, and one
 full frame). Rows come back as tuples, not dicts; the frame stays
 float64 (never downcast). `symbols` is already the chunk; the
 25-symbol sub-chunking is kept so a single query never exceeds the
 old shape."""
 rows=[]
 for i in range(0,len(symbols),25):
  sy=symbols[i:i+25];rows+=db.query('SELECT symbol,trade_date,open,high,low,close,volume FROM daily_ohlcv WHERE symbol IN ('+','.join('?'*len(sy))+') AND trade_date<=? ORDER BY symbol,trade_date',sy+[str(target)],tuples=True)['rows']
 return pd.DataFrame(rows,columns=_HISTORY_COLS)
def _chunk_frame(raw, chunk_syms):
 """A chunk's history restricted to the chunk's symbols (Task 1).

 The DB-backed read_history already returns only the requested
 symbols, so this is a no-op on the real path (byte-identical). It
 makes the scan correct when the reader returns extra rows (a mock,
 or a future reader change): without it, pass B would process every
 symbol in the frame for every chunk and strategy_audit[sym] would
 accumulate past the audit list bound (test_full751)."""
 if not len(raw):
  return raw
 keep = set(chunk_syms)
 return raw[raw['symbol'].isin(keep)]

_READ_HISTORY_ORIG=read_history
def _snapshot_reader(db):
 """bar_snapshot row reader. Real path: the same tuples query
 read_history runs, streamed straight into the snapshot without
 building a DataFrame per sub-chunk (peak memory, WP-52.3 G-RAM).
 When read_history is patched (tests), adapt its frame instead,
 keeping rows for exactly the requested symbols so a mock returning
 extra rows cannot leak other symbols into the snapshot."""
 if read_history is _READ_HISTORY_ORIG:
  def reader(chunk,target):
   return db.query('SELECT symbol,trade_date,open,high,low,close,volume FROM daily_ohlcv WHERE symbol IN ('+','.join('?'*len(chunk))+') AND trade_date<=? ORDER BY symbol,trade_date',list(chunk)+[str(target)],tuples=True)['rows']
  return reader
 def reader(chunk,target):
  frame=read_history(db,chunk,target)
  if len(frame) and set(frame.symbol)-set(chunk):frame=frame[frame.symbol.isin(set(chunk))]
  return frame[_HISTORY_COLS].itertuples(index=False,name=None)
 return reader
def _acquire_bar_snapshot(db,symbols,target,reuse_ok,directory=None,identity=None,now_ts=None):
 """Fetch-once snapshot for this scan (WP-52.3), or None to fall
 back to per-chunk read_history. Reuse (scan-finalise reusing the
 08:45 file) is allowed only when the caller proved this run wrote
 no bars; bar_snapshot additionally checks key, age and a
 target-date probe fingerprint. PAPER_BAR_SNAPSHOT=off disables."""
 if os.environ.get('PAPER_BAR_SNAPSHOT')=='off':return None
 if directory is None:directory=os.environ.get('PAPER_BAR_SNAPSHOT_DIR') or rm.state_path(ROOT,'bar-snapshots')
 if identity is None:
  identity=NS+'|'+str(getattr(db,'test_database',None) or 'turso')
  if getattr(db,'test_database',None):
   # A fixture file rebuilt at the same path is a different bar
   # history; its size/mtime keep snapshots from crossing fixtures.
   try:
    st=Path(db.test_database).stat();identity+='|%d|%d'%(st.st_size,st.st_mtime_ns)
   except OSError:pass
 def probe():
  r=db.query('SELECT COUNT(*) n,SUM(close) sc,SUM(volume) sv FROM daily_ohlcv WHERE trade_date=?',(str(target),))[0]
  return (r['n'],r['sc'],r['sv'])
 return bsnap.acquire(_snapshot_reader(db),probe,symbols,target,directory,identity,reuse_ok,now_ts=now_ts)
def _snapshot_frame(snapshot,chunk_syms,target):
 """One chunk's frame from the snapshot: same columns, order and
 dtypes as read_history, so downstream bytes are identical."""
 return pd.DataFrame(snapshot.read(chunk_syms,target),columns=_HISTORY_COLS)
def _history_frame(db,holder,chunk_syms,target):
 """Chunk history from the snapshot when present, else read_history.
 A snapshot read error disables the snapshot for the rest of the
 scan and falls back to read_history for this and later chunks
 (fail closed to the existing path)."""
 snapshot=holder[0]
 if snapshot is not None:
  try:return _snapshot_frame(snapshot,chunk_syms,target)
  except Exception:
   holder[0]=None
 return read_history(db,chunk_syms,target)


def _scan_chunk_symbols():
 """Symbols per scan chunk (env RENDER_SCAN_CHUNK_SYMBOLS, default 10:
 the largest size measured to keep the scan tree under 300 MiB)."""
 try:return max(1,int(os.environ.get('RENDER_SCAN_CHUNK_SYMBOLS','10')))
 except ValueError:return 10
def _scan_batch_max():
 """Max statements per db.batch call (env RENDER_SCAN_BATCH_MAX)."""
 try:return max(1,int(os.environ.get('RENDER_SCAN_BATCH_MAX','200')))
 except ValueError:return 200
def _flush_stm(db,stm):
 """Flush buffered scan statements in bounded batches (Task 1): each
 db.batch call holds at most RENDER_SCAN_BATCH_MAX statements, in the
 same order. The list is drained in place."""
 n=_scan_batch_max()
 while stm:db.batch(stm[:n]);del stm[:n]
def _stm_append(db,stm,stmt):
 """Append one scan statement, flushing as soon as the buffer reaches
 the batch bound, so no single db.batch call ever exceeds it."""
 stm.append(stmt)
 if len(stm)>=_scan_batch_max():_flush_stm(db,stm)
def _valid_history_mask(raw):
 """The OHLC validity mask (identical computation to the base scan).
 An empty chunk frame has object-dtype columns (no rows to infer
 from), and np.isfinite rejects those, so it short-circuits to an
 empty mask."""
 if not len(raw):return pd.Series([],dtype=bool,index=raw.index)
 return (raw[['open','high','low','close']]>0).all(axis=1)&np.isfinite(raw[['open','high','low','close']]).all(axis=1)&(raw.high>=raw[['open','close','low']].max(axis=1))&(raw.low<=raw[['open','close','high']].min(axis=1))
def _merge_input_audit(total,chunk):
 """Merge one chunk's filter_history audit into the running total so
 the report's input_validation is identical to the single-frame
 computation (counts sum; excluded_by_date merges per date)."""
 if total is None:
  out=dict(chunk);out['excluded_by_date']=dict(chunk['excluded_by_date']);return out
 total['raw_rows']+=chunk['raw_rows'];total['live_rows']+=chunk['live_rows'];total['excluded_rows']+=chunk['excluded_rows'];total['legacy_before_coverage_rows_retained']+=chunk['legacy_before_coverage_rows_retained'];total['unverified_recent_symbols']+=chunk['unverified_recent_symbols']
 for d,c in chunk['excluded_by_date'].items():total['excluded_by_date'][d]=total['excluded_by_date'].get(d,0)+c
 return total
# Stale-held exit (F18): a position held this many completed sessions with no
# exit signal is exited and alerted. CHOICE, not a policy value: 252 sessions
# is the longest horizon already in the repo (prefilter beta_intervals), so it
# is the most conservative threshold. VVS and the senior must confirm it.
STALE_HELD_SESSIONS=252
def _top_pick_write(db,bar_date,candidates,excluded,missing_n,now_dt):
 """Best-effort top-pick rank/write step (feature). Runs after the live
 batch and audit events are flushed. Reads existing PROVISIONAL rows for
 this bar_date, merges with this run's new candidates, re-ranks each
 strategy, upserts rows (PROVISIONAL only), and stamps FINAL on a
 complete scan (no symbol missing the target bar) or at/after the policy
 stamp time (09:10 IST), whichever comes first. Never raises: any failure
 is logged and the scan result is unchanged. Counts are logged only; the
 scan report dict is untouched (its golden test compares it byte-identical)."""
 bar_date=str(bar_date)
 try:policy=tp.load_policy()
 except Exception as ex:
  try:log('top_pick_write_failed',error=type(ex).__name__,reason='policy_unreadable')
  except Exception:pass
  # WP-3/JM-10: a top-pick failure must reach the alert path as an ERROR
  # audit row, not only a log line nobody watches.
  try:al.emit(sys.modules[__name__],db,'top_pick_write_failed',outcome='failed',severity='ERROR',status='policy_unreadable',error_code=al.classified_error(ex),error_detail=al.error_detail(ex),bar_date=bar_date)
  except Exception:pass
  return {'written':0,'final':0,'late':0}
 try:
  weights=policy['weights'];limit=float(policy['real_money_limit_inr']);kept=int(policy['candidates_kept']);version=str(policy['version'])
  hh,mm=str(policy['final_stamp_time_ist']).split(':');stamp_time=dt_time(int(hh),int(mm))
  is_final=(int(missing_n)==0) or (now_dt.time()>=stamp_time)
  created_at=now_dt.isoformat()
  try:existing=db.query("SELECT * FROM paper_top_picks WHERE namespace=? AND bar_date=?",(NS,bar_date))
  except Exception:existing=[]
  provisional={};final_strategies=set();prior_excluded={};stored_full={}
  for row in existing:
   strategy=int(row['strategy'])
   if row['state']=='FINAL':final_strategies.add(strategy)
   elif row['state']=='PROVISIONAL':
    comp=json.loads(row['components_json'] or '{}')
    provisional.setdefault(strategy,[]).append({'strategy':strategy,'symbol':row['symbol'],'signal_id':row['signal_id'],'strength':comp.get('strength'),'relative63':comp.get('relative63'),'volume_ratio':comp.get('volume_ratio'),'prefilter_volume_ratio':comp.get('prefilter_volume_ratio'),'ref_close':row['ref_close'],'missing_inputs':comp.get('missing_inputs') or [],'strength_name':comp.get('measure_name')})
    if int(row['rank'])==1:
     try:
      full=tp.stored_full_candidates(comp)
      if full:stored_full[strategy]=full
     except (ValueError,TypeError,AttributeError):pass
     try:prior_excluded[strategy]=json.loads(row['excluded_json'] or '[]')
     except (ValueError,TypeError):prior_excluded[strategy]=[]
  # M1: prefer the full candidate list stored on the rank-1 row; the
  # stored rank rows keep only the top 3, so re-ranking from them
  # alone would drop candidates 4+. Fall back to the rank rows when
  # the list is missing (rows written before this change).
  for strategy,full in stored_full.items():
   provisional[strategy]=[dict(c,strategy=strategy) for c in full]
  by_strategy={}
  for c in candidates or []:by_strategy.setdefault(int(c['strategy']),[]).append(c)
  excluded_by_strategy={}
  for x in excluded or []:excluded_by_strategy.setdefault(int(x['strategy']),[]).append({'symbol':x['symbol'],'reason':x['reason']})
  # WP-4 rework (D4): rank 1 must be fillable from the live book.
  # Derive each candidate's manual-buy block read-only from the
  # paper book -- sleeve full, ISIN cap, sector cap (the existing
  # sector_cap check), paused entries (paper_pause_state) -- instead
  # of trusting a caller flag the engine never set. too_costly is
  # still derived from price in top_picks. A failed book read keeps
  # the previous behaviour (no block) rather than losing the picks.
  try:book_positions=db.positions()
  except Exception:book_positions=[]
  sleeve_open={};isin_holders={}
  for _p in book_positions or []:
   try:_s=int(_p['strategy'])
   except (TypeError,ValueError,KeyError):continue
   sleeve_open[_s]=sleeve_open.get(_s,0)+1
   isin_holders.setdefault(ISINS.get(_p.get('symbol')) or _p.get('symbol'),set()).add(_s)
  try:paused_rows=db.query("SELECT scope,strategy FROM paper_pause_state WHERE namespace=? AND paused=1",(NS,))
  except Exception:paused_rows=[]
  paused_strategies=set();system_paused=False
  for _r in paused_rows or []:
   if _r.get('scope')=='system':system_paused=True
   elif _r.get('scope')=='strategy':
    try:paused_strategies.add(int(_r['strategy']))
    except (TypeError,ValueError,KeyError):pass
  sector_by_symbol=sc.sector_map();sector_state=sc.book_state(book_positions,sector_by_symbol)
  def _book_block(strategy,c):
   if sleeve_open.get(strategy,0)>=int(cap.POLICY['max_positions_per_sleeve']):return 'sleeve_full'
   if len(isin_holders.get(ISINS.get(c.get('symbol')) or c.get('symbol'),()))>=int(cap.POLICY['max_strategies_per_isin']):return 'isin_cap'
   try:
    if sc.evaluate(strategy,c.get('symbol'),sc.notional_paise(c.get('ref_close')),sector_by_symbol,sector_state)['blocked']:return 'sector_blocked'
   except Exception:pass
   if system_paused or strategy in paused_strategies:return 'paused'
   return None
  late=0;written=0;final=0;stm=[]
  for strategy in range(1,8):
   if strategy in final_strategies:
    late+=len(by_strategy.get(strategy,[]))
    for c in by_strategy.get(strategy,[]):
     try:log('top_pick_late_signal_after_final',strategy=strategy,symbol=c.get('symbol'),bar_date=bar_date)
     except Exception:pass
    continue
   merged_excluded={}
   for x in prior_excluded.get(strategy,[])+excluded_by_strategy.get(strategy,[]):
    merged_excluded.setdefault(x['symbol'],x)
   merged=tp.merge_provisional(provisional.get(strategy,[]),by_strategy.get(strategy,[]),weights)
   for c in merged:
    _block=_book_block(strategy,c)
    if _block:c['manual_buy_block']=_block
    else:c.pop('manual_buy_block',None)
   signals_n=len(merged)+len(merged_excluded)
   if not merged:
    if not is_final:continue
    rows=tp.rows_for_strategy(strategy,bar_date,[],signals_n=signals_n,missing_n=int(missing_n),excluded=list(merged_excluded.values()),limit_inr=limit,ranking_version=version,state='FINAL',created_at=created_at,finalized_at=created_at,candidates_kept=kept)
   else:
    rows=tp.rows_for_strategy(strategy,bar_date,merged,signals_n=signals_n,missing_n=int(missing_n),excluded=list(merged_excluded.values()),limit_inr=limit,ranking_version=version,state='FINAL' if is_final else 'PROVISIONAL',created_at=created_at,finalized_at=created_at if is_final else None,candidates_kept=kept)
   for row in rows:
    stm.append(('INSERT INTO paper_top_picks(namespace,bar_date,strategy,rank,state,label,symbol,signal_id,score,unopposed,components_json,candidates_n,signals_n,missing_n,excluded_json,ref_close,shares_at_limit,not_affordable,limit_inr_used,ranking_version,created_at,finalized_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(namespace,bar_date,strategy,rank) DO UPDATE SET state=excluded.state,label=excluded.label,symbol=excluded.symbol,signal_id=excluded.signal_id,score=excluded.score,unopposed=excluded.unopposed,components_json=excluded.components_json,candidates_n=excluded.candidates_n,signals_n=excluded.signals_n,missing_n=excluded.missing_n,excluded_json=excluded.excluded_json,ref_close=excluded.ref_close,shares_at_limit=excluded.shares_at_limit,not_affordable=excluded.not_affordable,limit_inr_used=excluded.limit_inr_used,ranking_version=excluded.ranking_version,finalized_at=excluded.finalized_at WHERE paper_top_picks.state=\'PROVISIONAL\'',(NS,row['bar_date'],row['strategy'],row['rank'],row['state'],row['label'],row['symbol'],row['signal_id'],row['score'],row['unopposed'],row['components_json'],row['candidates_n'],row['signals_n'],row['missing_n'],row['excluded_json'],row['ref_close'],row['shares_at_limit'],row['not_affordable'],row['limit_inr_used'],row['ranking_version'],row['created_at'],row['finalized_at'])))
    written+=len(rows)
    if is_final:final+=1
   # Drop ranks that no longer exist, while still PROVISIONAL.
   stm.append(('DELETE FROM paper_top_picks WHERE namespace=? AND bar_date=? AND strategy=? AND rank>? AND state=\'PROVISIONAL\'',(NS,bar_date,strategy,len(rows))))
  if stm:_flush_stm(db,stm)
  return {'written':written,'final':final,'late':late}
 except Exception as ex:
  try:log('top_pick_write_failed',error=type(ex).__name__)
  except Exception:pass
  try:al.emit(sys.modules[__name__],db,'top_pick_write_failed',outcome='failed',severity='ERROR',error_code=al.classified_error(ex),error_detail=al.error_detail(ex),bar_date=bar_date)
  except Exception:pass
  return {'written':0,'final':0,'late':0}
def _expected_excluded(symbols,held,day):
 """D12 symbols that are expected to have no usable target bar.

 A symbol with an explicit active symbol_series override (excluded,
 or new entries blocked in its current series) and NO open position
 can never queue an entry today, so its missing bar is expected:
 it must not make the scan 'partial', trigger bounded retries, or
 waste a history-sync/repair request. It is named in the report
 (expected_excluded), never silently dropped. A HELD symbol is
 never expected-excluded: its exit evaluation/marking stays in the
 scan and a missing bar still surfaces as partial/unavailable."""
 out=[]
 for sym in symbols:
  if sym in held:continue
  expected,reason=d12.expected_excluded(sym,day)
  if expected:out.append({'symbol':sym,'reason':reason})
 return out
def _scan(db,api,do_sync=False,bootstrap=False,snapshot_only=False):
 t=now()
 if not bootstrap and not snapshot_only and (t.weekday()>=5 or not session(t.date())):return {'status':'not_verified_weekday_scan','signals_queued':0}
 target=completed_day(t);positions=db.positions();held={p['symbol'] for p in positions}
 all_syms=sorted(set(universe())|held)
 expected_excluded=_expected_excluded(all_syms,held,t.date())
 expected_syms={row['symbol'] for row in expected_excluded}
 syms=[s for s in all_syms if s not in expected_syms]
 existing=db.query('SELECT strategy,symbol,bar_date FROM paper_watermarks WHERE namespace=?',(NS,))
 if bootstrap and existing and not snapshot_only:return {'status':'already_bootstrapped','signals_queued':0,'no_backlog_fills':True}
 if do_sync:al.emit(sys.modules[__name__],db,'sync_started',target_completed_bar=str(target),symbols_count=len(syms),job='scan-fallback')
 # WP-3/JM-3: morning repair is capped at the configured budget (40);
 # a missing/zero config value must never mean uncapped.
 sync_budget=int(CFG.get('history_sync_scan_max_requests') or 40)
 sync_report=sync(db,api,target,syms,max_requests=sync_budget) if do_sync else None
 try:benchmark=pf.benchmark(sys.modules[__name__],db,target,api,do_sync);benchmark_error=None
 except RuntimeError:benchmark=pd.DataFrame();benchmark_error="benchmark_sync_unavailable"
 # History repair shares the same morning budget: whatever sync spent
 # is deducted, so sync+repair never exceeds the cap.
 repair_report=hr.repair(sys.modules[__name__],db,api,target,budget=max(0,sync_budget-int((sync_report or {}).get('requests') or 0)),exclude_symbols=sorted(expected_syms)) if do_sync and len(benchmark)>0 else None
 if do_sync:al.emit(sys.modules[__name__],db,'sync_completed',target_completed_bar=str(target),symbols_count=len(syms))
 reference_report=None
 if do_sync and not snapshot_only:
  # Plan A6/A7 inputs (corporate actions, ASM/GSM, BE/BZ). Fail-soft: a feed outage is reported, never invented.
  # The refresh alone does not open the entry gate: persist
  # reference_feeds_status:<day> only when ASM+GSM+series all loaded
  # (never overwrite a good status with a bad sample), and alert
  # pre-open when they did not, so entries fail closed visibly.
  _ref_day=reference_day(t)
  try:reference_report=rf.refresh(sys.modules[__name__],db,_ref_day)
  except Exception as ex:reference_report={'status':'failed','error':au.safe_error(ex),'sources':{}}
  reference_report=_reference_report_outcome(db,_ref_day,reference_report)
 # Fetch-once (WP-52.3): read the bar history once into a local
 # snapshot and serve both passes from it. Reuse of the 08:45 file
 # by scan-finalise is allowed only when this run's sync+repair
 # wrote no bars; any snapshot error falls back to per-chunk
 # read_history exactly as before.
 _bar_writes=int((sync_report or {}).get('candidate_candles') or 0)+int((repair_report or {}).get('accepted_missing_rows') or 0)+int((repair_report or {}).get('corrected_invalid_rows') or 0)
 snapshot_holder=[_acquire_bar_snapshot(db,syms,target,reuse_ok=bool(do_sync and _bar_writes==0))]
 # No log() here: in render mode log mirrors to stdout, and the
 # scan stdout must stay a single parseable JSON line.
 # Two passes over the universe in RENDER_SCAN_CHUNK_SYMBOLS-sized
 # chunks (Task 1). Pass A builds the prefilter gates; pass B runs the
 # strategy loop. Only one chunk frame, the gates dict (one small dict
 # per symbol) and the audit-event list are held across chunks, so the
 # scan tree stays under 300 MiB. The two passes preserve the base
 # scan's statement and audit-event order exactly: all prefilter rows,
 # then data-audit rows, then exclusions, then pending expiries, then
 # the strategy rows, then the skipped rows, then the audit events,
 # then the scan_batches row.
 chunk=_scan_chunk_symbols()
 gates={};input_audit=None;invalid_count=0;skipped_set=set();saw_rows=False
 # I23 rework (Grok review): symbols with any history rows, and the
 # subset whose last bar is not the target bar. A symbol with no rows
 # at all is skipped in every scan, healthy or not, so it carries no
 # signal; the guard below measures the missing-target share among
 # the symbols that actually have data.
 with_data=set();missing_target=set()
 audit_events=[];stm=[];data_audit_stm=[]
 for i in range(0,len(syms),chunk):
  chunk_syms=syms[i:i+chunk]
  raw_c=_history_frame(db,snapshot_holder,chunk_syms,target)
  raw_c=_chunk_frame(raw_c,chunk_syms)
  saw_rows=saw_rows or len(raw_c)>0
  raw_c,details_c,audit_c=si.filter_history(raw_c,benchmark)
  input_audit=_merge_input_audit(input_audit,audit_c)
  valid_c=_valid_history_mask(raw_c)
  invalid_count+=int((~valid_c).sum())
  for x in raw_c[~valid_c].itertuples(index=False):data_audit_stm.append(('INSERT OR IGNORE INTO paper_data_audit(namespace,symbol,bar_date,reason,observed_at) VALUES(?,?,?,?,?)',(NS,x.symbol,x.trade_date,'nonpositive_nonfinite_or_inconsistent_OHLC',t.isoformat())))
  clean_syms=set(raw_c.symbol) if len(raw_c) else set()
  with_data|=clean_syms
  valid_syms=set(raw_c[valid_c].symbol) if len(raw_c) else set()
  for s in chunk_syms:
   if s not in clean_syms or s not in valid_syms:skipped_set.add(s)
  for sym,g in raw_c.groupby('symbol'):
   gate=pf.evaluate(g,benchmark,target);gate['earliest_stored_history']=str(g.trade_date.min());gate['input_policy']=details_c[sym]
   if details_c[sym]['unverified_recent_dates']:gate.update(status='UNAVAILABLE',reasons=['unverified_stock_session_dates'])
   gates[sym]=gate
  del raw_c,details_c,audit_c,valid_c
 assert saw_rows
 input_audit['excluded_by_date']=dict(sorted(input_audit['excluded_by_date'].items()))
 if isinstance(benchmark,pd.DataFrame) and len(benchmark)>0:
  coverage=db.query("SELECT symbol,SUM(outcome='NO_PROVIDER_BAR') absent,SUM(outcome='PROVIDER_REJECTED_RANGE') rejected FROM paper_history_gap_checks WHERE namespace=? AND trade_date>=? AND trade_date<=? GROUP BY symbol",(NS,str(benchmark.iloc[-min(pf.POLICY['beta_intervals']+1,len(benchmark))].trade_date),str(target)))
  for evidence in coverage:
   if evidence['symbol'] in gates:gates[evidence['symbol']].update(provider_absent_sessions=evidence['absent'],provider_rejected_sessions=evidence['rejected'])
 for sym in syms:
  if sym not in gates:gates[sym]=pf.evaluate(pd.DataFrame(),benchmark,target)
 skipped=[s for s in syms if s in skipped_set]
 for sym,r in gates.items():audit_events.append(al.event(sys.modules[__name__],'prefilter_decision',outcome=r['status'],symbol=sym,bar_date=str(target),**{k:v for k,v in r.items() if k not in ['status','symbol','bar_date']},excluded_rows=r.get('input_policy',{}).get('excluded_rows',0)))
 for sym,r in gates.items():_stm_append(db,stm,('INSERT INTO paper_prefilter_states(namespace,bar_date,symbol,policy_version,status,metrics_json,observed_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(namespace,bar_date,symbol,policy_version) DO UPDATE SET status=excluded.status,metrics_json=excluded.metrics_json,observed_at=excluded.observed_at',(NS,str(target),sym,pf.POLICY['version'],r['status'],js(r),t.isoformat())))
 _flush_stm(db,stm)
 _flush_stm(db,data_audit_stm)
 exclusions=json.loads((ROOT/'prefilter_exclusions.json').read_text())
 for row in exclusions:
  r={'status':'UNAVAILABLE','reasons':[row['reason']],'audit_excluded':True,'policy_version':pf.POLICY['version']}
  audit_events.append(al.event(sys.modules[__name__],'prefilter_decision',outcome='UNAVAILABLE',symbol=row['symbol'],bar_date=str(target),reasons=r['reasons']))
  audit_events.append(al.event(sys.modules[__name__],'strategy_decisions',outcome='not_evaluated',symbol=row['symbol'],bar_date=str(target),decisions=[{'strategy':i,'outcome':'not_evaluated','reason':'original_audit_exclusion'} for i in range(1,8)]))
  _stm_append(db,stm,('INSERT INTO paper_prefilter_states VALUES(?,?,?,?,?,?,?) ON CONFLICT(namespace,bar_date,symbol,policy_version) DO UPDATE SET status=excluded.status,metrics_json=excluded.metrics_json,observed_at=excluded.observed_at',(NS,str(target),row['symbol'],pf.POLICY['version'],'UNAVAILABLE',js(r),t.isoformat())))
 _flush_stm(db,stm)
 wm={(r['strategy'],r['symbol']):r['bar_date'] for r in existing};pos={(p['strategy'],p['symbol']):p for p in positions};pending_rows=db.query("SELECT * FROM paper_signals WHERE namespace=? AND status='pending'",(NS,));pending=set()
 for s in pending_rows:
  if not snapshot_only and s['side']=='BUY' and s['eligible_date']<=str(target):_stm_append(db,stm,("UPDATE paper_signals SET status='expired' WHERE namespace=? AND id=?",(NS,s['id'])))
  else:pending.add((s['strategy'],s['symbol'],s['side']))
 _flush_stm(db,stm)
 # C1 shadow stops: pending shadow SELLs (paper_shadow_signals) so a second scan never queues a duplicate for the same position.
 shadow_pending={(r['strategy'],r['symbol'],'SELL') for r in db.query("SELECT strategy,symbol FROM paper_shadow_signals WHERE namespace=? AND status='pending'",(NS,))}
 # Sector cap overlay (Decision 6), shadow only: sector map + open-book
 # state for the cap evaluation. Live signals are never blocked by the cap.
 # ensure() creates paper_sector_cap_skips if the deploy never ran
 # engine.init on this DB (the Render supervisor never runs init); it is
 # idempotent and memoised per process, like untradeable.ensure. A failed
 # ensure must not break the scan either — the skip-row write below is
 # best-effort, so a missing table can only lose the shadow detail row.
 try:sc.ensure(db)
 except Exception as ex:
  try:log('sector_cap_ensure_failed',error=type(ex).__name__)
  except Exception:pass
 # Top-pick ranking (feature): create paper_top_picks if the deploy never
 # ran engine.init on this DB; idempotent and memoised per process, like
 # sc.ensure. A failed ensure must not break the scan — the rank/write
 # step below is best-effort and logs its own failure.
 try:tp.ensure(db)
 except Exception as ex:
  try:log('top_pick_ensure_failed',error=type(ex).__name__)
  except Exception:pass
  try:al.emit(sys.modules[__name__],db,'top_pick_write_failed',outcome='failed',severity='ERROR',status='ensure_failed',error_code=al.classified_error(ex),error_detail=al.error_detail(ex),bar_date=str(target))
  except Exception:pass
 top_pick_candidates=[];top_pick_excluded=[]
 sector_by_symbol=sc.sector_map();sector_state=sc.book_state(positions,sector_by_symbol);scan_sector_count={};scan_sector_notional={};sector_cap_skipped=0;sector_cap_skip_stm=[]
 # Corporate actions recorded for this bar or earlier, grouped by symbol.
 # Indicator inputs are back-adjusted for them (F07) so a split or bonus
 # does not cause a false exit; the prefilter still sees raw prices and
 # fails closed on the unadjusted jump.
 corp_actions_by_symbol={}
 for _a in db.query("SELECT symbol,ex_date,kind,ratio_num,ratio_den FROM paper_corporate_actions WHERE ex_date<=?",(str(target),)):
  corp_actions_by_symbol.setdefault(_a['symbol'],[]).append(dict(_a))
 strategy_audit={};qual=[];created=0;shadow_created=0;funnel={str(i):{'current_symbols':0,'individual_pass_counts':{},'sequential_pass_counts':{},'qualified':0} for i in range(1,8)}
 for i in range(0,len(syms),chunk):
  chunk_syms=syms[i:i+chunk]
  raw_c=_history_frame(db,snapshot_holder,chunk_syms,target)
  raw_c=_chunk_frame(raw_c,chunk_syms)
  raw_c,details_c,_audit_c=si.filter_history(raw_c,benchmark)
  valid_c=_valid_history_mask(raw_c)
  raw_c=raw_c[valid_c].copy()
  for sym,g in raw_c.groupby('symbol'):
   g=g.sort_values('trade_date').reset_index(drop=True)
   if str(g.iloc[-1].trade_date)!=str(target):missing_target.add(sym);skipped.append(sym);continue
   ga=ca.back_adjust_frame(g,corp_actions_by_symbol.get(sym,[]))
   for strategy in range(1,8):
    key=(strategy,sym);p=pos.get(key);gate=gates[sym];gatepass=gate['status']=='PASS'
    if gatepass or p:f=indicator(strategy,ga)
    else:f=g.assign(entry_condition=False,exit_condition=False)
    x=f.iloc[-1];bar=str(x.trade_date)
    if p:audit_events.append(al.event(sys.modules[__name__],'held_exit_evaluation',strategy=strategy,symbol=sym,bar_date=bar,trigger=bool(x.exit_condition),reason='completed_daily_exit',target_defined=False))
    stage2=au.checklist(sys.modules[__name__],strategy,f) if gatepass else {'all_filters_satisfied':None,'checks':{},'reason':'NOT_EVALUATED_PREFILTER'}
    checklist={**stage2,'prefilter':gate,'entry_evaluated':gatepass,'input_policy':details_c[sym]}
    strategy_audit.setdefault(sym,[]).append({'strategy':strategy,'outcome':'qualified' if gatepass and bool(x.entry_condition) else 'rejected' if gatepass else 'not_evaluated','checks':stage2.get('checks',{}),'reason':'ok' if gatepass else 'NOT_EVALUATED_PREFILTER'})
    _stm_append(db,stm,('INSERT INTO paper_qualifier_states(namespace,bar_date,strategy,symbol,qualified,checklist_json,plan_json,scanned_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(namespace,bar_date,strategy,symbol) DO UPDATE SET qualified=excluded.qualified,checklist_json=excluded.checklist_json,plan_json=excluded.plan_json,scanned_at=excluded.scanned_at',(NS,bar,strategy,sym,int(gatepass and bool(x.entry_condition)),js(checklist),js(au.plan(sys.modules[__name__],strategy,x)),t.isoformat())))
    # A re-run of the same bar refreshes the qualifier (above) but never reaches the signal block
    # (watermark guard below), so a still-pending BUY's input proof would keep the first run's
    # observed_at and the db.mjs gate would block the fill. Refresh the proof here, only while
    # the signal is still pending and this scan re-confirmed it as qualified.
    if gatepass and bool(x.entry_condition) and (strategy,sym,'BUY') in pending:_stm_append(db,stm,("INSERT INTO paper_entry_input_proofs VALUES(?,?,?,?,?) ON CONFLICT(namespace,signal_id) DO UPDATE SET observed_at=excluded.observed_at,policy_version=excluded.policy_version,bar_date=excluded.bar_date WHERE (SELECT status FROM paper_signals WHERE namespace=paper_entry_input_proofs.namespace AND id=paper_entry_input_proofs.signal_id)='pending'",(NS,stable_id(strategy,sym,bar,'BUY'),si.POLICY['version'],bar,t.isoformat())))
    checks=stage2.get('checks',{});counts=funnel[str(strategy)];counts['current_symbols']+=int(gatepass);sofar=True
    for name,passed in checks.items():
     counts['individual_pass_counts'][name]=counts['individual_pass_counts'].get(name,0)+int(passed);sofar=sofar and passed;counts['sequential_pass_counts'][name]=counts['sequential_pass_counts'].get(name,0)+int(sofar)
    counts['qualified']+=int(gatepass and bool(x.entry_condition))
    if gatepass and x.entry_condition:qual.append({'strategy':strategy,'symbol':sym,'bar_date':bar,'held':bool(p),'close':float(x.close),'indicator_values_json':json.dumps(x.to_dict(),default=str)})
    if snapshot_only:continue
    previous=wm.get(key)
    if bootstrap or previous is None:
     # WP-3/JM-2: on a normal scan an UNAVAILABLE gate is missing
     # data, not a decision; latching the watermark would block the
     # symbol forever. Bootstrap / trial init is different: it must
     # write a watermark for every symbol exactly as on main, or the
     # trial comparison sees no rows and init is not idempotent.
     if bootstrap or gate['status']!='UNAVAILABLE':_stm_append(db,stm,('INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES(?,?,?,?) ON CONFLICT(namespace,strategy,symbol) DO UPDATE SET bar_date=excluded.bar_date',(NS,strategy,sym,bar)))
     continue
    if previous>=bar:continue
    newbars=f[(f.trade_date>previous)&(f.trade_date>=datetime.fromisoformat(p['entry_at']).date().isoformat())] if p else f.iloc[0:0]
    miss=missed_trail_touch(p,g,previous) if (p and strategy==7 and len(newbars)) else None
    if miss:
     audit_events.append(al.event(sys.modules[__name__],'missed_stop_touch',outcome='failed',severity='ERROR',**miss))
     try:log('missed_stop_touch',**miss)
     except Exception:pass
    missed_exit=bool(newbars.exit_condition.any()) if len(newbars) else False
    stale_exit=False;held_sessions=0
    if p and p.get('entry_at') and not missed_exit:
     entry_day=datetime.fromisoformat(p['entry_at']).date().isoformat()
     held_sessions=int(((g.trade_date>=entry_day)&(g.trade_date<=bar)).sum())
     stale_exit=held_sessions>=STALE_HELD_SESSIONS
    # I19: a missed S7 trail touch must exit, not just alert. The monitor
    # never polled between the touch and the close, so the live stop never
    # fired; queue the SELL here (next session) instead of leaving the
    # position open. The alert above is still written.
    side='SELL' if p and (missed_exit or stale_exit or miss) else ('BUY' if gatepass and not p and bool(x.entry_condition) else None)
    if side and (strategy,sym,side) not in pending:
     sid=stable_id(strategy,sym,bar,side);eligible=str(next_session(target));_stm_append(db,stm,('INSERT OR IGNORE INTO paper_signals(namespace,id,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date) VALUES(?,?,?,?,?,?,?,?,?,?)',(NS,sid,strategy,sym,bar,side,'pending','stale_held_exit:'+p['entry_at'] if stale_exit else ('missed_trail_touch' if miss else ('daily_exit:'+p['entry_at'] if side=='SELL' else 'daily_entry:'+pf.POLICY['version'])),t.isoformat(),eligible)));created+=1
     audit_events.append(al.event(sys.modules[__name__],'paper_order_queued',strategy=strategy,symbol=sym,signal_id=sid,bar_date=bar,side=side,reason='stale_held_exit' if stale_exit else ('missed_trail_touch' if miss else ('completed_daily_exit' if side=='SELL' else 'qualified'))))
     if stale_exit:
      audit_events.append(al.event(sys.modules[__name__],'stale_held_position',outcome='stale',severity='WARNING',strategy=strategy,symbol=sym,bar_date=bar,signal_id=sid,held_sessions=held_sessions,entry_at=p['entry_at'],threshold_sessions=STALE_HELD_SESSIONS))
     if side=='BUY':
      _stm_append(db,stm,('INSERT OR IGNORE INTO paper_entry_gate_proofs VALUES(?,?,?,?,?)',(NS,sid,bar,sym,pf.POLICY['version'])))
      _stm_append(db,stm,("INSERT INTO paper_entry_input_proofs VALUES(?,?,?,?,?) ON CONFLICT(namespace,signal_id) DO UPDATE SET observed_at=excluded.observed_at,policy_version=excluded.policy_version,bar_date=excluded.bar_date WHERE (SELECT status FROM paper_signals WHERE namespace=paper_entry_input_proofs.namespace AND id=paper_entry_input_proofs.signal_id)='pending'",(NS,sid,si.POLICY['version'],bar,t.isoformat())))
      # Top-pick ranking (feature): collect this new BUY's ranking inputs
      # for the rank/write step after the live batch. Small dicts only, no
      # frames. A failure here skips that candidate only; it never touches
      # the live statements.
      try:
       _tp_inputs=tp.compute_inputs(strategy,f,gate,bar)
       _tp_reason=tp.apply_filters(_tp_inputs,f,cap.POLICY['adv_floor_inr'],cap.POLICY['target_notional_inr'],lookback=cap.POLICY['adv_lookback_sessions'],excluded_sessions=MUHURAT_INDICATOR_EXCLUDED)
       if _tp_reason:top_pick_excluded.append({'strategy':strategy,'symbol':sym,'reason':_tp_reason})
       else:top_pick_candidates.append({'strategy':strategy,'symbol':sym,'signal_id':sid,**_tp_inputs})
      except Exception as ex:
       try:log('top_pick_candidate_failed',strategy=strategy,symbol=sym,error=type(ex).__name__)
       except Exception:pass
     # Sector cap overlay (Decision 6), shadow only: evaluate the cap for
     # this BUY against the live book + BUYs already queued in this scan.
     # The live signal above is queued normally; a breach is recorded in
     # paper_sector_cap_skips + an audit event, never blocking live.
     # SELLs are never evaluated (the cap only limits new entries).
     # The skip row is kept OUT of the live batch (sector_cap_skip_stm):
     # a bad close is not evaluable (notional_paise returns None for it),
     # and the row is written best-effort after the live batch flushes.
     if side=='BUY':
      cap_result=sc.evaluate(strategy,sym,sc.notional_paise(x.close),sector_by_symbol,sector_state,scan_sector_count,scan_sector_notional)
      if cap_result['blocked']:
       sector_cap_skip_stm.append(('INSERT OR IGNORE INTO paper_sector_cap_skips(namespace,signal_id,strategy,symbol,sector,bar_date,reason,sector_positions,sector_deployed_paise,total_deployed_paise,new_notional_paise,cap_detail,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(NS,sid,strategy,sym,cap_result['sector'],bar,'sector_cap',cap_result['sector_positions'],cap_result['sector_deployed_paise'],cap_result['total_deployed_paise'],cap_result['new_notional_paise'],cap_result['detail'],t.isoformat())))
       audit_events.append(al.event(sys.modules[__name__],'sector_cap_skipped',strategy=strategy,symbol=sym,signal_id=sid,bar_date=bar,reason='sector_cap',sector=cap_result['sector'],sector_positions=cap_result['sector_positions'],sector_deployed_paise=cap_result['sector_deployed_paise'],total_deployed_paise=cap_result['total_deployed_paise'],new_notional_paise=cap_result['new_notional_paise'],cap_detail=cap_result['detail']))
       sector_cap_skipped+=1
      elif cap_result['reason'] == 'ok':
       # Only an evaluated, unblocked BUY counts toward the cap for later
       # signals in this scan (a blocked BUY would not become a position in
       # shadow, and a not-evaluable one has no usable notional or sector).
       scan_sector_count[(strategy,cap_result['sector'])]=scan_sector_count.get((strategy,cap_result['sector']),0)+1
       scan_sector_notional[cap_result['sector']]=scan_sector_notional.get(cap_result['sector'],0)+cap_result['new_notional_paise']
    # C1 protective stop for S1-S6, shadow only: when a held position's daily
    # close touches the stop (entry - 2xATR(14), capped at entry*0.90) and no
    # live exit was queued for it, record a SELL in paper_shadow_signals for
    # the next session. Live signals, fills and positions are never touched:
    # the live exit above takes precedence when the indicator already fired,
    # and the stop is never evaluated for S7 (it has its own 10% trail).
    if p and strategy in ps.STOP_STRATEGIES and side is None and (strategy,sym,'SELL') not in shadow_pending:
     entry_day=datetime.fromisoformat(p['entry_at']).date().isoformat()
     atr14=ps.atr14_at_entry(ga,entry_day)
     stop=ps.stop_level(p['entry_price'],atr14)
     if stop is not None and len(newbars) and bool((newbars.close<=stop).any()):
      touch_bar=str(newbars.loc[newbars.close<=stop,'trade_date'].iloc[-1])
      ssid=stable_id('protective_stop',strategy,sym,touch_bar)
      seligible=str(next_session(target))
      _stm_append(db,stm,('INSERT OR IGNORE INTO paper_shadow_signals(namespace,id,strategy,symbol,bar_date,side,status,reason,stop_level,entry_price,entry_at,created_at,eligible_date) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(NS,ssid,strategy,sym,touch_bar,'SELL','pending','protective_stop:'+p['entry_at'],stop,float(p['entry_price']),p['entry_at'],t.isoformat(),seligible)))
      audit_events.append(al.event(sys.modules[__name__],'shadow_stop_queued',strategy=strategy,symbol=sym,signal_id=ssid,bar_date=touch_bar,side='SELL',reason='below_stop',threshold=stop,entry_at=p['entry_at'],price=float(p['entry_price'])))
      shadow_pending.add((strategy,sym,'SELL'));shadow_created+=1
    if p and strategy==7:
     # Only completed closes on/after the actual paper entry can raise the stop.
     # Adjusted closes, consistent with the indicator frame and with the
     # position state scaled by corporate_actions.apply on the ex-date.
     since=ga[(ga.trade_date>=datetime.fromisoformat(p['entry_at']).date().isoformat())&(ga.trade_date<=bar)]
     H=max(p['high_water'],float(since.close.max())) if len(since) else p['high_water'];_stm_append(db,stm,('UPDATE paper_positions SET high_water=MAX(high_water,?),updated_at=? WHERE namespace=? AND strategy=7 AND symbol=? AND qty>0',(H,t.isoformat(),NS,sym)))
    # WP-3/JM-2: UNAVAILABLE (missing data) never advances the watermark,
    # so a late bar still queues its signal on the next scan. FAIL is a
    # real rejection and advances as before.
    if gate['status']!='UNAVAILABLE':_stm_append(db,stm,('UPDATE paper_watermarks SET bar_date=? WHERE namespace=? AND strategy=? AND symbol=?',(bar,NS,strategy,sym)))
  del raw_c,details_c,_audit_c,valid_c
 _flush_stm(db,stm)
 # Sector cap skips are shadow-only: write them AFTER the live batch above
 # has flushed, best-effort. If the table is missing (the deploy never ran
 # engine.init and ensure() also failed) or the write fails for any other
 # reason, the failure is logged and the scan continues — the live
 # signals are already queued and the audit event (flushed later, from
 # audit_events) still records the block. A lost row only loses detail.
 if sector_cap_skip_stm:
  try:_flush_stm(db,sector_cap_skip_stm)
  except Exception as ex:
   try:log('sector_cap_skip_write_failed',error=type(ex).__name__,rows=len(sector_cap_skip_stm))
   except Exception:pass
  finally:del sector_cap_skip_stm[:]
 # Defence in depth (I23 rework, Grok review): when most of the
 # symbols that have any history are missing the target bar — e.g. a
 # scan after the 16:00 completed-bar cutoff, when today's bar is not
 # loaded yet — the skipped symbols' watermarks must NOT move to the
 # target: moving them would make the next scan see no new bars
 # (previous >= bar) and queue nothing. The batch is already recorded
 # 'partial' below; the ERROR event names the condition for the I22
 # alert. At half or fewer missing, behaviour is unchanged (a few
 # stale symbols still move their watermarks). S3: no usable data at
 # all latches the same way — with no history rows surviving the
 # input filter every symbol is skipped, so moving all watermarks
 # would silently kill the next scan too. The event then counts the
 # skipped symbols against the universe (rather than 0 of 0).
 majority_missing_target=(len(with_data)==0 or
                          len(missing_target)*2>len(with_data))
 if majority_missing_target and not snapshot_only:
  audit_events.append(al.event(sys.modules[__name__],
                               'scan_partial_universe', outcome='failed',
                               severity='ERROR',
                               reason='majority_universe_skipped',
                               symbols_count=len(missing_target) if with_data else len(skipped),
                               universe_symbols=len(with_data) if with_data else len(syms),
                               target_completed_bar=str(target)))
 for sym in sorted(set(skipped)):
  # WP-3/JM-2: on a normal scan skipped (missing target bar / no
  # usable history) symbols never move their watermarks, majority or
  # minority: moving them made the next scan see no new bar and
  # silently drop the signal. Bootstrap / trial init still latches
  # every skipped symbol at the target, as on main.
  if bootstrap and not snapshot_only:
   for strategy in range(1,8):_stm_append(db,stm,('INSERT INTO paper_watermarks VALUES(?,?,?,?) ON CONFLICT(namespace,strategy,symbol) DO UPDATE SET bar_date=excluded.bar_date',(NS,strategy,sym,str(target))))
  for strategy in range(1,8):_stm_append(db,stm,('INSERT INTO paper_qualifier_states(namespace,bar_date,strategy,symbol,qualified,checklist_json,plan_json,scanned_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(namespace,bar_date,strategy,symbol) DO UPDATE SET qualified=0,checklist_json=excluded.checklist_json,scanned_at=excluded.scanned_at',(NS,str(target),strategy,sym,0,js({'data_current':False,'reason':'NOT_EVALUATED_PREFILTER','prefilter':gates[sym],'entry_evaluated':False,'all_filters_satisfied':None}),'{}',t.isoformat())))
 _flush_stm(db,stm)
 for sym,decisions in strategy_audit.items():audit_events.append(al.event(sys.modules[__name__],'strategy_decisions',symbol=sym,bar_date=str(target),decisions=decisions))
 for sym in sorted(set(skipped)):audit_events.append(al.event(sys.modules[__name__],'strategy_decisions',outcome='not_evaluated',symbol=sym,bar_date=str(target),decisions=[{'strategy':i,'outcome':'not_evaluated','reason':'stale_stock_or_benchmark'} for i in range(1,8)]))
 _flush_stm(db,al.statements(audit_events))
 # Top-pick ranking (feature): rank this bar's new BUY signals and write
 # paper_top_picks, after the live batch and audit events are flushed.
 # Best-effort: any failure is logged and the scan result is unchanged.
 if not bootstrap and not snapshot_only:
  try:
   _tp_result=_top_pick_write(db,str(target),top_pick_candidates,top_pick_excluded,len(missing_target),t)
   try:log('top_pick_scan',bar_date=str(target),written=_tp_result['written'],final=_tp_result['final'],late=_tp_result['late'])
   except Exception:pass
  except Exception as ex:
   try:log('top_pick_write_failed',error=type(ex).__name__)
   except Exception:pass
 if not NS.startswith('test_'):pd.DataFrame(qual).to_csv(rm.state_path(ROOT,'out/latest_qualifiers.csv'),index=False)
 report={'input_validation':input_audit,'target_completed_bar':str(target),'bootstrap':bootstrap,'funnel':funnel,'universe_symbols':len(syms),'frozen_universe_symbols':len(universe()),'excluded_audit_symbols':len(exclusions),'original_audit_universe':len(universe())+len(exclusions),'signals_queued':created,'shadow_signals_queued':shadow_created,'sector_cap_skipped':sector_cap_skipped,'sector_cap_policy':sc.VERSION,'latest_qualifiers':len(qual),'unavailable_current_symbols':skipped,'expected_excluded':expected_excluded,'expected_excluded_symbols':sorted(expected_syms),'invalid_rows_excluded':invalid_count,'sync':sync_report,'no_backlog_fills':True,'screen_only':snapshot_only,'prefilter_policy':pf.POLICY,'prefilter_counts':{k:sum(r['status']==k for r in gates.values()) for k in ['PASS','FAIL','UNAVAILABLE']},'benchmark_sync_error':benchmark_error,'history_repair':repair_report,'reference_feeds':reference_report,'data_refresh_status':repair_report.get('status') if repair_report else 'not_requested'};_stm_append(db,stm,('INSERT INTO paper_scan_batches(namespace,bar_date,scanned_at,status,report_json) VALUES(?,?,?,?,?) ON CONFLICT(namespace,bar_date) DO UPDATE SET scanned_at=excluded.scanned_at,status=excluded.status,report_json=excluded.report_json',(NS,str(target),t.isoformat(),'partial' if skipped else 'ok',js(report))));_flush_stm(db,stm);db.run('scan','partial' if skipped else 'ok',**report);return report

def missed_trail_touch(p,g,previous):
 """Alert only (never a fill, never backdated): a completed bar after `previous` touched the Strategy 07 trail level while the
 paper position stayed open, i.e. the live monitor never polled between the touch and the close (host freeze or outage)."""
 if not p or int(p.get('strategy') or 0)!=7 or p.get('pending_exit') or g is None or not len(g):return None
 lvl=trail_level(p['high_water']);entry=datetime.fromisoformat(p['entry_at']).date().isoformat();td=g.trade_date.astype(str)
 touched=g[(td>str(previous))&(td>=entry)&(g.low<=lvl)]
 if not len(touched):return None
 return {'strategy':7,'symbol':p['symbol'],'bar_date':str(touched.iloc[-1].trade_date),'threshold':lvl,'high_water':p['high_water'],'price':float(touched.low.min()),'reason':'completed_bar_low_at_or_below_trail_with_position_open'}
def _already_final_scan(db,t):
 """Today's completed scan for the current target bar, or None.

 A complete 08:45 scan (no symbol missing the target bar) already
 stamps FINAL for all 7 strategies (_top_pick_write), so the 09:10
 finalise re-running scan(do_sync=True) only re-syncs, re-refreshes
 reference feeds and re-scans the universe while holding engine.lock
 towards/past the 09:15 open. Proof required, all of it: a
 paper_scan_batches row for the current target bar with status ok,
 scanned today, and FINAL top picks for strategies 1-7. Anything
 missing, partial, stale-dated or unreadable returns None and the
 normal finalise path runs unchanged."""
 target=str(completed_day(t))
 try:
  rows=db.query('SELECT scanned_at,status,report_json FROM paper_scan_batches WHERE namespace=? AND bar_date=?',(NS,target))
  if not rows or rows[0].get('status')!='ok':return None
  scanned_at=datetime.fromisoformat(str(rows[0].get('scanned_at')))
  if scanned_at.astimezone(IST).date()!=t.date():return None
  final_strategies=sorted({int(r['strategy']) for r in db.query("SELECT strategy FROM paper_top_picks WHERE namespace=? AND bar_date=? AND state='FINAL'",(NS,target))})
 except Exception:
  return None
 if final_strategies!=list(range(1,8)):return None
 try:batch_report=json.loads(rows[0].get('report_json') or '{}')
 except Exception:batch_report={}
 if not isinstance(batch_report,dict):batch_report={}
 return {'target_completed_bar':target,'final_strategies':final_strategies,'signals_queued':batch_report.get('signals_queued',0),'expected_excluded_symbols':sorted(set(batch_report.get('expected_excluded_symbols') or []))}
def scan_finalise(db,api):
 """WP-3/JM-2 09:10 finalise: bounded repair sync + scan (which stamps
 FINAL at/after the 09:10 policy time), then record exactly which
 symbols are still missing and whether all 7 strategies are FINAL.
 The scan reuses the 08:45 bar snapshot when its sync+repair
 wrote no bars (WP-52.3). Returns a small dict so the
 supervisor's stdout tail always parses.
 Status 'partial' (not ok) when symbols are missing or any strategy is
 not FINAL, so the job is never recorded done on incomplete data.
 When today's scan already completed FINAL for the current target
 bar, returns ok/skipped_already_final at once: no scan(do_sync=True),
 no reference-feed re-refresh, no engine.lock held towards the open.
 (Reference status was persisted/alerted by that scan itself; a
 skipped finalise never overwrites it.)"""
 done=_already_final_scan(db,now())
 if done is not None:
  out={'status':'ok','skipped_already_final':True,'target_completed_bar':done['target_completed_bar'],'missing_n':0,'missing_symbols':[],'expected_excluded_symbols':done['expected_excluded_symbols'],'final_strategies':done['final_strategies'],'all_final':True,'signals_queued':done['signals_queued'],'sync_requests':0}
  try:db.run('scan-finalise','ok',**out)
  except Exception as ex:log('scan_finalise_skip_record_failed',error=au.safe_error(ex))
  return out
 report=scan(db,api,do_sync=True)
 target=str(report.get('target_completed_bar') or '')
 missing=sorted(set(report.get('unavailable_current_symbols') or []))
 final_strategies=[]
 if target:
  try:final_strategies=sorted({int(r['strategy']) for r in db.query("SELECT strategy FROM paper_top_picks WHERE namespace=? AND bar_date=? AND state='FINAL'",(NS,target))})
  except Exception:final_strategies=[]
 all_final=final_strategies==list(range(1,8))
 status='ok' if not missing and all_final else 'partial'
 out={'status':status,'target_completed_bar':target,'missing_n':len(missing),'missing_symbols':missing[:50],'expected_excluded_symbols':sorted(set(report.get('expected_excluded_symbols') or [])),'final_strategies':final_strategies,'all_final':all_final,'signals_queued':report.get('signals_queued',0),'sync_requests':int((report.get('sync') or {}).get('requests') or 0)}
 if status!='ok':
  try:al.emit(sys.modules[__name__],db,'scan_finalise_incomplete',outcome='failed',severity='ERROR' if not all_final else 'WARN',reason='missing_stock_or_benchmark',bar_date=target,symbols=missing[:50],symbols_count=len(missing),status=status)
  except Exception:pass
 try:db.run('scan-finalise',status,**out)
 except Exception:pass
 return out
def scan(db,api,do_sync=False,bootstrap=False,snapshot_only=False):
 e=sys.modules[__name__];start=time.monotonic()
 try:
  with al.scope(e,db,'scan'):
   al.emit(e,db,'scan_started',screen_only=snapshot_only)
   try:r=_scan(db,api,do_sync,bootstrap,snapshot_only)
   except Exception as ex:
    al.emit(e,db,'scan_failed',outcome='failed',severity='ERROR',error_code=type(ex).__name__);raise
   al.emit(e,db,'scan_completed',duration_ms=round((time.monotonic()-start)*1000),**r)
   return r
 finally:
  # The scan never enables the persistent helper (one node child at a
  # time); close it if a caller did, so no helper is left open after
  # the scan (render-deploy-03 Task 1).
  db.close_helper()

def entry_priority(day,s):
 if s.get('side')=='SELL':
  rank=2 if s.get('rule')=='trail_touch' else (0 if s.get('stop') else 1)
  return (0,rank,int(s.get('strategy') or 0),str(s.get('id') or ''))
 return (1,cap.slot_rank(day,s.get('symbol') or ''),int(s.get('strategy') or 0),str(s.get('id') or ''))
# Entry blocks that cannot change inside one session (the ADV floor reads lagged completed sessions only).
# The first attempt is fully recorded (decision, audit, order_skipped); later polls of the same session skip
# the identical re-evaluation, which otherwise cost one db.mjs round-trip per blocked signal every poll.
_SESSION_SKIPS={}
def _sticky_skip(day,s):return s.get('side')=='BUY' and (day,s.get('id')) in _SESSION_SKIPS
def _remember_skip(day,s,r):
 if s.get('side')=='BUY' and s.get('id') and r.get('reason') in set(CFG.get('monitor_session_sticky_skips') or []):
  for k in [k for k in _SESSION_SKIPS if k[0]!=day]:_SESSION_SKIPS.pop(k,None)
  _SESSION_SKIPS[(day,s['id'])]=r['reason']
_FULL_NOTED=set()
# Strategies whose sleeve was full, persisting across polls within a day:
# (namespace, day, strategy). A sleeve-full signal is retried by fill()
# on every poll while this is only a per-poll set, so one blocked BUY
# writes a paper_order_attempt + order_skipped row every ~30 s (PDSL-EQ,
# 189 rows on 2026-12-09). Keeping the set across polls makes the signal
# hit _note_full_sleeve (one SKIP decision per signal per day) instead of
# fill() again. An entry is dropped as soon as its sleeve has a free
# slot, so the signal is retried when a slot frees up.
_FULL_SLEEVES=set()
def _refresh_full_sleeves(day, positions):
    """Drop strategies that are no longer full, and entries from old days.

    `positions` is the poll-start position list. A strategy leaves the
    set when its open count is below max_positions_per_sleeve (a slot
    freed), so its blocked signals are retried on the next poll.
    """
    for k in [k for k in _FULL_SLEEVES if k[0] != NS or k[1] != day]:
        _FULL_SLEEVES.discard(k)
    if not _FULL_SLEEVES:
        return
    counts = {}
    for p in positions or []:
        counts[p.get('strategy')] = counts.get(p.get('strategy'), 0) + 1
    limit = int(cap.POLICY['max_positions_per_sleeve'])
    for k in [k for k in _FULL_SLEEVES if k[0] == NS and k[1] == day]:
        if counts.get(k[2], 0) < limit:
            _FULL_SLEEVES.discard(k)
_PASS_NOTED=set()
def _note_passed_over(db,s,t,day,cause,rule):
 """B07: a pending signal passed over in the monitor (duplicate
 strategy+symbol already filled this poll, or session-sticky skip)
 gets one SKIP decision per session, so no pending signal is left
 without a recorded reason."""
 if not s.get('id'):return
 key=(NS,day,s.get('id'),cause)
 if key in _PASS_NOTED:return
 for k in [k for k in _PASS_NOTED if k[1]!=day]:_PASS_NOTED.discard(k)
 _PASS_NOTED.add(key)
 try:decide(db,s,t,'SKIP',cause,rule,{'quantity':0,'recorded_once_per_session':True})
 except Exception:pass
def _note_full_sleeve(db,s,t,day):
 """A BUY passed over because its sleeve filled earlier in this poll gets one SKIP decision per session (not one per poll)."""
 key=(NS,day,s.get('id'))
 if key in _FULL_NOTED:return
 for k in [k for k in _FULL_NOTED if k[1]!=day]:_FULL_NOTED.discard(k)
 _FULL_NOTED.add(key)
 try:decide(db,s,t,'SKIP','SLEEVE_SLOT_FULL','sleeve_full_earlier_in_poll',{'quantity':0,'recorded_once_per_session':True})
 except Exception:pass
def _confirm_circuit_band(api,sym,q):
 """Best-effort: fetch the depth band for a one-sided quote and merge only upper_band/lower_band into q.
 Never raises and never blocks a fill — a depth failure (or an API with no get, as test Feed fakes have)
 leaves the quote as it was, so market_guard falls back to the paper_price_bands row or the unconfirmed
 book heuristic. api.get enforces the Fyers RequestBudget."""
 try:get=getattr(api,'get',None)
 except Exception:return
 if not callable(get):return
 try:wire=fyers_quote_symbol(sym);row=api.get('depth',{'symbol':wire,'ohlcv_flag':'1'})
 except Exception:return
 try:dq=depth_quote(sym,row or {},quote_symbol=wire)
 except Exception:return
 for k in ('upper_band','lower_band'):
  if dq.get(k) is not None:q[k]=dq[k]

def _monitor(db,api):
 t=now()
 if not au.active(sys.modules[__name__],t):r={'status':'market_closed_or_calendar_unverified','at_IST':t.isoformat(),'fills':0};db.run('monitor','closed',**r);return r
 positions=db.positions();signals=db.query("SELECT * FROM paper_signals WHERE namespace=? AND status='pending'",(NS,));shadow_syms={r['symbol'] for r in db.query("SELECT DISTINCT symbol FROM paper_shadow_signals WHERE namespace=? AND status='pending' AND eligible_date<=?",(NS,t.date().isoformat()))}
 # I20: held positions (their exits and marks) are quoted first, then pending SELLs, shadow stops, and entries last,
 # so the first quote chunks always carry the exits.
 held=sorted({p['symbol'] for p in positions});sells=sorted({s['symbol'] for s in signals if s.get('side')=='SELL'}-set(held))
 shadow=sorted(shadow_syms-set(held)-set(sells));buys=sorted({s['symbol'] for s in signals}-set(held)-set(sells)-set(shadow))
 symbols=held+sells+shadow+buys
 if not symbols:
  pz.evaluate(sys.modules[__name__],db,t.date().isoformat())
  al.emit(sys.modules[__name__],db,'monitor_idle',open_positions=0,pending_signals=0,poll_seconds=CFG['poll_seconds'])
  return {'status':'idle','fills':0,'at_IST':t.isoformat()}
 request_started=now();request_clock=time.monotonic();al.emit(sys.modules[__name__],db,'quote_request',request_started_at=request_started, symbols_count=len(symbols),open_positions=len(positions),pending_signals=len(signals))
 # The monitor may spend the session reserve of the Fyers day budget; nobody else may (I20).
 try:api.budget_purpose='monitor'
 except Exception:pass
 quotes=quotes_waiting_out_restart_latch(api,symbols);t=now();al.emit(sys.modules[__name__],db,'quote_response',request_started_at=request_started,response_received_at=t,duration_ms=round((time.monotonic()-request_clock)*1000),symbols_count=len(symbols))
 quote_rows=[]
 for sym,q in quotes.items():
  ok,why=valid_quote(q,t);quote_rows.append({'symbol':sym,'price':q.get('price'),'quote_at':q.get('quote_at'),'accepted':ok,'reason':why,'request_started_at':request_started,'response_received_at':t})
 for i in range(0,len(quote_rows),50):al.emit(sys.modules[__name__],db,'quote_checks',rows=quote_rows[i:i+50],count=len(quote_rows[i:i+50]))
 audit_quotes(db,quotes,t)
 # C6: a flagged stock that quotes cleanly again is tradeable again, so
 # clear its flag before the fill loop runs. A refresh failure never
 # breaks the monitor; the flag simply stays until the next poll or EOD.
 try:ut.refresh(sys.modules[__name__],db,quotes,t)
 except Exception as ex:
  try:log('untradeable_refresh_failed',error=type(ex).__name__)
  except Exception:pass
 opens={sym:q['open'] for sym,q in quotes.items() if isinstance(q,dict) and isinstance(q.get('open'),(int,float)) and not isinstance(q.get('open'),bool) and q['open']>0}
 ca.apply(sys.modules[__name__],db,t.date().isoformat(),opens)
 pz.evaluate(sys.modules[__name__],db,t.date().isoformat())
 positions=db.positions();fills=0;used=set();by={(p['strategy'],p['symbol']):p for p in positions}
 # Exits run before entries so a close frees a sleeve slot in the same poll. Entries then follow sha256(session, symbol, seed), then strategy 01-07.
 actions=[];position_rows=[]
 for p in positions:
  q=quotes.get(p['symbol']);ok,why=valid_quote(q,t)
  official=positive_price(q.get('open')) if q else None;low=positive_price(q.get('low')) if q else None
  level=trail_level(p['high_water']) if p['strategy']==7 else None
  stop_rule='trail_gap' if (ok and level is not None and official is not None and official<=level) else ('trail_touch' if (ok and level is not None and low is not None and low<=level) else None)
  triggered=stop_rule is not None;carried=bool(p.get('pending_exit'))
  position_rows.append({'strategy':p['strategy'],'symbol':p['symbol'],'quantity':p['qty'],'price':q.get('price') if q else None,'accepted':ok,'reason':why,'stop_defined':p['strategy']==7,'target_defined':False,'threshold':level,'high_water':p['high_water'],'trigger':triggered})
  if ok and (triggered or carried):
   actions.append({'id':stable_id(p['strategy'],p['symbol'],p['entry_at'],'pending' if carried else stop_rule),'strategy':p['strategy'],'symbol':p['symbol'],'side':'SELL','bar_date':t.date().isoformat(),'eligible_date':t.date().isoformat(),'reason':'pending_exit_carry' if carried else stop_rule,'rule':None if carried else stop_rule,'expected_entry_at':p['entry_at'],'stop':True,'pending_exit':carried,'stop_level':level})
 for i in range(0,len(position_rows),50):al.emit(sys.modules[__name__],db,'position_checks',rows=position_rows[i:i+50],count=len(position_rows[i:i+50]))
 actions+=signals;day=t.date().isoformat();actions.sort(key=lambda s:entry_priority(day,s));_refresh_full_sleeves(day,positions);full_sleeves={k[2] for k in _FULL_SLEEVES if k[0]==NS and k[1]==day};sticky=0;confirmed=set()
 for s in actions:
  key=(s['strategy'],s['symbol'])
  if key in used:
   _note_passed_over(db,s,t,day,'DUPLICATE_STRATEGY_SYMBOL_FILLED_THIS_POLL','one_fill_per_strategy_symbol_per_poll');continue
  if s.get('side')!='SELL' and s.get('strategy') in full_sleeves:
   _note_full_sleeve(db,s,t,day);continue
  if _sticky_skip(day,s):
   sticky+=1;_note_passed_over(db,s,t,day,_SESSION_SKIPS.get((day,s.get('id')),'SESSION_STICKY_SKIP'),'session_sticky_skip_recorded_once');continue
  q=quotes.get(s['symbol'])
  if s.get('stop') and not s.get('pending_exit') and q:
   al.emit(sys.modules[__name__],db,'risk_hit',strategy=7,symbol=s['symbol'],price=q.get('open') if s.get('rule')=='trail_gap' else s.get('stop_level'),quote_at=q.get('quote_at'),threshold=s.get('stop_level'),reason=s.get('rule') or 'observed_stop_crossing',target_defined=False)
  # A one-sided book is only a suspected lock: confirm it against the depth band before the fill attempt,
  # once per symbol per cycle. Best-effort only — _confirm_circuit_band never raises.
  if q and isinstance(q,dict) and (q.get('bid')==0 or q.get('ask')==0) and s['symbol'] not in confirmed:
   confirmed.add(s['symbol']);_confirm_circuit_band(api,s['symbol'],q)
  # Use the post-quotes batch clock for every fill so intra-cycle work cannot age a still-fresh quote past quote_max_age_seconds.
  r=fill(db,s,q,t)
  if r['filled']:
   fills+=1;used.add(key)
   # A SELL fill closed a position, so a slot just freed in this poll:
   # drop the strategy from the full set so later entries in this poll
   # (and the next polls) are retried instead of staying quiet.
   if s.get('side')=='SELL':
    _FULL_SLEEVES.discard((NS,day,s.get('strategy')))
    full_sleeves.discard(s.get('strategy'))
  elif r.get('reason')=='SLEEVE_SLOT_FULL':
   full_sleeves.add(s.get('strategy'))
   _FULL_SLEEVES.add((NS,day,s.get('strategy')))
  else:_remember_skip(day,s,r)
 # C1 shadow stops: fill due shadow SELLs at the next open, next to the live
 # fills. Shadow only — fill_shadow_stops reads paper_shadow_signals and the
 # shadow mirror and never touches live tables. A shadow failure is logged
 # and skipped; it can never break the live monitor.
 shadow_fills=0
 try:shadow_fills=fill_shadow_stops(db,quotes,t).get('fills',0)
 except Exception as ex:
  try:log('shadow_stop_fill_failed',error=type(ex).__name__)
  except Exception:pass
 # Entry-day stop cannot be hit by the exact same entry LTP; it is checked on subsequent fresh polls.
 # Positions change only through fill(); with no fill attempted this cycle the post-gate snapshot is current.
 # The price band feeds market_guard only for a carried exit's lower-circuit haircut, so it is read only then.
 # Mark writes keep the post-quotes batch clock so a slow fill loop cannot silently skip every mark.
 st=[];written=0;skipped=0;checked=[]
 for p in (db.positions() if actions else positions):
  q=quotes.get(p['symbol']);ok,why=valid_quote(q,t)
  if not ok:
   skipped+=1;checked.append(p);continue
  price=q['price']
  if p.get('pending_exit') and market_guard(q,band_for(db,p['symbol'],t.date().isoformat()))['circuit']=='LOWER':
   days=db.query('SELECT COUNT(*) AS n FROM paper_circuit_locks WHERE namespace=? AND strategy=? AND symbol=?',(NS,p['strategy'],p['symbol']))[0]['n'];marked=circuit_haircut(price,days)
   if marked is not None:price=marked
  st.append(('UPDATE paper_positions SET mark_price=?,mark_at=?,updated_at=? WHERE namespace=? AND strategy=? AND symbol=?',(price,q['quote_at'],now().isoformat(),NS,p['strategy'],p['symbol'])))
  written+=1;checked.append({**p,'mark_price':price,'mark_at':q['quote_at']})
 db.batch(st)
 if skipped:
  try:log('marks_skipped',count=skipped,reason='stale_or_future_quote')
  except Exception:pass
 seen=now();threshold=int(CFG.get('position_mark_stale_seconds',180));stale_syms=[];oldest=None
 for p in checked:
  mark=p.get('mark_at');age=None if not mark else (seen-datetime.fromisoformat(mark)).total_seconds()
  if age is None or age>threshold:
   stale_syms.append(p['symbol'])
   if oldest is None or (age is not None and age>oldest):oldest=age
 if stale_syms and au.active(sys.modules[__name__],seen):
  payload={'count':len(stale_syms),'threshold':threshold,'error_code':'position_mark_stale','age_seconds':oldest,'symbols':sorted(set(stale_syms))[:50],'stale':True}
  try:log('position_marks_stale',**payload)
  except Exception:pass
  try:al.emit(sys.modules[__name__],db,'position_marks_stale',outcome='failed',severity='ERROR',**payload)
  except Exception:pass
 report={'status':'ok','fresh_quotes':sum(valid_quote(q,t)[0] for q in quotes.values()),'quotes':len(quotes),'fills':fills,'shadow_fills':shadow_fills,'at_IST':t.isoformat()}
 if sticky:report['session_sticky_skips']=sticky
 db.run('monitor','ok',**report);return report

def monitor(db,api):
 e=sys.modules[__name__];start=time.monotonic()
 with al.scope(e,db,'monitor'):
  al.emit(e,db,'monitor_started',poll_seconds=CFG['poll_seconds'])
  try:log('monitor_started',poll_seconds=CFG['poll_seconds'])
  except Exception:pass
  r=_monitor(db,api)
  duration_ms=round((time.monotonic()-start)*1000)
  al.emit(e,db,'monitor_completed',status=r.get('status'),fills=r.get('fills',0),fresh_quotes=r.get('fresh_quotes',0),duration_ms=duration_ms,poll_seconds=CFG['poll_seconds'])
  try:log('monitor_completed',status=r.get('status'),fills=r.get('fills',0),fresh_quotes=r.get('fresh_quotes',0),duration_ms=duration_ms,poll_seconds=CFG['poll_seconds'])
  except Exception:pass
  return r

def prior_closes(db,symbols,day,chunk=None):
 """Latest positive close strictly before day for each symbol, as {symbol:[{trade_date,close}]} (empty list when none).
 Same row the per-symbol 'ORDER BY trade_date DESC LIMIT 1' lookup returns, fetched in a few round-trips."""
 chunk=chunk or CFG['pnl_prior_close_query_chunk'];out={s:[] for s in symbols}
 for i in range(0,len(symbols),chunk):
  sy=symbols[i:i+chunk];marks=','.join('?'*len(sy))
  for r in db.query('SELECT d.symbol,d.trade_date,d.close FROM daily_ohlcv d JOIN (SELECT symbol,MAX(trade_date) AS td FROM daily_ohlcv WHERE symbol IN ('+marks+') AND trade_date<? AND close>0 GROUP BY symbol) m ON d.symbol=m.symbol AND d.trade_date=m.td WHERE d.close>0',sy+[day]):
   if not out[r['symbol']]:out[r['symbol']]=[{'trade_date':r['trade_date'],'close':r['close']}]
 return out
def pnl(db):
 t=now();day=t.date().isoformat();ps=db.positions();fills=db.query('SELECT * FROM paper_fills WHERE namespace=?',(NS,));today=[x for x in fills if datetime.fromisoformat(x['filled_at']).astimezone(IST).date()==t.date()];realized=sum(x['realized_pnl'] for x in fills);unrealized=0.;unknown=[];stale=[]
 for p in ps:
  if p['mark_price'] is None:unknown.append(p['symbol']);continue
  unrealized+=(p['mark_price']-p['entry_price'])*p['qty']
  if not p['mark_at'] or (t-datetime.fromisoformat(p['mark_at'])).total_seconds()>CFG['quote_max_age_seconds']:stale.append(p['symbol'])
 keys={(p['strategy'],p['symbol']) for p in ps}|{(x['strategy'],x['symbol']) for x in today};daily=0.;missing=[]
 prior=prior_closes(db,sorted({sym for _,sym in keys}),day)
 for strategy,sym in keys:
  pos=next((p for p in ps if p['strategy']==strategy and p['symbol']==sym),None);ff=[x for x in today if x['strategy']==strategy and x['symbol']==sym];endqty=pos['qty'] if pos else 0;startqty=endqty-sum(x['qty'] if x['side']=='BUY' else -x['qty'] for x in ff)
  base=0
  if startqty:
   r=prior.get(sym)
   if not r or r[0]['trade_date']!=str(completed_day(t.replace(hour=0,minute=0,second=0,microsecond=0))):missing.append(sym);continue
   base=startqty*r[0]['close']
  if endqty and pos['mark_price'] is None:missing.append(sym);continue
  daily+=(endqty*pos['mark_price'] if pos else 0)-base+sum(x['cashflow'] for x in ff)
 report={'namespace':NS,'as_of_IST':t.isoformat(),'today_fills':len(today),'open_positions':len(ps),'cumulative_realized_pnl_INR':realized,'latest_known_unrealized_pnl_INR':None if unknown else unrealized,'latest_known_total_pnl_INR':None if unknown else realized+unrealized,'daily_mark_to_market_pnl_INR':None if missing else daily,'realized_on_closures_today_INR':sum(x['realized_pnl'] for x in today),'missing_marks':unknown,'stale_mark_symbols':sorted(set(stale)),'missing_daily_basis_symbols':missing,'daily_formula':'ending marked value - prior-close basis + sell proceeds - buy payments; legacy GROSS before modeled costs','valuation_is_live':is_open(t) and not(stale or unknown),'capital_return_pct':None,'costs_INR':None}
 fin=au.finance(sys.modules[__name__],db);capped=fin['capped_master_ledger']
 report['estimated_finance']=fin;report['costs_INR']=capped['costs_INR'];report['capital_return_pct']=capped['capital_return_pct'];report['headline_pnl_source']='capped_master_ledger';report['headline_net_pnl_paise']=capped['headline_net_pnl_paise'];report['headline_net_pnl_INR']=capped['headline_net_pnl_INR'];report['capped_master_ledger']=capped;report['public_labels']=capped['public_labels']
 db.batch([('INSERT INTO paper_pnl(namespace,day,as_of,report_json) VALUES(?,?,?,?) ON CONFLICT(namespace,day) DO UPDATE SET as_of=excluded.as_of,report_json=excluded.report_json',(NS,day,t.isoformat(),js(report)))]);return report

def init(db):
 al.init(db)
 db.batch([(gd.SCHEMA,())])
 si.init(db)
 pf.init(sys.modules[__name__],db)
 db.batch([(hr.SCHEMA,())])
 stm=[(sql.strip(),()) for sql in (ROOT/'schema.sql').read_text().split(';') if sql.strip()];db.batch(stm);migrate(db);db.batch([('INSERT OR IGNORE INTO paper_meta(namespace,key,value) VALUES(?,?,?)',(NS,'mode','PAPER_ONLY')),('INSERT OR IGNORE INTO paper_meta(namespace,key,value) VALUES(?,?,?)',(NS,'automation_schema_version','2'))]);db.call({'action':'register_policy'});return {'schema':'ready','namespace':NS,'paper_only':True}
def migrate(db):
 cols=db.query('PRAGMA table_info(paper_fills)')
 if cols and not any(c.get('name')=='execution_path' for c in cols):
  db.batch([("ALTER TABLE paper_fills ADD COLUMN execution_path TEXT NOT NULL DEFAULT 'LTP_LEGACY'",())])
 pos=db.query('PRAGMA table_info(paper_positions)')
 if pos and not any(c.get('name')=='pending_exit' for c in pos):
  db.batch([('ALTER TABLE paper_positions ADD COLUMN pending_exit INTEGER NOT NULL DEFAULT 0',()),('ALTER TABLE paper_positions ADD COLUMN pending_exit_since TEXT',())])
 # C6: the untradeable-flags table. Render's migrate path runs at
 # startup, so a deployed C6 gets its table even before any
 # untradeable.ensure() call in that process. Idempotent.
 db.batch([(ut.SCHEMA,())])
SUPERVISION_COMMANDS = ('worker', 'ensure-monitor', 'health', 'preflight', 'ensure-session', 'guardian', 'replay-audit', 'export-logs', 'support', 'sessiond', 'ensure-sessiond', 'record-outages', 'adaptive-eod', 'adaptive-paper-fill', 'retention', 'db-sync')
# The engine worker exits with this code when it stopped for auth
# (paused_auth), so the supervisor can tell an auth loop from any
# other exit; every other worker status exits 0 exactly as before.
# Must match render_app.WORKER_PAUSED_AUTH_EXIT_CODE.
WORKER_PAUSED_AUTH_EXIT_CODE=2
def _worker_exit_code(out):
 """Exit code for the `worker` command (2 on paused_auth, else 0)."""
 if isinstance(out,dict) and out.get('status')=='paused_auth':return WORKER_PAUSED_AUTH_EXIT_CODE
 return 0
READ_ONLY_COMMANDS = ('trades-today', 'status', 'positions', 'pnl', 'charges', 'finance', 'overlap', 'funnel', 'signal-digest', 'evening-digest')

def _ensure_session(e,db):
 """Arm the guardian and (re)start the session daemon, so any supervision call also restores self-recovery."""
 import sessiond as sd
 r=gd.ensure(e,db)
 try:r['sessiond']=sd.ensure(e,db)
 except Exception as ex:r['sessiond']={'status':'unavailable','reason':au.safe_error(ex)}
 return r

def uses_engine_lock(command):
    """Exclusive engine.lock is for mutating market/session work only. Read-only reports, reference-feeds (its own lock), and exit-selftest (its own lock and namespace) do not take it."""
    return command not in SUPERVISION_COMMANDS and command not in READ_ONLY_COMMANDS and command not in ('reference-feeds', 'surveillance-snapshot', 'exit-selftest')

def _db():
 """DB for CLI runs. PAPER_TEST_DATABASE (render/test hook only) points the
 engine at a local SQLite file instead of Turso; it is honoured only when
 PAPER_RUNTIME=render, so a stray value can never redirect the box engine.
 Unset (or on the box) it behaves exactly as before."""
 return DB(os.environ.get('PAPER_TEST_DATABASE')) if rm.is_render() else DB()

# Commands that mutate state and must be refused when another runner is active.
MUTATING_COMMANDS = ('worker', 'scan', 'scan-finalise', 'bootstrap', 'eod', 'revalue-eod',
                     'sync-history', 'monitor-once', 'repair-history',
                     'weekly', 'sessiond', 'guardian', 'ensure-monitor',
                     'ensure-session', 'ensure-sessiond', 'adaptive-eod',
                     'retention', 'db-sync')

def runner_guard(command):
 """Refuse a mutating command when another runner is active (Task 4).

 Returns None when the command may run, or {'status':'runner_not_active'}
 (plus 'reason' for the unreachable-store case). Read-only commands are
 never blocked. The guard is enforced on Render always, and on the box only
 when PAPER_RUNNER_ENFORCE=1. A box process fails open when the store is
 unreachable; a Render process fails closed.
 """
 if command not in MUTATING_COMMANDS:
  return None
 enforce = rm.is_render() or os.environ.get('PAPER_RUNNER_ENFORCE') == '1'
 if not enforce:
  return None
 try:
  import render_lease as rl
  import render_state as rs
  store = rs.open_store_from_env()
  flag = rl.get_active_runner(store, NS)
  if flag == 'render' and not rm.is_render():
   return {'status': 'runner_not_active'}
  if flag != 'render' and rm.is_render():
   return {'status': 'runner_not_active'}
  lease = rl.get_lease(store, NS)
  if lease and int(lease['expires_unix']) > store.server_time():
   mine = os.environ.get('RENDER_OWNER_ID')
   if not mine or lease['owner_id'] != mine:
    return {'status': 'runner_not_active'}
 except Exception as ex:
  if rm.is_render():
   return {'status': 'runner_not_active',
           'reason': 'render_store_unreachable'}
  try:
   log('runner_guard_store_unreachable', error=type(ex).__name__)
  except Exception:
   pass
 return None

def adaptive_eod_cli(session_day=None):
    """Run the adaptive EOD (live/adaptive_runner.py eod) as a subprocess.

    The adaptive runner is not imported: it runs as its own process so its
    run lock, market-hours refusal and memory caps apply, and a runner
    crash cannot take down the engine. The session defaults to today
    (IST). Returns (report_dict, exit_code): the runner's report, and 1
    when the runner failed (non-zero exit or report status FAILED) so the
    supervisor records the failure via exit_code. A SKIPPED report (Track
    A EOD not reconciled by the deadline) is not a failure: exit 0.
    """
    day = session_day or now().date().isoformat()
    # live/ is a sibling of automation/ (repo root and the Render
    # image: the Dockerfile copies live/ to /app/live/ while engine.py
    # lives at /app/automation/paper-trading/engine.py). ROOT is
    # automation/paper-trading, so the runner is two levels up, not
    # one: ROOT.parent / 'live' is automation/live, which does not
    # exist — the 17:45 job spawned against a missing file and the
    # failure was masked (see run_job: a nonzero child exit used to
    # be recorded 'ok').
    runner = ROOT.parent.parent / 'live' / 'adaptive_runner.py'
    if not runner.is_file():
        # Never spawn a missing runner: report FAILED naming the
        # path, so a future path break is visible instead of
        # silently counting as a run.
        return ({'phase': 'eod', 'session_day': day, 'status': 'FAILED',
                 'error': 'adaptive_runner_not_found',
                 'runner': str(runner)}, 1)
    # Inner timeout 1140 s: 60 s under the schedule's timeout_s (1200 s)
    # for adaptive_eod, so a hung runner fails gracefully here (status
    # FAILED / adaptive_eod_timeout) instead of being killed by the
    # supervisor's outer timeout. Measured full job is ~244 s.
    try:
        p = subprocess.run([sys.executable, str(runner), 'eod',
                            '--session', day],
                           capture_output=True, text=True, timeout=1140)
    except subprocess.TimeoutExpired:
        return ({'phase': 'eod', 'session_day': day, 'status': 'FAILED',
                 'error': 'adaptive_eod_timeout'}, 1)
    except OSError as ex:
        # The runner vanished (or cannot start) between the check
        # above and the spawn: same FAILED report, never "ok".
        return ({'phase': 'eod', 'session_day': day, 'status': 'FAILED',
                 'error': 'adaptive_runner_spawn_failed',
                 'runner': str(runner),
                 'spawn_error': type(ex).__name__}, 1)
    try:
        report = json.loads(p.stdout)
    except ValueError:
        try:
            report = json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            report = {'phase': 'eod', 'session_day': day, 'status': 'FAILED',
                      'error': 'adaptive_runner_stdout_not_json',
                      'exit_code': p.returncode,
                      'stderr_tail': p.stderr.strip().splitlines()[-5:]}
    status = str(report.get('status') or '')
    code = 0 if (p.returncode == 0 and
                 (status == 'OK' or status.startswith('SKIPPED'))) else 1
    return (report, code)


def main():
 parser=argparse.ArgumentParser(description='Paper-only Fyers-data/Turso-ledger engine; never broker orders.')
 parser.add_argument('command',choices=['init','probe','bootstrap','scan','scan-finalise','monitor-once','positions','trades-today','pnl','status','worker','ensure-monitor','health','preflight','screen-only','finance','charges','overlap','funnel','eod','weekly','repair-history','ensure-session','guardian','replay-audit','export-logs','support','reference-feeds','surveillance-snapshot','sync-history','exit-selftest','sessiond','ensure-sessiond','record-outages','revalue-eod','adaptive-eod','adaptive-paper-fill','retention','db-sync','signal-digest','evening-digest']);parser.add_argument('--dry-run',action='store_true');parser.add_argument('--send-digest',action='store_true',help='signal-digest/evening-digest only: actually send the digest (default dry-run; SIGNAL_DIGEST_SEND=1 also enables; the schedule passes neither)');parser.add_argument('--live',action='store_true',help='db-sync only: actually write to the sync target DB (default is dry-run)');parser.add_argument('--window-days',type=int,default=3,help='db-sync only: how many days back to copy (1-7, default 3)');parser.add_argument('--ignore-weekly',action='store_true');parser.add_argument('--sync',action='store_true');parser.add_argument('--max-history-requests',type=int,default=20);parser.add_argument('--max-history-seconds',type=int,default=240);parser.add_argument('--session',default=None);parser.add_argument('--historical',action='store_true',help='Revalue a past session from official closes using the ledger as of that day; later fills are excluded, not a reason to refuse.');parser.add_argument('--replace-complete',action='store_true',help='With --historical only: replace an already-complete EOD snapshot when official NSE closes exist for every open symbol. The scheduled 18:00 revalue job does not pass this flag.');parser.add_argument('--format',choices=['jsonl','csv'],default='jsonl');parser.add_argument('--max-events',type=int,default=200000);parser.add_argument('--max-files',type=int,default=20);parser.add_argument('--cleanup-only',action='store_true');parser.add_argument('--keep',action='store_true');parser.add_argument('--max-seconds',type=int,default=1200);parser.add_argument('--max-quotes',type=int,default=40);args=parser.parse_args()
 if not 1<=args.max_history_requests<=1100 or not 1<=args.max_history_seconds<=1080:parser.error('historical repair budget outside safe bounds')
 # retention --dry-run only reads, so the runner guard treats it as read-only.
 # db-sync is the same: a dry run only reads the source, so the guard
 # treats it as read-only; a live run is guarded like any mutating job.
 _db_sync_live = (args.live or os.environ.get('DAILY_DB_SYNC_LIVE') == '1') and not args.dry_run
 _guard_command = args.command
 if args.command == 'retention' and args.dry_run:
  _guard_command = 'retention-dry-run'
 elif args.command == 'db-sync' and not _db_sync_live:
  _guard_command = 'db-sync-dry-run'
 guard = runner_guard(_guard_command)
 if guard is not None:
  print(js(guard));sys.exit(3)
 if args.command in SUPERVISION_COMMANDS:
  # Supervision must remain reachable even while a worker/scan holds engine.lock.
  try:
   db=_db();e=sys.modules[__name__]
   if args.command=='export-logs':
    # The Render audit_export job runs export-logs without --session: default to the latest completed session (calendar rule as repair-history).
    session_day=args.session or completed_day(now()).isoformat()
    if not 1<=args.max_events<=200000:raise ValueError('export_arguments')
    print(js(al.export(e,db,session_day,args.format,args.max_events)))
   elif args.command=='replay-audit':
    if not 1<=args.max_files<=1000:raise ValueError('replay_arguments')
    print(js(al.replay(e,db,args.max_files)))
   elif args.command=='support':
    print(js(sa.run_cli(e,db,args.session)))
   elif args.command=='retention':
    # Item 8 (Turso read budget): weekly, after hours, paper_v2 only; archive before delete.
    import retention as rt
    with al.scope(e,db,args.command):print(js(rt.run_cli(e,db,dry_run=args.dry_run,ignore_weekly=args.ignore_weekly)))
   elif args.command=='db-sync':
    # Daily DB sync (live DB -> DB1): dry-run by default; live only
    # with --live or DAILY_DB_SYNC_LIVE=1. It never writes the source
    # DB and never reads the target; see daily_db_sync.py. The db
    # handle above is the source DB, opened read-only by this job.
    import daily_db_sync as dds
    _sync_argv = ['--window-days', str(args.window_days)]
    if _db_sync_live:
     _sync_argv.append('--live')
    report, code = dds.run_cli(argv=_sync_argv, env=os.environ)
    print(js(report))
    # Last line = compact summary: survives the supervisor's
    # 2000-char stdout tail that truncated the error code away
    # on 21-22 Dec 2026 (see daily_db_sync.report_summary).
    print(js({'db_sync_summary': dds.report_summary(report)}))
    if code:
     sys.exit(code)
   elif args.command=='adaptive-eod':
    report, code = adaptive_eod_cli(args.session)
    print(js(report))
    if code:
     sys.exit(1)
   elif args.command=='adaptive-paper-fill':
    # Adaptive paper morning fill (VVS 2026-12-23, Rs15k/stock x17,
    # simulated only, namespace adaptive_paper_v1, never broker/paper_v2).
    # Gate ADAPTIVE_PAPER_LIVE=1 checked in wiring; schedule enabled.
    sys.path.insert(0, str(ROOT.parent.parent / 'live'))
    import adaptive_paper_wiring as _apw
    _api = MarketData()
    # Cold-start child: wait out the budget restart-safety latch
    # in-process (bounded by config) instead of exiting 1 and
    # re-latching on every supervisor retry (24 Dec 2026).
    _quote_fn = lambda symbols: quotes_waiting_out_restart_latch(_api, symbols)
    print(js(_apw.run_wired_fill(db, args.session or now().date().isoformat(), _quote_fn)))
   else:
    if rm.is_render() and args.command in ('guardian', 'sessiond',
                                           'ensure-session', 'ensure-sessiond'):
     # Render mode: the supervisor replaces the box session daemon and
     # guardian, so these box daemons must never start on Render. (They
     # also open log/lock files under e.ROOT/'logs', which does not exist
     # in a bare tree or a Render container.)
     print(js({'paper_only': True, 'status': 'disabled',
               'command': args.command, 'reason': 'render_mode'}))
     return
    import sessiond as sd
    fn={'worker':au.worker,'ensure-monitor':au.ensure_monitor,'health':au.health,'preflight':au.preflight,'ensure-session':_ensure_session,'guardian':gd.run,'sessiond':sd.run,'ensure-sessiond':sd.ensure,'record-outages':au.record_outages}[args.command]
    with al.scope(e,db,args.command):
     out=fn(e,db);print(js(out))
    if args.command=='worker':
     code=_worker_exit_code(out)
     if code:sys.exit(code)
  except Exception as ex:
   print(js({'status':'failed','error':au.safe_error(ex),'paper_only':True}));sys.exit(1)
  return
 if not uses_engine_lock(args.command):
  # Read-only reports (and reference-feeds, which has its own lock) must not contend with the worker or the 08:45 scan.
  try:
   db=_db();e=sys.modules[__name__]
   if args.command=='reference-feeds':
    with al.scope(e,db,args.command):
     out=refresh_reference(db,reference_day(now()));log('command_completed',command=args.command,namespace=NS);print(js(out))
   elif args.command=='surveillance-snapshot':
    with al.scope(e,db,args.command):
     out=rf.capture_evening_snapshot(e,db,dry_run=bool(args.dry_run));log('command_completed',command=args.command,namespace=NS);print(js(out))
   elif args.command=='exit-selftest':
    if not 1<=args.max_seconds<=1800 or not 1<=args.max_quotes<=80:raise ValueError('exit_selftest_bounds')
    out=xst.cli(e,db,args);log('command_completed',command=args.command,namespace=xst.TEST_NS);print(js(out))
   else:
    if args.command=='positions':out=db.positions()
    elif args.command=='trades-today':out=[x for x in db.query('SELECT * FROM paper_fills WHERE namespace=? ORDER BY id',(NS,)) if datetime.fromisoformat(x['filled_at']).astimezone(IST).date()==now().date()]
    elif args.command=='pnl':out=pnl(db)
    elif args.command=='status':out={'paper_only':True,'namespace':NS,'market_open':is_open(now()),'calendar_valid_through':CFG['calendar_valid_through'],'last_runs':db.query('SELECT kind,at,status,details_json FROM paper_runs WHERE namespace=? ORDER BY id DESC LIMIT 5',(NS,)),'pending':db.query("SELECT * FROM paper_signals WHERE namespace=? AND status='pending'",(NS,)),'pnl':pnl(db)}
    elif args.command=='finance':out=au.finance(e,db)
    elif args.command=='charges':out=db.query('SELECT fill_id,day,strategy,symbol,side,policy_version,components_json,total_paise FROM paper_fill_costs WHERE namespace=? ORDER BY fill_id',(NS,))
    elif args.command=='overlap':out=au.overlap(e,db)
    elif args.command=='funnel':out=au.funnel(e,db)
    elif args.command in ('signal-digest','evening-digest'):
     # WP-4/W53 JM-1 digests: dry-run unless --send-digest is passed
     # or SIGNAL_DIGEST_SEND=1 (VVS flips it on Render; the 09:15 /
     # 18:15 schedule jobs pass neither, so default is no send).
     import signal_digest as _sd
     _send=bool(args.send_digest) or _sd.digest_send_enabled()
     _sender=_sd.i22_sender(db,NS) if _send else None
     if args.command=='evening-digest':
      out=_sd.run_evening_digest_job(db.query,NS,now=now(),send=_send,sender=_sender)
     else:
      out=_sd.run_digest_job(db.query,NS,now=now(),send=_send,sender=_sender)
    else:raise ValueError('unknown_read_only_command')
    print(js(out))
  except Exception as ex:
   print(js({'status':'failed','error':au.safe_error(ex),'paper_only':True}));sys.exit(1)
  return
 with (rm.state_path(ROOT,'engine.lock')).open('a+') as lock:
  try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:print(js({'status':'another_engine_command_running'}));sys.exit(75)
  db=_db()
  audit_scope=al.scope(sys.modules[__name__],db,args.command) if args.command!='init' else contextlib.nullcontext()
  try:
   with audit_scope:
    if args.command=='init':out=init(db)
    elif args.command=='probe':
     api=MarketData();t=now();out={'paper_only':True,'market_open':is_open(t),'at_IST':t.isoformat(),'orders_sent_to_broker':0,'token_refreshed':False,'fyers_budget':None}
     try:
      q=api.quotes(['RELIANCE-EQ']);t=now();audit_quotes(db,q,t)
      out.update({'status':'ok','quotes':q,'acceptance':{k:valid_quote(v,t) for k,v in q.items()},'token_refreshed':api.refreshed,'fyers_budget':api.budget_snapshot()})
      db.run('probe','ok',**out)
     except RuntimeError as ex:
      reason=au.safe_error(ex)
      status='fyers_rate_limited' if 'rate_limit' in reason else ('fyers_budget_exhausted' if 'budget' in reason else 'failed')
      out.update({'status':status,'error':reason,'token_refreshed':api.refreshed,'fyers_budget':api.budget_snapshot(),'lockout_or_rate_limit':status=='fyers_rate_limited'})
      db.run('probe',status,**out)
    elif args.command=='repair-history':out=hr.repair(sys.modules[__name__],db,MarketData(),completed_day(now()),budget=args.max_history_requests,deadline_seconds=args.max_history_seconds,progress=str(rm.state_path(ROOT,'out/history-repair-progress.json')))
    elif args.command in ['bootstrap','scan','screen-only']:out=scan(db,MarketData(),args.sync,args.command=='bootstrap',args.command=='screen-only')
    elif args.command=='scan-finalise':out=scan_finalise(db,MarketData())
    elif args.command=='sync-history':out=sync_history(db,MarketData())
    elif args.command=='monitor-once':
     out=monitor(db,MarketData())
     if au.active(sys.modules[__name__],now()):out['pnl']=pnl(db)
     else:out['snapshot_skipped_market_closed']=True
    elif args.command=='eod':out=au.eod(sys.modules[__name__],db)
    elif args.command=='revalue-eod':
     # The Render revalue job runs revalue-eod without --session: default to the latest completed session (as export-logs);
     # revalue_eod's own guards (completed session, no ledger change after it, no complete snapshot) still apply.
     # --historical is opt-in and requires --session: it values the book as of that day so a later fill does not block a past-session official-close backfill.
     # --replace-complete is valid only with --historical and is never passed by the scheduled job.
     if args.replace_complete and not args.historical:
      out={'status':'replace_complete_needs_historical','written':False}
     elif args.historical and not args.session:
      out={'status':'historical_revalue_needs_session','written':False}
     else:
      out=au.revalue_eod(sys.modules[__name__],db,args.session or completed_day(now()).isoformat(),historical=args.historical,replace_complete=args.replace_complete,dry_run=args.dry_run)
    elif args.command=='weekly':out=au.weekly(sys.modules[__name__],db)
    log('command_completed',command=args.command,namespace=NS)
    print(js(out))
   if args.command=='eod' and isinstance(out,dict):
    try:al.ensure_daily_export(sys.modules[__name__],db,str(now().date()),force=True)
    except Exception:pass
  except Exception as e:
   # Exception contents can contain remote request details; only vetted internal error labels exposed.
   reason=au.safe_error(e);log('command_failed',command=args.command,error=reason)
   try:db.run(args.command,'failed',error=reason)
   except Exception:pass
   print(js({'status':'failed','error':reason,'paper_only':True}));sys.exit(1)
if __name__=='__main__':main()
