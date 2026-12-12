import React from 'react';import {it,expect,vi,afterEach} from 'vitest';import {render,screen,cleanup,act} from '@testing-library/react';import App from '../src/App';
afterEach(()=>{cleanup();vi.unstubAllGlobals();window.history.replaceState(null,'','');});
it('shows a red banner when the live read fails, with no extra read',async()=>{
 const fetcher=vi.fn(async url=>{
  if(String(url).startsWith('/api/dashboard'))return {ok:false,json:async()=>({error:{code:'DATA_UNAVAILABLE',message:'The paper database could not be reached.'}})};
  return {ok:true,json:async()=>({strategies:[],caveats:[],verification:[]})};
 });
 vi.stubGlobal('fetch',fetcher);
 await act(async()=>{window.location.hash='journal';render(<App/>);});
 await screen.findByText(/Live read unavailable/);
 expect(screen.getByText(/The paper database could not be reached/)).toBeInTheDocument();
 // The overview read itself (mount read, no refresh=1 since fix/dashboard-read-burn) failed once; the banner makes no extra
 // read of its own. (The journal tab also reads toppicks on mount;
 // those are its normal reads, not the banner's.)
 expect(fetcher.mock.calls.filter(c=>c[0]==='/api/dashboard')).toHaveLength(1);
});
it('shows no banner when the live read succeeds',async()=>{
 const live={readAt:new Date().toISOString(),totals:{filledOrders:0,closedTrades:0,todayFills:0,openPositions:0,realized:0,unrealized:0,total:0,daily:null,staleMarks:0,missingMarks:0,pendingSignals:0},market:{label:'NSE session closed'},coverage:{watermarks:4844,excluded_bars:2},lastRuns:[],positions:[],performance:[],recentSignals:[],recentFills:[],dailyHistory:[],latestSnapshot:null};
 vi.stubGlobal('fetch',vi.fn(async url=>({ok:true,json:async()=>String(url).startsWith('/api/dashboard')?live:{strategies:[],caveats:[],verification:[]}})));
 await act(async()=>{window.location.hash='journal';render(<App/>);});
 await screen.findByText('Your swing-trading journal.');
 expect(screen.queryByText(/Live read unavailable/)).not.toBeInTheDocument();
});
