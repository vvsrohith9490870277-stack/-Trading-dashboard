// dashboard_daily_summary reader (WP-52.5). Kept in its own module so
// the server read modules contain no write SQL: the Gate-G1 DDL below
// is code only, never executed by this reader or anywhere in WP-52.5.
const missingTable=e=>/no such (table|column)/i.test(String(e?.message??''));
// ---- dashboard_daily_summary reader (WP-52.5) ------------------------------
// One stored JSON payload per (book, view, trade_date), written by the
// evening summary writers (WP-52.7a/52.9a) so daily views can be served
// from a single PK seek instead of rescanning the ledger. This WP ships
// the reader and the DDL as code only: the DDL is never executed here
// and must not be applied to a real DB until VVS opens Gate G1. Until
// then (table missing), and whenever no row exists for the exact
// trade_date or the stored payload is unreadable, the reader falls back
// to the caller's live read — a summary is never guessed, and a stale
// summary for another day is never substituted.
export const DASHBOARD_DAILY_SUMMARY_DDL='CREATE TABLE IF NOT EXISTS dashboard_daily_summary(book TEXT NOT NULL,view TEXT NOT NULL,trade_date TEXT NOT NULL,payload_json TEXT NOT NULL,computed_at TEXT NOT NULL,PRIMARY KEY(book,view,trade_date))';
// Views whose payload changes at most once a day and may be summary-backed
// for any book (api/dashboard.js gives them the 10-minute TTL).
export const SUMMARY_BACKED_VIEWS=Object.freeze(['analytics','scan','qualifiers','prefilter','toppicks-performance','results-2week','eod-breakdown','regime','adaptive-toppicks']);
// Adaptive-book views are EOD/summary written (WP-52.7a), so for
// book=adaptive these daily views may also use the summary TTL; the same
// views on the live paper book stay on the short live TTL.
export const ADAPTIVE_SUMMARY_VIEWS=Object.freeze(['overview','positions','trades','fills','signals','toppicks','analytics','regime','adaptive-toppicks']);
const SUMMARY_BOOK=/^[a-z][a-z0-9_]{0,31}$/;
const SUMMARY_VIEW=/^[a-z][a-z0-9-]{0,47}$/;
const SUMMARY_DAY=/^\d{4}-\d{2}-\d{2}$/;
function summaryKey({book,view,tradeDate}={}){
 if(typeof book!=='string'||!SUMMARY_BOOK.test(book))throw new Error('BAD_REQUEST');
 if(typeof view!=='string'||!SUMMARY_VIEW.test(view))throw new Error('BAD_REQUEST');
 if(typeof tradeDate!=='string'||!SUMMARY_DAY.test(tradeDate))throw new Error('BAD_REQUEST');
 const parsed=new Date(tradeDate+'T00:00:00Z');
 if(Number.isNaN(parsed.getTime())||parsed.toISOString().slice(0,10)!==tradeDate)throw new Error('BAD_REQUEST');
 return {book,view,tradeDate};
}
// Stored summary for the exact (book, view, trade_date), or null when the
// table/row does not exist yet or the payload is not a JSON object.
export async function readDailySummary(select,options){
 const {book,view,tradeDate}=summaryKey(options);
 let rows;
 try{rows=await select('SELECT payload_json,computed_at FROM dashboard_daily_summary WHERE book=? AND view=? AND trade_date=? LIMIT 1',[book,view,tradeDate]);}
 catch(e){if(missingTable(e))return null;throw e;}
 const row=rows?.[0];if(!row)return null;
 let data;try{data=JSON.parse(row.payload_json);}catch{return null;}
 if(!data||typeof data!=='object'||Array.isArray(data))return null;
 return {source:'summary',book,view,trade_date:tradeDate,computed_at:typeof row.computed_at==='string'?row.computed_at:null,data};
}
// Summary when present, otherwise the caller's live read (exactly once).
export async function readSummaryOrLive(select,options,live){
 const {book,view,tradeDate}=summaryKey(options);
 const hit=await readDailySummary(select,{book,view,tradeDate});
 if(hit)return hit;
 return {source:'live',book,view,trade_date:tradeDate,computed_at:null,data:await live()};
}
