import React from 'react';import {it,expect,vi,afterEach,describe} from 'vitest';import {render,act,cleanup} from '@testing-library/react';
import App from '../src/App';import {inMarketHoursIST,autoRefreshAllowed} from '../src/refreshPolicy';
// Turso read budget: the five-minute auto-refresh only runs while the tab is
// visible and the NSE cash session (09:15-15:30 IST, Mon-Fri) is open.
afterEach(()=>{cleanup();vi.useRealTimers();vi.unstubAllGlobals();Object.defineProperty(document,'hidden',{configurable:true,get:()=>false});});
const IST=s=>new Date(s+'+05:30');
describe('market-hours window',()=>{
 it('is open 09:15-15:30 IST on weekdays only',()=>{
  expect(inMarketHoursIST(IST('2026-11-30T09:14:59'))).toBe(false);expect(inMarketHoursIST(IST('2026-11-30T09:15:00'))).toBe(true);
  expect(inMarketHoursIST(IST('2026-11-30T15:29:59'))).toBe(true);expect(inMarketHoursIST(IST('2026-11-30T15:30:00'))).toBe(false);
  expect(inMarketHoursIST(IST('2026-11-28T11:00:00'))).toBe(false);expect(inMarketHoursIST(IST('2026-11-29T11:00:00'))).toBe(false);
 });
 it('a hidden tab never auto-refreshes',()=>{expect(autoRefreshAllowed(IST('2026-11-30T11:00:00'),{hidden:true})).toBe(false);expect(autoRefreshAllowed(IST('2026-11-30T11:00:00'),{hidden:false})).toBe(true);});
});
async function mountApp(at,hidden=false){
 vi.useFakeTimers();vi.setSystemTime(at);Object.defineProperty(document,'hidden',{configurable:true,get:()=>hidden});
 const live={readAt:new Date().toISOString(),totals:{filledOrders:0,closedTrades:0,todayFills:0,openPositions:0,realized:0,unrealized:0,total:0,daily:null,staleMarks:0,missingMarks:0,pendingSignals:0},market:{label:'NSE session closed'},coverage:{watermarks:1,excluded_bars:0},lastRuns:[],positions:[],performance:[],recentSignals:[],recentFills:[],dailyHistory:[],latestSnapshot:null};
 const fetcher=vi.fn(async url=>({ok:true,json:async()=>(url==='/api/dashboard'||url==='/api/dashboard?refresh=1')?live:{strategies:[],caveats:[],verification:[]}}));vi.stubGlobal('fetch',fetcher);
 await act(async()=>{window.location.hash='journal';render(<App/>);});
 const calls=()=>fetcher.mock.calls.filter(c=>c[0]==='/api/dashboard'||c[0]==='/api/dashboard?refresh=1').length;calls.fetcher=fetcher;return calls;
}
it('auto-refreshes every five minutes in market hours with the tab visible, without bypassing caches',async()=>{const calls=await mountApp(IST('2026-11-30T10:30:00'));expect(calls()).toBe(1);await act(async()=>{await vi.advanceTimersByTimeAsync(300000);});expect(calls()).toBe(2);expect(calls.fetcher.mock.calls.some(c=>String(c[0]).includes('refresh=1')||c[1]?.cache==='no-store')).toBe(false);});
it('does not auto-refresh while the tab is hidden',async()=>{const calls=await mountApp(IST('2026-11-30T10:30:00'),true);await act(async()=>{await vi.advanceTimersByTimeAsync(900000);});expect(calls()).toBe(1);});
it('does not auto-refresh outside market hours or at weekends',async()=>{const calls=await mountApp(IST('2026-11-30T18:30:00'));await act(async()=>{await vi.advanceTimersByTimeAsync(900000);});expect(calls()).toBe(1);cleanup();vi.useRealTimers();
 const sat=await mountApp(IST('2026-11-28T11:00:00'));await act(async()=>{await vi.advanceTimersByTimeAsync(900000);});expect(sat()).toBe(1);});
import Portal from '../src/portal/Portal';
async function mountPortal(at,hidden=false){
 vi.useFakeTimers();vi.setSystemTime(at);Object.defineProperty(document,'hidden',{configurable:true,get:()=>hidden});vi.stubGlobal('scrollTo',vi.fn());
 const fetcher=vi.fn(async()=>({ok:false,json:async()=>({error:{message:'offline in test'}})}));vi.stubGlobal('fetch',fetcher);
 window.history.replaceState(null,'','/paper');await act(async()=>{render(<Portal/>);});
 return ()=>fetcher.mock.calls.filter(c=>String(c[0]).startsWith('/api/dashboard?')&&String(c[0]).includes('view=overview')).length;
}
describe('portal auto-refresh',()=>{
 afterEach(()=>window.history.replaceState(null,'','/'));
 it('refreshes the overview every five minutes in market hours',async()=>{const calls=await mountPortal(IST('2026-11-30T10:30:00'));const first=calls();expect(first).toBeGreaterThan(0);await act(async()=>{await vi.advanceTimersByTimeAsync(300000);});expect(calls()).toBe(first+1);});
 it('skips the timer refresh when hidden or after the close',async()=>{
  const hidden=await mountPortal(IST('2026-11-30T10:30:00'),true);const h0=hidden();await act(async()=>{await vi.advanceTimersByTimeAsync(900000);});expect(hidden()).toBe(h0);cleanup();vi.useRealTimers();
  const late=await mountPortal(IST('2026-11-30T16:00:00'));const l0=late();await act(async()=>{await vi.advanceTimersByTimeAsync(900000);});expect(late()).toBe(l0);
 });
});
