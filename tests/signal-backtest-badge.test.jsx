import {render,screen,fireEvent,cleanup} from '@testing-library/react';
import {it,expect,afterEach} from 'vitest';
import SignalBacktestBadge,{snapshotFor} from '../src/SignalBacktestBadge';
afterEach(()=>cleanup());
const snap={symbol:'ABC-EQ',strategy_id:1,runner_id:'junior-muse',stock_trades_n:12,stock_win_pct:58,stock_avg_r:0.4,stock_net_pnl_inr:12000,stock_max_dd_inr:-3000,stock_listing_year:2012,low_sample_flag:0,computed_at:'2026-12-21T08:52:00+05:30'};
it('populated badge expands with stock stats and junior-muse provenance',()=>{
 render(<SignalBacktestBadge snapshot={snap} strategyEdge={{profit_factor:1.8,win_pct:55,closed_trades:400}}/>);
 fireEvent.click(screen.getByRole('button',{name:/Backtest: stock N=12/}));
 expect(document.body.textContent).toMatch(/Strategy edge: PF 1.80/);
 expect(document.body.textContent).toMatch(/since listing 2012/);
 expect(document.body.textContent).toMatch(/runner junior-muse/);
});
it('low sample warning hides averages; grok failover provenance',()=>{
 render(<SignalBacktestBadge snapshot={{...snap,runner_id:'grok',stock_trades_n:3,low_sample_flag:1}}/>);
 expect(screen.getByText(/Low sample \(N < 5\)/)).toBeTruthy();
 fireEvent.click(screen.getByRole('button',{name:/Low sample/}));
 expect(document.body.textContent).toMatch(/averages hidden/);
 expect(document.body.textContent).toMatch(/grok \(failover\)/);
 expect(document.body.textContent).not.toMatch(/avg 0.40R/);
});
it('pending fallback non-blocking and snapshotFor matches symbol/strategy',()=>{
 render(<SignalBacktestBadge snapshot={null}/>);
 expect(screen.getByText('Backtest pending')).toBeTruthy();
 expect(snapshotFor([snap],1,'ABC')).toBe(snap);
 expect(snapshotFor([snap],2,'ABC')).toBeNull();
});
