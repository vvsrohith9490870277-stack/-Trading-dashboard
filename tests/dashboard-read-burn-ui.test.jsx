import React from 'react';import {afterEach,beforeEach,describe,it,expect,vi} from 'vitest';import {render,screen,cleanup,waitFor,renderHook} from '@testing-library/react';
import Beginner,{resetHistoryCache} from '../src/Beginner';
import {useDashboard} from '../src/portal/data';
import {useAutomation} from '../src/useAutomation';
import {refreshToken} from '../src/refreshToken';

// Turso read budget (fix/dashboard-read-burn): rendering the open-positions
// list must not fire one history request per card. History loads as a
// single batched request and routine refreshes reuse the cache.
const SYMBOLS=Array.from({length:11},(_,i)=>`SYM${i}-EQ`);
const positionRows=[...SYMBOLS.map((symbol,i)=>({strategy:1+(i%7),symbol,qty:10,entry_price:100,mark_price:101,mark_stale:false,mark_at:'2026-11-14T10:00:00+05:30',unrealized_pnl:10,entry_at:'2026-11-10T09:15:00+05:30'})),
 // Same stock held by a second strategy: still one batched history load.
 {strategy:6,symbol:'SYM0-EQ',qty:5,entry_price:99,mark_price:101,mark_stale:false,mark_at:'2026-11-14T10:00:00+05:30',unrealized_pnl:10,entry_at:'2026-11-11T09:15:00+05:30'}];
const live={readAt:'2026-11-14T10:00:00+05:30',signalsToday:0,market:{open:true,label:'NSE session open'},
 totals:{openPositions:12,pendingSignals:0,staleMarks:0,total:120},cappedLedger:{headline_net_pnl_paise:null},
 closedStats:{count:0,winRate:null,averageHoldDays:null,matchedClosures:0},
 lastRuns:[],recentSignals:[],dailyHistory:[],demoTrades:[]};
