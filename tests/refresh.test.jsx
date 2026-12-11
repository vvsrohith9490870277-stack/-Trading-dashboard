import React from 'react';import {it,expect,vi,afterEach} from 'vitest';import {render,screen,fireEvent,act,cleanup} from '@testing-library/react';import App from '../src/App';
afterEach(()=>{cleanup();vi.useRealTimers();vi.unstubAllGlobals();});
it('page-load, manual, five-minute refresh and auto-off use actual API fetch flow',async()=>{
 vi.useFakeTimers();vi.setSystemTime(new Date("2026-11-30T10:30:00+05:30"));
 const live={readAt:new Date().toISOString(),totals:{filledOrders:0,closedTrades:0,todayFills:0,openPositions:0,realized:0,unrealized:0,total:0,daily:null,staleMarks:0,missingMarks:0,pendingSignals:0},market:{label:'NSE session closed'},coverage:{watermarks:4844,excluded_bars:2},lastRuns:[],positions:[],performance:[],recentSignals:[],recentFills:[],dailyHistory:[],latestSnapshot:null};
 const fetcher=vi.fn(async url=>({ok:true,json:async()=>url==='/api/dashboard?refresh=1'?live:{strategies:[],caveats:[],verification:[]}}));vi.stubGlobal('fetch',fetcher);
 await act(async()=>{window.location.hash='journal';render(<App/>);});const calls=()=>fetcher.mock.calls.filter(c=>c[0]==='/api/dashboard?refresh=1').length;
 expect(calls()).toBe(1);expect(fetcher.mock.calls.some(c=>c[0]==='/data/historical.json')).toBe(false);expect(screen.queryByRole('button',{name:/Strategy research/})).not.toBeInTheDocument();expect(document.querySelectorAll('.beginner > section')).toHaveLength(7); /* sections: today, positions, top-picks, results-2week, curve, signals, performance */ expect(screen.getByText('Your swing-trading journal.')).toBeInTheDocument();
 await act(async()=>{fireEvent.click(screen.getByRole('button',{name:'Refresh'}));});expect(calls()).toBe(2);
 await act(async()=>{await vi.advanceTimersByTimeAsync(300000);});expect(calls()).toBe(3);
 fireEvent.click(screen.getByRole('checkbox',{name:/Auto/}));await act(async()=>{await vi.advanceTimersByTimeAsync(300000);});expect(calls()).toBe(3);
});
