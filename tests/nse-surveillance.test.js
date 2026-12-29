import {describe,it,expect} from 'vitest';
import {createNseSurveillanceHandler,parseSurveillanceCsv,SECRET_HEADER} from '../server/nse-surveillance.mjs';
const csv=(sym,stage='Stage I')=>`SYMBOL,ISIN,ASM Stage,TIMESTAMP\n${sym},INE000,${stage},09-Nov-2026\n`;
function res(){return {statusCode:0,headers:{},setHeader(k,v){this.headers[k]=v;},end(b){this.body=JSON.parse(b);}};}
describe('nse surveillance egress',()=>{
 it('parses archive csv and rejects html',()=>{
  expect(parseSurveillanceCsv(csv('INFY'))[0].symbol).toBe('INFY');
  expect(()=>parseSurveillanceCsv('<html>x</html>')).toThrow();
 });
 it('fails closed without/with wrong secret',async()=>{
  let r=res();await createNseSurveillanceHandler({env:{}})({method:'GET',headers:{}},r);expect(r.statusCode).toBe(503);
  r=res();await createNseSurveillanceHandler({env:{NSE_SURVEILLANCE_SECRET:'s'}})({method:'GET',headers:{[SECRET_HEADER]:'x'}},r);expect(r.statusCode).toBe(401);
 });
 it('mirror fallback, bounded fixed files',async()=>{
  const seen=[];
  const fetchImpl=async(url)=>{seen.push(url);
   if(url.includes('nsearchives'))return {ok:false,status:403,text:async()=>''};
   return {ok:true,status:200,text:async()=>csv(url.includes('GSM')?'TCS':'INFY')};};
  const r=res();
  await createNseSurveillanceHandler({env:{NSE_SURVEILLANCE_SECRET:'s'},fetchImpl,now:()=>new Date('2026-11-09T00:00:00Z')})({method:'GET',headers:{[SECRET_HEADER]:'s'}},r);
  expect(r.statusCode).toBe(200);expect(r.body.asm).toHaveLength(2);expect(r.body.gsm).toHaveLength(1);
  expect(r.body.fetched_at).toBe('2026-11-09T00:00:00.000Z');
  expect(r.body.files.map(f=>f.name)).toEqual(['Long_Term_ASM.csv','Short_Term_ASM.csv','GSM.csv']);
  expect(r.body.files.every(f=>f.host==='archives.nseindia.com'&&f.sha256&&typeof f.rows==='number')).toBe(true);expect(seen).toHaveLength(6);
 });
});