function stubFetch(){
 const fetcher=vi.fn(async url=>{
  const u=String(url);
  if(u.includes('view=positions'))return {ok:true,json:async()=>({rows:positionRows,total:12})};
  if(u.includes('view=history-batch')){
   const symbols=decodeURIComponent(u.split('symbols=')[1]).split(',');
   return {ok:true,json:async()=>({rowsBySymbol:Object.fromEntries(symbols.map(s=>[s,[{quote_at:'2026-11-14T09:59:00+05:30',price:100},{quote_at:'2026-11-14T10:00:00+05:30',price:101}]]))})};
  }
  if(u.includes('view=toppicks-performance'))return {ok:true,json:async()=>({note:'Information only.',returns_label:'gross, price move only',days:[],summary:[]})};
  if(u.includes('view=toppicks'))return {ok:true,json:async()=>({available:true,bar_date:'2026-11-13',rows:[]})};
  if(u.includes('view=results-2week'))return {ok:true,json:async()=>({summary:{total_pnl:0,fills:0,closed:0,open:0,wins:0,losses:0,win_rate:null,best:null,worst:null,per_strategy:[]},rows:[],window:{title:'31 Oct – 13 Nov',start:'2026-10-31',end:'2026-11-13'}})};
  return {ok:true,json:async()=>({rows:[]})};
 });
 vi.stubGlobal('fetch',fetcher);return fetcher;
}
const historyCalls=fetcher=>fetcher.mock.calls.filter(([u])=>String(u).includes('view=history'));
describe('open positions history fan-out',()=>{
 beforeEach(()=>resetHistoryCache());
 afterEach(()=>{cleanup();vi.unstubAllGlobals();});
 it('mounting 12 position cards fires one batched history request, refresh fires none',async()=>{
  const fetcher=stubFetch();
  const {rerender}=render(<Beginner live={live} error="" refreshKey={0}/>);
  await screen.findAllByText('SYM0');
  await waitFor(()=>expect(document.querySelectorAll('.position-card')).toHaveLength(12));
  await waitFor(()=>expect(historyCalls(fetcher)).toHaveLength(1));
  const [url,options]=historyCalls(fetcher)[0];
  expect(String(url)).toContain('view=history-batch');
  expect(String(url)).not.toContain('refresh=1');
  expect(options?.cache).not.toBe('no-store');
  // Every distinct symbol is in the single batch; no per-card requests.
  expect(decodeURIComponent(String(url).split('symbols=')[1]).split(',').sort()).toEqual([...SYMBOLS].sort());
  expect(fetcher.mock.calls.some(([u])=>String(u).includes('view=history&symbol='))).toBe(false);
  // Sparklines render from the batched payload.
  await waitFor(()=>expect(document.querySelectorAll('.spark-real')).toHaveLength(12));
  // A routine five-minute refresh reuses the history cache: positions
  // refetch (live marks), history does not.
  rerender(<Beginner live={live} error="" refreshKey={refreshToken(1,false)}/>);
  await waitFor(()=>expect(fetcher.mock.calls.filter(([u])=>String(u).includes('view=positions'))).toHaveLength(2));
  expect(historyCalls(fetcher)).toHaveLength(1);
  // Mount and timer positions loads are automatic: no cache bypass.
  for(const [u,o] of fetcher.mock.calls.filter(([u])=>String(u).includes('view=positions'))){
   expect(String(u)).not.toContain('refresh=1');expect(o?.cache).not.toBe('no-store');
  }
 });
 it('manual Refresh sends refresh=1/no-store; the next timer poll does not',async()=>{
  const fetcher=stubFetch();
  const {rerender}=render(<Beginner live={live} error="" refreshKey={refreshToken(0,false)}/>);
  await screen.findAllByText('SYM0');
  await waitFor(()=>expect(historyCalls(fetcher)).toHaveLength(1));
  const before=fetcher.mock.calls.length;
  rerender(<Beginner live={live} error="" refreshKey={refreshToken(1,true)}/>);
  await waitFor(()=>expect(fetcher.mock.calls.slice(before).filter(([u])=>String(u).includes('view=positions'))).toHaveLength(1));
  const manualCalls=fetcher.mock.calls.slice(before).filter(([u])=>/view=(positions|toppicks|results-2week|history-batch)/.test(String(u)));
  expect(manualCalls.length).toBeGreaterThan(0);
  for(const [u,o] of manualCalls){expect(String(u)).toContain('refresh=1');expect(o?.cache).toBe('no-store');}
  const afterManual=fetcher.mock.calls.length;
  rerender(<Beginner live={live} error="" refreshKey={refreshToken(2,false)}/>);
  await waitFor(()=>expect(fetcher.mock.calls.slice(afterManual).filter(([u])=>String(u).includes('view=positions'))).toHaveLength(1));
  for(const [u,o] of fetcher.mock.calls.slice(afterManual)){
   expect(String(u)).not.toContain('refresh=1');expect(o?.cache).not.toBe('no-store');
  }
 });
 it('useDashboard/useAutomation: manual token bypasses caches, mount/timer tokens do not',async()=>{
  const fetcher=vi.fn(async()=>({ok:true,json:async()=>({available:true,rows:[],total:0})}));vi.stubGlobal('fetch',fetcher);
  const dash=renderHook(({token})=>useDashboard({view:'overview'},token),{initialProps:{token:refreshToken(0,false)}});
  await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(1));
  expect(String(fetcher.mock.calls[0][0])).not.toContain('refresh=1');
  expect(fetcher.mock.calls[0][1]?.cache).not.toBe('no-store');
  dash.rerender({token:refreshToken(1,true)});
  await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(2));
  expect(String(fetcher.mock.calls[1][0])).toContain('refresh=1');
  expect(fetcher.mock.calls[1][1]?.cache).toBe('no-store');
  dash.rerender({token:refreshToken(2,false)});
  await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(3));
  expect(String(fetcher.mock.calls[2][0])).not.toContain('refresh=1');
  expect(fetcher.mock.calls[2][1]?.cache).not.toBe('no-store');
  dash.unmount();
  fetcher.mockClear();
  const auto=renderHook(({token})=>useAutomation('scan',token),{initialProps:{token:refreshToken(0,false)}});
  await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(1));
  expect(String(fetcher.mock.calls[0][0])).not.toContain('refresh=1');
  auto.rerender({token:refreshToken(1,true)});
  await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(2));
  expect(String(fetcher.mock.calls[1][0])).toContain('refresh=1');
  expect(fetcher.mock.calls[1][1]?.cache).toBe('no-store');
  auto.rerender({token:refreshToken(2,false)});
  await waitFor(()=>expect(fetcher).toHaveBeenCalledTimes(3));
  expect(String(fetcher.mock.calls[2][0])).not.toContain('refresh=1');
  expect(fetcher.mock.calls[2][1]?.cache).not.toBe('no-store');
  auto.unmount();
 });
 it('routine top-picks loads do not bypass caches',async()=>{
  const fetcher=stubFetch();
  render(<Beginner live={live} error="" refreshKey={0}/>);
  await screen.findByText('One top pick per strategy');
  const routine=fetcher.mock.calls.filter(([u])=>/view=(toppicks|toppicks-performance|results-2week|history-batch)/.test(String(u)));
  expect(routine.length).toBeGreaterThan(0);
  for(const [u,o] of routine){expect(String(u)).not.toContain('refresh=1');expect(o?.cache).not.toBe('no-store');}
 });
});
