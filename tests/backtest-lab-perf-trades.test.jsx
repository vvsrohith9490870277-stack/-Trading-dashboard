import {render,screen,fireEvent,cleanup} from '@testing-library/react';
import {it,expect,vi,afterEach} from 'vitest';
import BacktestPerformanceTab from '../src/portal/BacktestPerformanceTab';
import BacktestTradesLocalViewer,{parseCsv} from '../src/portal/BacktestTradesLocalViewer';
afterEach(()=>{cleanup();vi.unstubAllGlobals();});
const win=(window,extra={})=>({window,net_pnl:1000,gross_profit:2000,gross_loss:-1000,profit_factor:2,closed_trades:10,win_pct:60,charges_total:100,regime:{BULL:{trades:6,win_pct:70,net_pnl:900},BEAR:{trades:1,win_pct:0,net_pnl:-100}},yearly:{'2025':12.5},...extra});
const data={windows:['1Y','3Y','5Y','8Y','15Y','ALL'].map(w=>win(w,w==='5Y'?{profit_factor:null}:{}))};
it('performance matrix highlights active window, null PF dash, regime/yearly render, zero fetch',()=>{
 const fetchSpy=vi.fn();vi.stubGlobal('fetch',fetchSpy);
 render(<BacktestPerformanceTab data={data} window="5Y"/>);
 expect(screen.getByText('5Y ●')).toBeTruthy();
 expect(screen.getByText('BULL')).toBeTruthy();expect(screen.getByText('2025')).toBeTruthy();
 expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
 expect(fetchSpy).not.toHaveBeenCalled();
});
it('malformed regime/yearly JSON fails safe',()=>{
 render(<BacktestPerformanceTab data={{windows:[win('5Y',{regime:'{bad',yearly:'nope'})]}} window="5Y"/>);
 expect(screen.getByText(/No regime breakdown/)).toBeTruthy();
 expect(screen.getByText(/No yearly breakdown/)).toBeTruthy();
});
it('local CSV parses client-side only, desktop table and mobile cards parity',async()=>{
 const fetchSpy=vi.fn();vi.stubGlobal('fetch',fetchSpy);
 expect(parseCsv('symbol,exit_reason,mfe,mae\nABC,"trail, gap",5,-2').rows[0]).toMatchObject({symbol:'ABC',exit_reason:'trail, gap'});
 render(<BacktestTradesLocalViewer/>);
 const file=new File(['symbol,exit_reason,mfe,mae\nABC,stop,-1,-3\nXYZ,target,8,-1'],'trades.csv',{type:'text/csv'});
 fireEvent.change(screen.getByLabelText('Local trade CSV'),{target:{files:[file]}});
 expect(await screen.findByText(/2 trades in file/)).toBeTruthy();
 expect(screen.getAllByText('ABC').length).toBeGreaterThanOrEqual(2);
 expect(fetchSpy).not.toHaveBeenCalled();
});
