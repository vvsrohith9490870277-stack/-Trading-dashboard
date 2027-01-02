// Authenticated Vercel-egress fetch of one official NSE Bhavcopy file.
// Render egress gets HTTP 403 (Akamai) from NSE archives; Vercel egress
// works for the surveillance files, so the archive top-up falls back here.
// No caller-supplied URL: only ?date=YYYY-MM-DD, mapped to the same fixed
// allowlisted archive forms live/bhavcopy_backfill.py tries directly.
// Fail closed: unset secret 503, wrong secret 401, bad date 400,
// all forms 404 -> 404, any other upstream failure -> 502.
import {timingSafeEqual} from 'node:crypto';
export const SECRET_HEADER='x-nse-bhavcopy-secret';
export const LIMITS=Object.freeze({maxBytes:5_000_000,timeoutMs:15000,
 earliestDate:'2024-07-08'}); // UDiFF era start (adaptive_live_config backfill)
const MONTHS=['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'];
export function archiveCandidates(date){
 const [y,m,d]=date.split('-'),mon=MONTHS[Number(m)-1];
 return [
  {form:'udiff',name:`udiff-${date}.csv.zip`,
   url:`https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_${y}${m}${d}_F_0000.csv.zip`},
  {form:'legacy_cm',name:`cm${d}${mon}${y}bhav.csv.zip`,
   url:`https://nsearchives.nseindia.com/content/historical/EQUITIES/${y}/${mon}/cm${d}${mon}${y}bhav.csv.zip`},
  {form:'sec_bhavdata_full',name:`sec_bhavdata_full_${d}${m}${y}.csv`,
   url:`https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_${d}${m}${y}.csv`}];
}
function validDate(s,now){
 if(!/^\d{4}-\d{2}-\d{2}$/.test(s||''))return false;
 const dt=new Date(s+'T00:00:00Z');
 if(Number.isNaN(dt.getTime())||dt.toISOString().slice(0,10)!==s)return false;
 // Bounded: UDiFF era only, never a future session (IST is UTC+5:30, so
 // the session date must not be after today in IST).
 const latest=new Date(now.getTime()+330*60*1000).toISOString().slice(0,10); // IST today
 return s>=LIMITS.earliestDate&&s<=latest;
}
const eq=(a,b)=>{const x=Buffer.from(String(a??'')),y=Buffer.from(String(b??''));return x.length===y.length&&timingSafeEqual(x,y);};
export function createNseBhavcopyHandler({env=process.env,fetchImpl=globalThis.fetch,now=()=>new Date()}={}){
 return async(req,res)=>{
  const send=(code,body)=>{res.statusCode=code;res.setHeader('content-type','application/json');res.end(JSON.stringify(body));};
  if(req.method!=='GET')return send(405,{error:'method_not_allowed'});
  const secret=String(env.NSE_BHAVCOPY_SECRET||env.NSE_SURVEILLANCE_SECRET||'');
  if(!secret)return send(503,{error:'not_configured'});
  if(!eq(req.headers?.[SECRET_HEADER],secret))return send(401,{error:'unauthorized'});
  let date='';
  try{date=new URL(req.url||'','http://localhost').searchParams.get('date')||'';}catch{date='';}
  if(!validDate(date,now()))return send(400,{error:'bad_date'});
  let saw404=false,last='';
  for(const cand of archiveCandidates(date)){
   try{
    const r=await fetchImpl(cand.url,{headers:{'user-agent':'Mozilla/5.0',
     accept:'application/zip,text/csv,*/*',referer:'https://www.nseindia.com/'},
     signal:AbortSignal.timeout(LIMITS.timeoutMs)});
    if(r.status===404){saw404=true;last='http_404';continue;}
    if(!r.ok)throw new Error('http_'+r.status);
    const buf=Buffer.from(await r.arrayBuffer());
    if(!buf.length||buf.length>LIMITS.maxBytes)throw new Error('bad_size');
    if(/^\s*</.test(buf.subarray(0,64).toString('utf8')))throw new Error('unexpected_format');
    res.statusCode=200;
    res.setHeader('content-type',cand.name.endsWith('.zip')?'application/zip':'text/csv');
    res.setHeader('x-bhavcopy-form',cand.form);
    res.setHeader('x-bhavcopy-name',cand.name);
    res.setHeader('content-length',String(buf.length));
    return res.end(buf);
   }catch(e){last=String(e?.message||e).slice(0,80);}
  }
  if(saw404&&last==='http_404')return send(404,{error:'not_yet_published',date});
  return send(502,{error:'upstream_unavailable',detail:last,date});
 };
}
export default createNseBhavcopyHandler();
