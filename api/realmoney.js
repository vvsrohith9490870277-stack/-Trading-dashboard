// N7: GET /api/realmoney?view=latest — read-only proxy/normaliser for
// the Render evening report (GET /realmoney/latest). Same ?view pattern
// as api/dashboard.js; the only view is "latest". No writes anywhere.
import {readRealMoney} from '../server/realmoney-read.mjs';
export function createHandler(reader=readRealMoney){return async function handler(req,res){
 res.setHeader('Content-Type','application/json; charset=utf-8');res.setHeader('Cache-Control','no-store');res.setHeader('X-Content-Type-Options','nosniff');
 if(req.method!=='GET'){res.setHeader('Allow','GET');return res.status(405).json({error:{code:'METHOD_NOT_ALLOWED',message:'Read-only endpoint. Use GET.'}});}
 const view=req.query?.view??'latest';
 if(view!=='latest')return res.status(400).json({error:{code:'BAD_REQUEST',message:'Invalid view. Use view=latest.'}});
 try{const data=await reader();
  // The evening report changes once a day: let the CDN hold an
  // available report briefly; an unavailable one must never stick.
  if(data?.available)res.setHeader('Cache-Control','public, s-maxage=300, stale-while-revalidate=300');
  return res.status(200).json(data);
 }catch{console.error(JSON.stringify({event:'realmoney_read_failed',at:new Date().toISOString()}));return res.status(503).json({error:{code:'READ_FAILED',message:'Real-money report read failed.'}});}
};}
export default createHandler();
