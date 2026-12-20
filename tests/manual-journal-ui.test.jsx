// JM-3 ManualJournal UI: 3-field form + broker/side/date, secret kept in
// localStorage with Lock/Clear, validation, submit, reminder banner.
import React from 'react';import {it,expect,vi,afterEach,describe} from 'vitest';
import {render,screen,cleanup,fireEvent,waitFor} from '@testing-library/react';
import ManualJournal from '../src/ManualJournal.jsx';

afterEach(()=>{cleanup();vi.unstubAllGlobals();localStorage.clear();});
const okJson=body=>({ok:true,status:200,json:async()=>body});
const EMPTY_GET={date:'2026-12-18',entries:[],positions:[],reminder:{needed:false,missingSymbols:[],expectedCount:0,loggedCount:0}};

describe('ManualJournal',()=>{
 it('asks for the secret first and stores it locally; Lock/Clear removes it',async()=>{
  const fetcher=vi.fn(async()=>okJson(EMPTY_GET));vi.stubGlobal('fetch',fetcher);
  render(<ManualJournal today="2026-12-18"/>);
  expect(screen.getByLabelText(/journal secret/i)).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText(/journal secret/i),{target:{value:'typed-on-phone'}});
  fireEvent.click(screen.getByRole('button',{name:/save secret/i}));
  await waitFor(()=>expect(localStorage.getItem('manualJournalSecret')).toBe('typed-on-phone'));
  await screen.findByLabelText(/symbol/i);
  fireEvent.click(screen.getByRole('button',{name:/lock \/ clear/i}));
  expect(localStorage.getItem('manualJournalSecret')).toBeNull();
  expect(screen.getByLabelText(/journal secret/i)).toBeInTheDocument();
 });
 it('validates the 3 fields before sending anything',async()=>{
  localStorage.setItem('manualJournalSecret','s3cret');
  const fetcher=vi.fn(async()=>okJson(EMPTY_GET));vi.stubGlobal('fetch',fetcher);
  render(<ManualJournal today="2026-12-18"/>);
  await screen.findByLabelText(/symbol/i);
  const callsBefore=fetcher.mock.calls.length;
  fireEvent.click(screen.getByRole('button',{name:/save entry/i}));
  expect(await screen.findByRole('alert')).toHaveTextContent(/symbol/i);
  expect(fetcher.mock.calls.length).toBe(callsBefore); // no POST sent
 });
 it('submits symbol/fill/qty + broker/side/date with the secret header and shows slippage',async()=>{
  localStorage.setItem('manualJournalSecret','s3cret');
  const fetcher=vi.fn(async(url,opts={})=>{
   if(opts.method==='POST')return {ok:true,status:201,json:async()=>({entry:{id:1,symbol:'TCS',side:'BUY',broker:'upstox',qty:4,fill_price:1010,paper_ref_price:1000,slippage_bps:100,slippage_inr:40,estimated_charges_inr:9.5}})};
   return okJson(EMPTY_GET);
  });vi.stubGlobal('fetch',fetcher);
  render(<ManualJournal today="2026-12-18"/>);
  fireEvent.change(await screen.findByLabelText(/symbol/i),{target:{value:'tcs'}});
  fireEvent.change(screen.getByLabelText(/fill price/i),{target:{value:'1010'}});
  fireEvent.change(screen.getByLabelText(/qty/i),{target:{value:'4'}});
  fireEvent.change(screen.getByLabelText(/broker/i),{target:{value:'upstox'}});
  fireEvent.click(screen.getByRole('button',{name:/save entry/i}));
  expect(await screen.findByText(/saved/i)).toHaveTextContent(/100(\.0)? bps/);
  const post=fetcher.mock.calls.find(c=>c[1]?.method==='POST');
  expect(post[0]).toBe('/api/manual-journal');
  expect(post[1].headers['x-manual-journal-secret']).toBe('s3cret');
  expect(JSON.parse(post[1].body)).toMatchObject({symbol:'TCS',fill_price:1010,qty:4,broker:'upstox',side:'BUY',trade_date:'2026-12-18'});
 });
 it('shows the missing-evening-entry reminder from the server read',async()=>{
  localStorage.setItem('manualJournalSecret','s3cret');
  vi.stubGlobal('fetch',vi.fn(async()=>okJson({...EMPTY_GET,reminder:{needed:true,missingSymbols:['INFY-EQ'],expectedCount:1,loggedCount:0}})));
  render(<ManualJournal today="2026-12-18"/>);
  expect(await screen.findByText(/missing evening journal entry/i)).toHaveTextContent(/INFY/);
 });
 it('shows an honest error when the server rejects the secret',async()=>{
  localStorage.setItem('manualJournalSecret','wrong');
  vi.stubGlobal('fetch',vi.fn(async()=>({ok:false,status:401,json:async()=>({error:{code:'UNAUTHORIZED',message:'Wrong journal secret.'}})})));
  render(<ManualJournal today="2026-12-18"/>);
  expect(await screen.findByRole('alert')).toHaveTextContent(/wrong journal secret/i);
 });
});
