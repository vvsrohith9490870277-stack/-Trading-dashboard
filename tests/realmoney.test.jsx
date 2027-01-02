// N7 real-money tab: server normaliser over the N6 evening-report
// stub shape (origin/feat/rm-evening-job GET /realmoney/latest), the
// ?view=latest API route, and the read-only tab rendering.
import React from 'react';
import {readFileSync} from 'node:fs';
import {afterEach,describe,expect,it,vi} from 'vitest';
import {cleanup,render,screen} from '@testing-library/react';
import RealMoney from '../src/RealMoney';
import {normaliseRealMoney,readRealMoney,staleness,tradingDaysBetween} from '../server/realmoney-read.mjs';
import {createHandler} from '../api/realmoney.js';

const ok=result=>({status:'ok',result});
const stub=(generatedAt='2027-01-01T19:15:00+05:30')=>({status:'ok',generated_at:generatedAt,generated_at_ist:'2027-01-01 19:15:00 IST',report:{
 module:'evening_report',generated_at:generatedAt,generated_at_ist:'2027-01-01 19:15:00 IST',
 session_date:'2027-01-01',next_session:'2027-01-04',read_only:true,section_errors:[],
 sections:{
  no_trade_gate_next_session:ok({module:'no_trade_gate',session_date:'2027-01-04',decision:'NO_TRADE',reasons:['regime_not_bullish','sev1_open'],unverified:['asm_gsm_unverified'],checks:{regime:{ok:false,reason:'regime_not_bullish'},sev1:{ok:false,reason:'sev1_open'},bars:{ok:true,reason:null}}}),
  exit_risk_top_picks:ok({top_picks:[{symbol:'AAA',bar_date:'2027-01-01',rank:1,source:'adaptive_top_picks'},{symbol:'BBB',bar_date:'2027-01-01',rank:2,source:'adaptive_top_picks'}],
   verdicts:[{symbol:'AAA',decision:'PASS',reasons:[],flags:[],warnings:[]},{symbol:'BBB',decision:'REJECT',reasons:['circuit_hits_2_in_20','results_within_5_sessions'],flags:['UNVERIFIED'],warnings:['low_liquidity']}]}),
  go_no_go:ok({module:'go_no_go',decision:'NO_GO',failing_items:['expectancy_ci_lower_bound_not_above_zero','does_not_beat_fd','does_not_beat_nifty50'],unverified:['nifty_return_unverified'],trades:42,expectancy_after_costs_rs:38.5,expectancy_ci95_rs:[-12.25,91.75],total_costs_rs:4200,period:{start:'2026-07-01',end:'2027-01-01'},capital_base_rs:12500,strategy_return_pct:4.2,fd_return_pct:3.45,fd_annual_rate_pct:7,nifty50_return_pct:6.1,
   cost_hurdle_table:[{ticket_inr:10000,round_trip_cost_rs:87.4,min_move_pct_to_break_even:0.874},{ticket_inr:15000,round_trip_cost_rs:112.9,min_move_pct_to_break_even:0.753}]}),
  shadow_tracker:ok({module:'shadow_tracker',stage:1,paused:false,completed_trades:6,cumulative_pnl_rs:-412.5,total_open_risk_cap_inr:300,fill_gap_limit_pct:0.5,average_fill_gap_pct:0.62,missed_stops:0,overrides:1,unverified:[],trades:[{symbol:'CCC',exit_date:null,planned_risk_rs:175}],pause_events:[]}),
  fill_log:ok({module:'fill_log',fills:3,mean_slippage_bps:8.2,average_fill_gap_pct:0.62,fill_gap_limit_pct:0.5,fill_gap_within_limit:false,unverified:[]}),
 }}});

afterEach(()=>{cleanup();vi.unstubAllGlobals();});

