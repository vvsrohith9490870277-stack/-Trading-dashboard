// W52 year-end 2027 follow-up: the dashboard calendar must extend
// into 2027 matching the provisional calendar on
// fix/year-end-2027-w52 (1f82940), derived from the same
// automation/paper-trading/config.json the engine reads, so the
// server copy can never drift from the engine calendar again.
// Fails on origin/main (5967c75): marketState hard-stopped at
// 2026-12-31 and expectedBarDate returned null after it.
import {describe,it,expect} from 'vitest';
import {marketState} from '../server/data.mjs';
import {expectedBarDate} from '../server/ledger-read.mjs';

describe('dashboard calendar 2027 (provisional, config-derived)',()=>{
 it('2027 regular session is open in market hours',()=>{
  // Mon 2027-01-04 10:30 IST.
  const s=marketState(new Date('2027-01-04T05:00:00Z'));
  expect(s.open).toBe(true);
  expect(s.label).toBe('NSE session open');
  expect(s.calendarValidThrough).toBe('2027-12-31');
 });
 it('2027 provisional holiday is closed',()=>{
  // Tue 2027-01-26 Republic Day (provisional list), 10:30 IST.
  const s=marketState(new Date('2027-01-26T05:00:00Z'));
  expect(s.open).toBe(false);
  expect(s.label).toBe('NSE session closed');
  expect(s.calendarValidThrough).toBe('2027-12-31');
 });
 it('2027 Muhurat special session uses special hours',()=>{
  // Fri 2027-10-29 is in holidays + special_sessions 14:20-15:15
  // (provisional). 14:30 IST open, 10:30 IST closed.
  expect(marketState(new Date('2027-10-29T09:00:00Z')).open).toBe(true);
  expect(marketState(new Date('2027-10-29T05:00:00Z')).open).toBe(false);
 });
 it('2026 calendar still resolves (no gap on deploy)',()=>{
  expect(marketState(new Date('2026-11-08T09:00:00Z')).open).toBe(true);
  expect(marketState(new Date('2026-12-25T05:00:00Z')).open).toBe(false);
 });
 it('fails closed beyond the reviewed calendar',()=>{
  // Mon 2028-01-03 10:30 IST: past calendar_valid_through.
  const s=marketState(new Date('2028-01-03T05:00:00Z'));
  expect(s.open).toBe(false);
  expect(s.label).toBe('Calendar review required');
  expect(s.calendarValidThrough).toBe('2027-12-31');
 });
 it('expectedBarDate crosses the year end',()=>{
  // Sat 2027-01-02 09:00 IST: latest completed session Fri 2027-01-01.
  expect(expectedBarDate(new Date('2027-01-02T03:30:00Z'))).toBe('2027-01-01');
  // Wed 2027-01-27 09:00 IST: Tue 2027-01-26 is a provisional
  // holiday, so the expected bar is Mon 2027-01-25.
  expect(expectedBarDate(new Date('2027-01-27T03:30:00Z'))).toBe('2027-01-25');
 });
 it('expectedBarDate fails closed beyond the calendar',()=>{
  expect(expectedBarDate(new Date('2028-01-10T03:30:00Z'))).toBeNull();
 });
});
