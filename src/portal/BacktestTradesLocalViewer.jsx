import {useMemo,useState} from 'react';
import {BACKTEST_LAB_CONFIG} from '../backtestLabConfig';
import {Section} from './ui';

// Client-side only: parses a local runner CSV in-browser. Zero Turso/API reads.
export function parseCsv(text){
 const lines=String(text??'').split(/\r?\n/).filter(l=>l.trim());
 if(lines.length<2)return {columns:[],rows:[]};
 const split=line=>{const out=[];let cur='',quoted=false;
  for(let i=0;i<line.length;i++){const c=line[i];
   if(quoted){if(c==='"'&&line[i+1]==='"'){cur+='"';i++;}else if(c==='"')quoted=false;else cur+=c;}
   else if(c==='"')quoted=true;else if(c===','){out.push(cur.trim());cur='';}else cur+=c;}
  out.push(cur.trim());return out;};
 const columns=split(lines[0]);
 const rows=lines.slice(1).map(line=>Object.fromEntries(columns.map((c,i)=>[c,split(line)[i]??''])));
 return {columns,rows};
}
export default function BacktestTradesLocalViewer(){
 const [parsed,setParsed]=useState(null);
 const [error,setError]=useState('');
 const [filter,setFilter]=useState('');
 const [sortKey,setSortKey]=useState(null);
 const rows=useMemo(()=>{let r=parsed?.rows??[];
  if(filter)r=r.filter(row=>Object.values(row).join(' ').toLowerCase().includes(filter.toLowerCase()));
  if(sortKey)r=[...r].sort((a,b)=>String(a[sortKey]).localeCompare(String(b[sortKey]),undefined,{numeric:true}));
  return r.slice(0,BACKTEST_LAB_CONFIG.pageSize);},[parsed,filter,sortKey]);
 const onFile=async e=>{const file=e.target.files?.[0];if(!file)return;
  try{const text=file.text?await file.text():await new Promise((res,rej)=>{const r=new FileReader();r.onload=()=>res(r.result);r.onerror=rej;r.readAsText(file);});const p=parseCsv(text);
   if(!p.columns.length)throw new Error('CSV has no header row');
   if(p.rows.length>BACKTEST_LAB_CONFIG.csvConfirmRows&&!window.confirm(`${p.rows.length} rows: show first ${BACKTEST_LAB_CONFIG.pageSize} only?`))return;
   setParsed(p);setError('');}catch(err){setError(err.message);}};
 return <Section title="List of Trades · local CSV (0 Turso reads)">
  <p className="ad-muted">Pick the runner-generated trade CSV from this device. It is parsed in your browser only; nothing is uploaded.</p>
  <input type="file" accept=".csv,text/csv" aria-label="Local trade CSV" onChange={onFile}/>
  {error&&<p role="alert">{error}</p>}
  {parsed&&<>
   <input aria-label="Filter trades" placeholder="Filter symbol / exit reason…" value={filter} onChange={e=>setFilter(e.target.value)}/>
   <p className="ad-muted">{parsed.rows.length} trades in file · showing {rows.length}</p>
   <div className="ad-trade-table-wrap" style={{overflowX:'auto'}}><table className="ad-table"><thead><tr>
    {parsed.columns.map(c=><th key={c}><button onClick={()=>setSortKey(c)}>{c}</button></th>)}
   </tr></thead><tbody>
    {rows.map((row,i)=><tr key={i}>{parsed.columns.map(c=><td key={c}>{row[c]||'—'}</td>)}</tr>)}
   </tbody></table></div>
   <div className="ad-trade-cards">{rows.map((row,i)=><article key={i} className="ad-tile">
    <strong>{row.symbol??row.Symbol??`Trade ${i+1}`}</strong>
    <span>{parsed.columns.filter(c=>!/symbol/i.test(c)).slice(0,5).map(c=>`${c}: ${row[c]||'—'}`).join(' · ')}</span>
   </article>)}</div>
  </>}
 </Section>;
}
