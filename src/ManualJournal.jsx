// JM-3 manual trade journal UI (W53): log a real fill in ~10 seconds —
// symbol, fill price, qty, plus broker (Groww/Upstox/Fyers), side and
// date. Shows paper-vs-real slippage and the charge estimate returned
// by POST /api/manual-journal, today's entries, open manual positions,
// and the "Missing evening journal entry?" reminder.
//
// Standalone on purpose: JM-2 owns ActionSheet/App/router this sprint,
// so this component is NOT wired into navigation here (avoids merge
// conflicts). Integration point for JM-2/Grok merge: render
// <ManualJournal/> from the Action Sheet evening mode (or a journal
// tab) — it needs no props; the reminder comes from the server read.
//
// The journal secret is typed once on the phone and kept in
// localStorage; Lock / Clear removes it. It is only ever sent as the
// x-manual-journal-secret header to /api/manual-journal.
import React,{useCallback,useEffect,useRef,useState} from 'react';

const SECRET_KEY='manualJournalSecret';
const BROKERS=[['groww','Groww'],['upstox','Upstox'],['fyers','Fyers']];

export function istToday(now=new Date()){
 return new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Kolkata',year:'numeric',month:'2-digit',day:'2-digit'}).format(now);
}
function storedSecret(){
 try{return localStorage.getItem(SECRET_KEY)??'';}catch{return '';}
}
const fmtInr=v=>v===null||v===undefined?'not available':`₹${Number(v).toFixed(2)}`;
const fmtBps=v=>v===null||v===undefined?'not available':`${Number(v).toFixed(1)} bps`;