describe('realmoney staleness',()=>{
 it('counts weekday sessions and flags >1 trading day stale',()=>{
  expect(tradingDaysBetween('2027-01-01','2027-01-04')).toBe(1); // Fri -> Mon
  expect(tradingDaysBetween('2027-01-01','2027-01-05')).toBe(2); // Fri -> Tue
  expect(staleness('2027-01-01T19:15:00+05:30',new Date('2027-01-04T08:00:00+05:30'))).toEqual({trading_days_old:1,stale:false});
  expect(staleness('2027-01-01T19:15:00+05:30',new Date('2027-01-05T08:00:00+05:30'))).toEqual({trading_days_old:2,stale:true});
  expect(staleness(null,new Date())).toEqual({trading_days_old:null,stale:true});
 });
});

describe('realmoney normaliser',()=>{
 it('maps tomorrow gate, candidates, go/no-go, shadow and fill gap',()=>{
  const d=normaliseRealMoney(stub(),new Date('2027-01-04T08:00:00+05:30'));
  expect(d.available).toBe(true);expect(d.stale).toBe(false);expect(d.next_session).toBe('2027-01-04');
  expect(d.tomorrow.decision).toBe('NO_TRADE');
  expect(d.tomorrow.reasons).toEqual(['regime_not_bullish','sev1_open']);
  expect(d.tomorrow.checks).toContainEqual({name:'bars',ok:true,reason:null});
  expect(d.candidates[1]).toMatchObject({symbol:'BBB',rank:2,decision:'REJECT',reasons:['circuit_hits_2_in_20','results_within_5_sessions']});
  expect(d.go_no_go.decision).toBe('NO_GO');
  expect(d.go_no_go.failing_items).toContain('expectancy_ci_lower_bound_not_above_zero');
  expect(d.go_no_go.expectancy_ci95_rs).toEqual([-12.25,91.75]);
  expect(d.go_no_go.cost_hurdle_table[0]).toEqual({ticket_inr:10000,round_trip_cost_rs:87.4,min_move_pct_to_break_even:0.874});
  expect(d.shadow).toMatchObject({stage:1,cumulative_loss_rs:412.5,pause_loss_inr:750,open_risk_rs:175,open_risk_reported:true,total_open_risk_cap_inr:300});
  expect(d.fill_gap).toMatchObject({average_fill_gap_pct:0.62,fill_gap_limit_pct:0.5,within_limit:false,fills:3});
 });
 it('never invents open risk or a report that does not exist',()=>{
  const s=stub();s.report.sections.shadow_tracker.result.trades=[{symbol:'CCC',exit_date:'2027-01-01',planned_risk_rs:175}];
  const d=normaliseRealMoney(s,new Date('2027-01-04T08:00:00+05:30'));
  expect(d.shadow.open_risk_rs).toBeNull();expect(d.shadow.open_risk_reported).toBe(false);
  expect(normaliseRealMoney({status:'not_available',reason:'realmoney_report_not_generated_yet',generated_at:null,report:null}))
   .toMatchObject({available:false,reason:'realmoney_report_not_generated_yet',stale:true});
 });
 it('surfaces section errors instead of dropping them',()=>{
  const s=stub();s.report.sections.go_no_go={status:'error',error:'RuntimeError: boom'};s.report.section_errors=['go_no_go'];
  const d=normaliseRealMoney(s,new Date('2027-01-04T08:00:00+05:30'));
  expect(d.section_errors).toContain('go_no_go');expect(d.go_no_go.decision).toBeNull();expect(d.go_no_go.error).toContain('boom');
 });
});

