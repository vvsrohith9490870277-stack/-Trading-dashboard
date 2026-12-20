import {render,screen,fireEvent,cleanup} from '@testing-library/react';
import {it,expect,vi,afterEach} from 'vitest';
const routeData=vi.hoisted(()=>({current:null}));
vi.mock('../src/portal/data',()=>({useDashboard:()=>({data:routeData.current,error:'',loading:false})}));
import BacktestLab,{BacktestLabView} from '../src/portal/BacktestLab';
afterEach(()=>cleanup());
const win=(window,extra={})=>({window,net_pnl:100000,closed_trades:50,win_pct:60,profit_factor:2,max_dd_close:-8,max_dd_intra:-9,sharpe:1.1,sharpe_rf0:1.2,cagr:12,alpha:2,...extra});
const data={status:'ready',run:{initial_capital:500000,charges_model:'groww',slippage_bps:5,data_snapshot_date:'2026-12-19',universe:'NSE 692',pit_confidence_note:'PIT partial, survivorship noted'},
 windows:['1Y','3Y','5Y','8Y','15Y','ALL'].map(w=>win(w,w==='3Y'?{profit_factor:null,sharpe:null,sharpe_rf0:null}:{})),
 equity:Array.from({length:24},(_,i)=>({month:`20${24+Math.floor(i/12)}-${String(i%12+1).padStart(2,'0')}`,equity:500000+i*10000,drawdown:-i/2,benchmark:500000+i*5000}))};
it('opens on 5Y, window switching makes zero fetch calls, honesty strip exact',()=>{
 const fetchSpy=vi.fn();vi.stubGlobal('fetch',fetchSpy);
 render(<BacktestLabView data={data}/>);
 expect(screen.getByText('Overview · 5Y')).toBeTruthy();
 expect(screen.getByText(/PIT partial, survivorship noted/)).toBeTruthy();
 expect(screen.getByText(/Charges model groww/)).toBeTruthy();
 for(const label of ['3Y','8Y','15Y+','All','1Y'])fireEvent.click(screen.getByRole('tab',{name:label}));
 expect(screen.getByText('Overview · 1Y')).toBeTruthy();
 expect(fetchSpy).not.toHaveBeenCalled();
 vi.unstubAllGlobals();
});
it('null PF and Sharpe render dash, never NaN or Infinity',()=>{
 render(<BacktestLabView data={data}/>);
 fireEvent.click(screen.getByRole('tab',{name:'3Y'}));
 expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
 expect(screen.getAllByText('—').length).toBeGreaterThan(0);
});
it('empty awaiting state and SVG paths with tap tooltip',()=>{
 const {rerender}=render(<BacktestLabView data={{status:'awaiting_first_run',run:null,windows:[],equity:[]}}/>);
 expect(screen.getByText(/awaiting first run/i)).toBeTruthy();
 rerender(<BacktestLabView data={data}/>);
 const paths=document.querySelectorAll('svg path');
 expect(paths.length).toBeGreaterThanOrEqual(3);
 expect(paths[0].getAttribute('d')).toMatch(/^M/);
 const chart=[...document.querySelectorAll('svg')].find(s=>s.getAttribute('aria-label')?.startsWith('Equity'));fireEvent.click(chart,{clientX:0});
 expect(document.body.textContent).toMatch(/Strategy ₹/);
});

it('route-level BacktestLab renders Performance regime and Trades tabs (null-default regression)',()=>{
 const withRegime={...data,windows:data.windows.map(w=>({...w,regime:{BULL:{trades:30,win_pct:65,net_pnl:80000}},yearly:{2025:12}}))};
 routeData.current=withRegime;
 render(<BacktestLab/>);
 fireEvent.click(screen.getByRole('tab',{name:'Performance Summary'}));
 expect(screen.getByText(/Regime breakdown/)).toBeTruthy();
 expect(screen.getByText('BULL')).toBeTruthy();
 fireEvent.click(screen.getByRole('tab',{name:'List of Trades (local CSV)'}));
 expect(screen.getByText(/List of Trades · local CSV/)).toBeTruthy();
 routeData.current=null;
});