export default function ManualJournal({today=istToday(),fetcher=null}){
 const doFetch=fetcher??((...args)=>fetch(...args));
 const [secret,setSecret]=useState(storedSecret);
 const [secretDraft,setSecretDraft]=useState('');
 const [form,setForm]=useState({symbol:'',fillPrice:'',qty:'',broker:'groww',side:'BUY',tradeDate:today,notes:''});
 const [error,setError]=useState('');
 const [saved,setSaved]=useState(null);
 const [day,setDay]=useState(null);
 const [busy,setBusy]=useState(false);
 const requestIdRef=useRef(null); // idempotency key: reused on retry, reset after save

 const loadDay=useCallback(async(activeSecret)=>{
  if(!activeSecret)return;
  try{
   const res=await doFetch(`/api/manual-journal?date=${today}`,{headers:{'x-manual-journal-secret':activeSecret}});
   const data=await res.json().catch(()=>({}));
   if(!res.ok)throw new Error(data?.error?.message??'Journal read failed.');
   setDay(data);setError('');
  }catch(e){setError(e.message);}
  // doFetch is stable enough for this standalone component.
  // eslint-disable-next-line react-hooks/exhaustive-deps
 },[today]);

 useEffect(()=>{if(secret)loadDay(secret);},[secret,loadDay]);

 const saveSecret=()=>{
  const value=secretDraft.trim();
  if(!value){setError('Type the journal secret first.');return;}
  try{localStorage.setItem(SECRET_KEY,value);}catch{/* storage blocked: keep in memory */}
  setError('');setSecret(value);setSecretDraft('');
 };
 const lock=()=>{
  try{localStorage.removeItem(SECRET_KEY);}catch{/* ignore */}
  setSecret('');setDay(null);setSaved(null);setError('');
 };
 const set=field=>e=>setForm(f=>({...f,[field]:e.target.value}));

 const submit=async()=>{
  const symbol=form.symbol.trim().toUpperCase();
  const fillPrice=Number(form.fillPrice);const qty=Number(form.qty);
  if(!/^[A-Z0-9&._-]{1,30}$/.test(symbol)){setError('Enter a valid symbol.');return;}
  if(!Number.isFinite(fillPrice)||fillPrice<=0){setError('Enter the real fill price (above 0).');return;}
  if(!Number.isInteger(qty)||qty<1){setError('Enter qty as a whole number (1 or more).');return;}
  if(!form.tradeDate||form.tradeDate>today){setError('Trade date cannot be in the future.');return;}
  setBusy(true);setError('');setSaved(null);
  if(requestIdRef.current===null)
   requestIdRef.current=globalThis.crypto?.randomUUID?.()??`mj-${Date.now()}-${Math.random().toString(36).slice(2,10)}`;
  try{
   const res=await doFetch('/api/manual-journal',{
    method:'POST',
    headers:{'Content-Type':'application/json','x-manual-journal-secret':secret},
    body:JSON.stringify({symbol,fill_price:fillPrice,qty,broker:form.broker,side:form.side,
     trade_date:form.tradeDate,notes:form.notes.trim(),client_request_id:requestIdRef.current}),
   });
   const data=await res.json().catch(()=>({}));
   if(!res.ok)throw new Error(data?.error?.message??'Could not save the entry.');
   setSaved(data.entry);requestIdRef.current=null;
   setForm(f=>({...f,symbol:'',fillPrice:'',qty:'',notes:''}));
   await loadDay(secret);
  }catch(e){setError(e.message);}
  finally{setBusy(false);}
 };

 const fieldStyle={display:'block',width:'100%',boxSizing:'border-box',padding:'10px',margin:'4px 0 12px',fontSize:'16px'};
 const labelStyle={display:'block',fontWeight:600};

 if(!secret){
  return (
   <section aria-label="Manual trade journal" style={{maxWidth:480,margin:'0 auto',padding:16}}>
    <h2>Manual trade journal</h2>
    <p>Log your real fills here every evening. Type the journal secret once on this phone; it stays on this device only.</p>
    {error&&<p role="alert">{error}</p>}
    <label style={labelStyle} htmlFor="mj-secret">Journal secret</label>
    <input id="mj-secret" type="password" autoComplete="off" style={fieldStyle}
     value={secretDraft} onChange={e=>setSecretDraft(e.target.value)}/>
    <button type="button" onClick={saveSecret}>Save secret</button>
   </section>
  );
 }

 const reminder=day?.reminder;
 return (
  <section aria-label="Manual trade journal" style={{maxWidth:480,margin:'0 auto',padding:16}}>
   <h2>Manual trade journal</h2>
   {reminder?.needed&&(
    <p role="status" style={{border:'1px solid currentColor',padding:10}}>
     Missing evening journal entry? No fill logged yet for {reminder.missingSymbols.join(', ')}.
     If you bought or sold today, log it below. If you skipped, nothing to do.
    </p>
   )}
   {error&&<p role="alert">{error}</p>}
   {saved&&(
    <p role="status">
     Saved {saved.side} {saved.qty} × {saved.symbol} @ {fmtInr(saved.fill_price)} ({saved.broker}).
     Slippage vs paper: {fmtBps(saved.slippage_bps)} ({fmtInr(saved.slippage_inr)}).
     Estimated charges: {fmtInr(saved.estimated_charges_inr)}.
    </p>
   )}
   <label style={labelStyle} htmlFor="mj-symbol">Symbol</label>
   <input id="mj-symbol" style={fieldStyle} autoCapitalize="characters" placeholder="e.g. TCS"
    value={form.symbol} onChange={set('symbol')}/>
   <label style={labelStyle} htmlFor="mj-fill">Fill price (₹)</label>
   <input id="mj-fill" style={fieldStyle} inputMode="decimal" placeholder="e.g. 1010.50"
    value={form.fillPrice} onChange={set('fillPrice')}/>
   <label style={labelStyle} htmlFor="mj-qty">Qty</label>
   <input id="mj-qty" style={fieldStyle} inputMode="numeric" placeholder="e.g. 4"
    value={form.qty} onChange={set('qty')}/>
   <label style={labelStyle} htmlFor="mj-broker">Broker</label>
   <select id="mj-broker" style={fieldStyle} value={form.broker} onChange={set('broker')}>
    {BROKERS.map(([value,label])=><option key={value} value={value}>{label}</option>)}
   </select>
   <label style={labelStyle} htmlFor="mj-side">Side</label>
   <select id="mj-side" style={fieldStyle} value={form.side} onChange={set('side')}>
    <option value="BUY">BUY</option>
    <option value="SELL">SELL</option>
   </select>
   <label style={labelStyle} htmlFor="mj-date">Trade date</label>
   <input id="mj-date" type="date" style={fieldStyle} max={today}
    value={form.tradeDate} onChange={set('tradeDate')}/>
   <label style={labelStyle} htmlFor="mj-notes">Notes (optional)</label>
   <input id="mj-notes" style={fieldStyle} value={form.notes} onChange={set('notes')}/>
   <button type="button" onClick={submit} disabled={busy}>{busy?'Saving…':'Save entry'}</button>{' '}
   <button type="button" onClick={lock}>Lock / Clear secret</button>
   {day&&(
    <>
     <h3>Today ({day.date})</h3>
     {day.entries.length===0?<p>No entries logged today.</p>:(
      <ul>
       {day.entries.map(e=>(
        <li key={e.id}>{e.side} {e.qty} × {e.symbol} @ {fmtInr(e.fill_price)} ({e.broker}) —
         slippage {fmtBps(e.slippage_bps)}, charges est. {fmtInr(e.estimated_charges_inr)}</li>
       ))}
      </ul>
     )}
     <h3>Open manual positions</h3>
     {day.positions.length===0?<p>No open manual positions.</p>:(
      <ul>
       {day.positions.map(p=>(
        <li key={p.symbol}>{p.symbol}: {p.net_qty} shares, avg buy {fmtInr(p.avg_buy_price)}</li>
       ))}
      </ul>
     )}
     <p>Charges are estimates only — check your broker contract note.</p>
    </>
   )}
  </section>
 );
}