describe('realmoney reader + api route',()=>{
 const res=(status,body)=>({status,ok:status>=200&&status<300,text:async()=>typeof body==='string'?body:JSON.stringify(body)});
 it('GETs only /realmoney/latest on the Render base',async()=>{
  const calls=[];const fetchImpl=async(url,opts)=>{calls.push([url,opts.method]);return res(200,stub());};
  const d=await readRealMoney({fetchImpl,env:{},now:new Date('2027-01-04T08:00:00+05:30')});
  expect(calls).toEqual([['https://signal-atlas-paper.onrender.com/realmoney/latest','GET']]);
  expect(d.available).toBe(true);
 });
 it('maps upstream 404 and network failure to honest unavailable',async()=>{
  expect(await readRealMoney({fetchImpl:async()=>res(404,{status:'not_available',reason:'realmoney_report_not_generated_yet',report:null}),env:{}}))
   .toMatchObject({available:false,reason:'realmoney_report_not_generated_yet'});
  expect(await readRealMoney({fetchImpl:async()=>{throw new Error('down');},env:{}}))
   .toMatchObject({available:false,reason:'realmoney_upstream_unreachable'});
  expect(await readRealMoney({fetchImpl:async()=>res(200,stub()),env:{REALMONEY_RENDER_BASE_URL:'http://evil.example'}}))
   .toMatchObject({available:false,reason:'realmoney_base_url_invalid'});
 });
 it('route is GET-only and view=latest only',async()=>{
  const run=async(req)=>{const out={headers:{}};const r={setHeader:(k,v)=>{out.headers[k]=v;},status:c=>{out.code=c;return r;},json:b=>{out.body=b;return out;}};await createHandler(async()=>({available:true}))(req,r);return out;};
  expect((await run({method:'POST',query:{}})).code).toBe(405);
  expect((await run({method:'GET',query:{view:'history'}})).code).toBe(400);
  const okRes=await run({method:'GET',query:{view:'latest'}});
  expect(okRes.code).toBe(200);expect(okRes.headers['Cache-Control']).toContain('s-maxage=300');
 });
});

describe('realmoney tab UI',()=>{
 it('shows NO_TRADE reasons, rejections, failing proof, caps and stale badge',async()=>{
  const payload=normaliseRealMoney(stub(),new Date('2027-01-06T08:00:00+05:30')); // 3 trading days old
  vi.stubGlobal('fetch',vi.fn(async()=>({ok:true,json:async()=>payload})));
  render(<RealMoney refreshKey={1}/>);
  expect(await screen.findByText(/Tomorrow: NO_TRADE/)).toBeTruthy();
  expect(screen.getByText(/Stale · 3 trading day\(s\) old/)).toBeTruthy();
  expect(screen.getByText(/2027-01-01 19:15:00 IST/)).toBeTruthy();
  expect(screen.getAllByText(/Regime not bullish/).length).toBeGreaterThan(0);
  expect(screen.getByText('BBB')).toBeTruthy();
  expect(screen.getByText(/Circuit hits 2 in 20/)).toBeTruthy();
  expect(screen.getByText(/Go \/ no-go: NO_GO/)).toBeTruthy();
  expect(screen.getByText(/Expectancy ci lower bound not above zero/)).toBeTruthy();
  expect(screen.getByText(/4\.20% vs 3\.45%/)).toBeTruthy();
  expect(screen.getByText(/4\.20% vs 6\.10%/)).toBeTruthy();
  expect(screen.getByText(/0\.87%/)).toBeTruthy(); // cost hurdle min move
  expect(screen.getByText(/₹412\.50 \/ ₹750\.00/)).toBeTruthy(); // cum loss vs 750
  expect(screen.getByText(/₹175\.00 \/ ₹300\.00/)).toBeTruthy(); // open risk vs 300
  expect(screen.getByText(/0\.62%/)).toBeTruthy(); // fill gap
  expect(screen.getByText(/Limit 0\.50%/)).toBeTruthy();
  expect(screen.getByText(/never a buy instruction/)).toBeTruthy();
 });
 it('shows the not-generated state without inventing numbers',async()=>{
  vi.stubGlobal('fetch',vi.fn(async()=>({ok:true,json:async()=>({available:false,reason:'realmoney_report_not_generated_yet',stale:true})})));
  render(<RealMoney refreshKey={1}/>);
  expect(await screen.findByText(/No evening report yet/)).toBeTruthy();
  expect(screen.queryByText(/Tomorrow:/)).toBeNull();
 });
 it('is wired into App navigation as #real-money',()=>{
  const app=readFileSync('src/App.jsx','utf8');
  expect(app).toContain("import('./RealMoney')");
  expect(app).toContain("window.location.hash='real-money'");
  expect(app).toContain("tab==='realmoney'");
 });
});
