// @vitest-environment jsdom
// 2026-12-23 visibility fixes, UI side: live-paper evidence kind is
// selectable and never summed; all 17 live paper from Mon 2027-01-04
// with an honest N/A reason when a sleeve has no fill yet; prefilter summary shows derived counts, not hard-coded ones.
import {afterEach,describe,it,expect,vi} from 'vitest';
import {cleanup,fireEvent,render,screen} from '@testing-library/react';
import {EVIDENCE_KINDS,evidenceLabel,evidenceRows} from '../src/portal/adaptive';
import {EvidenceToggle} from '../src/portal/ui';
import {GateSummary} from '../src/Prefilter';

afterEach(()=>{cleanup();vi.unstubAllGlobals();});

describe('live paper evidence kind',()=>{
 it('is a selectable evidence kind alongside shadow and replay',()=>{
  expect(EVIDENCE_KINDS.map(k=>k.id)).toEqual(['live_paper','live_shadow','replay']);
  expect(evidenceLabel('live_paper')).toBe('Live paper');
  const onChange=vi.fn();
  render(<EvidenceToggle value="live_shadow" onChange={onChange}/>);
  fireEvent.click(screen.getByRole('tab',{name:'Live paper'}));
  expect(onChange).toHaveBeenCalledWith('live_paper');
  expect(screen.getByText(/never summed with the other evidence kinds/)).toBeVisible();
 });
 it('paper fills are active rows incl. 201-208; no-fill strategies stay honest N/A',()=>{
  const payload={evidence:'live_paper',performance:[
   {strategy:101,closedTrades:0,winRate:null,realized:0,openPositions:1,netPnlPaise:0,equityPaise:null,tradeDate:null},
   {strategy:102,closedTrades:0,winRate:null,realized:0,openPositions:1,netPnlPaise:0,equityPaise:null,tradeDate:null},
   {strategy:103,closedTrades:0,winRate:null,realized:0,openPositions:1,netPnlPaise:0,equityPaise:null,tradeDate:null},
   {strategy:205,closedTrades:0,winRate:null,realized:0,openPositions:1,netPnlPaise:0,equityPaise:null,tradeDate:null},
  ]};
  const rows=evidenceRows(null,payload,'live_paper');
  expect(rows).toHaveLength(17);
  expect(rows.filter(r=>r.openPositions===1).map(r=>r.id)).toEqual([101,102,103,205]);
  expect(rows.find(r=>r.id===104).missingReason).toMatch(/no live paper fill/);
  expect(rows.find(r=>r.id===201).missingReason).toMatch(/no live paper fill for this strategy yet/);
  expect(rows.find(r=>r.id===205).missingReason).toBeNull();
  // A shadow payload must never render as paper evidence (never summed).
  const mismatched=evidenceRows(null,{...payload,evidence:'live_shadow'},'live_paper');
  expect(mismatched.every(r=>r.openPositions===null)).toBe(true);
 });
});

describe('prefilter summary derived counts',()=>{
 it('shows API-derived universe/audit/D12 counts',()=>{
  render(<GateSummary scan={{bar_date:'2026-12-22',originalUniverse:751,eligibleUniverse:692,excludedAudit:59,
   counts:[{strategy:1,qualified:2}],
   prefilter:{ready:true,total:749,expected_total:749,d12_expected_excluded:['HINDWAREAP-EQ','RAYMOND-EQ'],
    data_usable:600,beta_pass:150,passed:30,failed:500,unavailable:219,policy:{version:'beta_momentum_v1'}}}}/>);
  expect(screen.getByText('751')).toBeVisible();
  expect(screen.getAllByText(/2 D12 expected-excluded \(HINDWAREAP-EQ, RAYMOND-EQ\)/).length).toBeGreaterThanOrEqual(1);
  expect(screen.queryByText(/Stage 1 has not completed/)).not.toBeInTheDocument();
 });
});
