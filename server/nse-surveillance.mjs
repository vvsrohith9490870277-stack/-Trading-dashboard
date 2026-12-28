// Authenticated Vercel-egress fetch of official NSE ASM/GSM archive CSVs.
// Fixed URLs only (no caller-supplied URL), bounded size/time/rows.
// Fail closed: unset secret 503, wrong secret 401, any file missing 502.
import {createHash,timingSafeEqual} from 'node:crypto';
export const SECRET_HEADER='x-nse-surveillance-secret';
export const FILES=[
 {name:'Long_Term_ASM.csv',kind:'asm',urls:['https://nsearchives.nseindia.com/invest/content/Long_Term_ASM.csv','https://archives.nseindia.com/invest/content/Long_Term_ASM.csv']},
 {name:'Short_Term_ASM.csv',kind:'asm',urls:['https://nsearchives.nseindia.com/invest/content/Short_Term_ASM.csv','https://archives.nseindia.com/invest/content/Short_Term_ASM.csv']},
 {name:'GSM.csv',kind:'gsm',urls:['https://nsearchives.nseindia.com/invest/content/GSM.csv','https://archives.nseindia.com/invest/content/GSM.csv']}];
export const LIMITS=Object.freeze({maxBytes:2_000_000,maxRows:1000,timeoutMs:15000});
const eq=(a,b)=>{const x=Buffer.from(String(a??'')),y=Buffer.from(String(b??''));return x.length===y.length&&timingSafeEqual(x,y);};
export function parseSurveillanceCsv(text){
 const rows=[];let header=null;
 for(const line of String(text).replace(/^\uFEFF/,'').split(/\r?\n/)){
  const cells=line.split(',').map(c=>c.trim().replace(/^"|"$/g,'').replace(/\s+/g,' '));
  if(!cells.some(Boolean)||/^-+$/.test(cells.join('')))continue;
  const names=cells.map(c=>c.toUpperCase());
  if(!header){if(names.includes('SYMBOL'))header=names;continue;}
  const rec=Object.fromEntries(header.map((h,i)=>[h,cells[i]??'']));
  if(rec.SYMBOL)rows.push({symbol:rec.SYMBOL.toUpperCase(),isin:rec.ISIN||null,
   stage:rec['ASM STAGE']||rec['ASM STAG']||rec['GSM STAGE']||null,
   timestamp:rec.TIMESTAMP||null});
  if(rows.length>LIMITS.maxRows)throw new Error('too_many_rows');
 }
 if(!header)throw new Error('unexpected_format');
 return rows;
}
export function createNseSurveillanceHandler({env=process.env,fetchImpl=globalThis.fetch,now=()=>new Date()}={}){
 return async(req,res)=>{
  const send=(code,body)=>{res.statusCode=code;res.setHeader('content-type','application/json');res.end(JSON.stringify(body));};
  if(req.method!=='GET')return send(405,{error:'method_not_allowed'});
  const secret=String(env.NSE_SURVEILLANCE_SECRET??'');
  if(!secret)return send(503,{error:'not_configured'});
  if(!eq(req.headers?.[SECRET_HEADER],secret))return send(401,{error:'unauthorized'});
  const out={asm:[],gsm:[],files:[],fetched_at:now().toISOString()};
  try{
   for(const file of FILES){
    let last=null,done=false;
    for(const url of file.urls){
     try{
      const r=await fetchImpl(url,{headers:{'user-agent':'Mozilla/5.0',accept:'text/csv,*/*',referer:'https://www.nseindia.com/reports/asm'},
       signal:AbortSignal.timeout(LIMITS.timeoutMs)});
      if(!r.ok)throw new Error('http_'+r.status);
      const text=await r.text();
      if(Buffer.byteLength(text)>LIMITS.maxBytes||/^\s*</.test(text))throw new Error('unexpected_format');
      const rows=parseSurveillanceCsv(text);
      out[file.kind].push(...rows);
      out.files.push({name:file.name,host:new URL(url).host,rows:rows.length,
       sha256:createHash('sha256').update(text).digest('hex')});
      done=true;break;
     }catch(e){last=e;}
    }
    if(!done)throw last||new Error('fetch_failed');
   }
  }catch(e){return send(502,{error:'upstream_unavailable',detail:String(e?.message||e).slice(0,80)});}
  if(out.asm.length>LIMITS.maxRows||out.gsm.length>LIMITS.maxRows)return send(502,{error:'too_many_rows'});
  return send(200,out);
 };
}
export default createNseSurveillanceHandler();
