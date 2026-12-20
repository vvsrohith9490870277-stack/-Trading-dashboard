import {parseOptions,readDashboard,publicError} from '../server/data.mjs';
import {ADAPTIVE_SUMMARY_VIEWS} from '../server/dashboard-summary.mjs';
const cache=new Map(),clients=new Map();
// Turso read budget: a successful read may be served by the Vercel CDN for 60 s
// (and stale for 5 min while it revalidates), so many open tabs cost one
// database read per minute per URL. Errors and rejections stay no-store.
export const CACHE_OK='public, s-maxage=60, stale-while-revalidate=300';
// Turso read budget (fix/dashboard-read-burn): views whose underlying data
// changes at most once a day (morning scan, EOD analytics, top-pick
// tracking, 14-day results, one clicked EOD breakdown day) may be served from this in-memory cache and
// the CDN for 10 minutes; top picks and symbol history for 5 minutes.
// Live views (overview, positions, fills, signals, runs, quotes, ledger)
// keep the 20-second in-memory TTL and 60-second CDN TTL. An explicit
// refresh=1 always bypasses the in-memory cache, so a manual Refresh
// still forces a fresh read.
export const VIEW_TTL_MS={scan:600000,analytics:600000,qualifiers:600000,prefilter:600000,toppicks:300000,'toppicks-performance':600000,'results-2week':600000,'eod-breakdown':600000,history:300000,'history-batch':300000,regime:600000,'adaptive-toppicks':600000,backtest_overview:600000,signal_backtest:600000};
export const DEFAULT_TTL_MS=20000;
// WP-52.5 summary-backed views: daily payloads (dashboard_daily_summary
// reader in server/ledger-read.mjs) carry the 10-minute TTL above,
// including the WP-52.7a/52.9a regime and adaptive-toppicks views
// registered here ahead of their readers. The adaptive book is
// EOD/summary written, so its daily views use the summary TTL too; the
// same views on the live paper book keep the 20-second live TTL.
export const SUMMARY_TTL_MS=600000;
export function ttlForView(view,book){
 if(VIEW_TTL_MS[view])return VIEW_TTL_MS[view];
 if(book==='adaptive'&&ADAPTIVE_SUMMARY_VIEWS.includes(view))return SUMMARY_TTL_MS;
 return DEFAULT_TTL_MS;
}
export function resetDashboardCache(){cache.clear();}
export function createHandler(reader=readDashboard){return async function handler(req,res){
 res.setHeader('Content-Type','application/json; charset=utf-8');res.setHeader('Cache-Control','no-store');res.setHeader('X-Content-Type-Options','nosniff');
 if(req.method!=='GET'){res.setHeader('Allow','GET');return res.status(405).json({error:{code:'METHOD_NOT_ALLOWED',message:'Read-only endpoint. Use GET.'}});}
 const now=Date.now();const ip=String(req.headers['x-forwarded-for']??req.socket?.remoteAddress??'unknown').split(',')[0].trim().slice(0,100);
 const bucket=clients.get(ip);if(bucket&&now-bucket.at<60000){bucket.count++;if(bucket.count>90){res.setHeader('Retry-After','60');return res.status(429).json({error:{code:'RATE_LIMITED',message:'Please wait a minute before refreshing.'}});}}else clients.set(ip,{at:now,count:1});
 if(clients.size>2000)for(const[k,v]of clients)if(now-v.at>60000||clients.size>2000)clients.delete(k);
 try{const options=parseOptions(req.query??{});const {forceRefresh,...readOptions}=options;const key=JSON.stringify(readOptions);let value=cache.get(key);
  const ttl=ttlForView(readOptions.view,readOptions.book);
  // Insights is served from the normal cache, never refresh=1: a
  // forced re-read would bypass the cache for a page Senior reads
  // twice a day, and the findings do not change that fast.
  const bypass=forceRefresh&&readOptions.view!=='insights';
  // A 200 carrying available:false / error is a transient read blip, not
  // data: never store it in the in-memory cache and answer no-store, so
  // it cannot stick for the view's full TTL (up to 10 minutes).
  const cacheable=data=>!(data?.available===false||data?.error);
  if(bypass||!value||now-value.at>ttl){const data=await reader(readOptions);value={at:now,data};if(cacheable(data)){if(cache.size>=200)cache.delete(cache.keys().next().value);cache.set(key,value);}}
  res.setHeader('Cache-Control',!cacheable(value.data)?'no-store':ttl>DEFAULT_TTL_MS?`public, s-maxage=${Math.floor(ttl/1000)}, stale-while-revalidate=300`:CACHE_OK);return res.status(200).json({...value.data,cacheAgeSeconds:Math.floor((now-value.at)/1000)});
 }catch(error){const bad=error.message==='BAD_REQUEST',safe=bad?{code:'BAD_REQUEST',message:'Invalid view or pagination parameters.'}:publicError(error);if(!bad)console.error(JSON.stringify({event:'dashboard_read_failed',code:safe.code,at:new Date().toISOString()}));return res.status(bad?400:503).json({error:safe});}
};}
export default createHandler();
