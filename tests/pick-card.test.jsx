import React from 'react';
import {afterEach,describe,it,expect} from 'vitest';
import {render,screen,cleanup} from '@testing-library/react';
import {TopPickCard} from '../src/Beginner';
import {expectedBarDate,isLateFinal,LATE_CUTOFF_IST} from '../server/ledger-read.mjs';

afterEach(()=>cleanup());
const row=(over={})=>({strategy:7,rank:1,state:'FINAL',label:'TOP_PICK',symbol:'AAA-EQ',name:'AAA',score:80,unopposed:0,
 pct_strength:90,pct_relative63:80,pct_volume:70,strength:-2,measure_name:'high_proximity',relative63:0.1,volume_ratio:1.5,
 signals_n:3,candidates_n:3,ref_close:1000,shares_at_limit:15,limit_inr_used:15000,not_affordable:0,
 finalized_at:'2026-12-16T09:10:00+05:30',late:false,sleeve_status:'sleeve 3 of 9 open',
 indicative_stop:{level:900,basis:'10% below entry reference, or close below 50-day average (950.00)'},
 manual_buy:{fillable:true,block_reason:null,flag:null},skipped_manual_buy:[],...over});

describe('WP-4 pick card',()=>{
 it('FINAL card shows time, entry, stop, shares, sleeve, backup not the pick',()=>{
  render(<TopPickCard strategy={7} rows={[row(),row({rank:2,label:'BACKUP',symbol:'BBB-EQ',
   manual_buy:{fillable:false,block_reason:'too_costly',flag:"too costly, don't buy (one share above the limit)"}})]} />);
  expect(screen.getByText(/FINAL/)).toBeInTheDocument();
  expect(screen.getByText(/Entry reference \(last close\) — recheck live price/)).toBeInTheDocument();
  expect(screen.getByText(/Indicative stop:/)).toBeInTheDocument();
  expect(screen.getByText(/15 shares fit/)).toBeInTheDocument();
  expect(screen.getByText(/sleeve 3 of 9 open/)).toBeInTheDocument();
  expect(screen.getByText(/Backup — not the pick/)).toBeInTheDocument();
  expect(screen.queryByText(/late, paper only/)).not.toBeInTheDocument();
 });
 it('PROVISIONAL card and late label',()=>{
  const {rerender}=render(<TopPickCard strategy={7} rows={[row({state:'PROVISIONAL',finalized_at:null})]} />);
  expect(screen.getByText(/PROVISIONAL until 09:10/)).toBeInTheDocument();
  rerender(<TopPickCard strategy={7} rows={[row({late:true,finalized_at:'2026-12-16T14:00:00+05:30'})]} />);
  expect(screen.getByText(/late, paper only/)).toBeInTheDocument();
 });
 it('NO_SIGNAL card shows reason and skipped flags',()=>{
  render(<TopPickCard strategy={1} rows={[row({strategy:1,label:'NO_SIGNAL',symbol:null,
   no_signal_reason:'no_fillable_candidate',
   skipped_manual_buy:[{symbol:'AAA-EQ',reason:'sleeve_full',flag:"paper book won't take this (sleeve full)"}]})]} />);
  expect(screen.getByText(/no candidate you can buy by hand/)).toBeInTheDocument();
  expect(screen.getByText(/paper book won't take this/)).toBeInTheDocument();
 });
 it('stale expected bar date and late cutoff constant',()=>{
  // Thu 2026-12-17 09:00 IST: expected completed bar Wed 2026-12-16;
  // a 2026-12-14 bar date (3 days old) is stale against it.
  expect(expectedBarDate(new Date('2026-12-17T03:30:00Z'))).toBe('2026-12-16');
  expect('2026-12-14'<expectedBarDate(new Date('2026-12-17T03:30:00Z'))).toBe(true);
  expect(LATE_CUTOFF_IST).toBe('10:30');
  expect(isLateFinal('2026-12-16T09:10:00+05:30')).toBe(false);
  expect(isLateFinal('2026-12-16T14:00:00+05:30')).toBe(true);
 });
});
