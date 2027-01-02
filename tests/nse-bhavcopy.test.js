import {describe,it,expect} from 'vitest';
import {createNseBhavcopyHandler,SECRET_HEADER} from '../server/nse-bhavcopy.mjs';
function res(){return {statusCode:0,headers:{},setHeader(k,v){this.headers[k.toLowerCase()]=v;},end(b){this.body=b;}};}
const env={NSE_BHAVCOPY_SECRET:'s'};
const req=(url='/api/nse-bhavcopy?date=2026-12-31',headers={[SECRET_HEADER]:'s'})=>({method:'GET',url,headers});
describe('nse bhavcopy egress',()=>{
 it('fails closed without/with wrong secret',async()=>{
  let r=res();await createNseBhavcopyHandler({env:{}})(req(),r);expect(r.statusCode).toBe(503);
  r=res();await createNseBhavcopyHandler({env})(req('/api/nse-bhavcopy?date=2026-12-31',{[SECRET_HEADER]:'x'}),r);expect(r.statusCode).toBe(401);
 });
 it('rejects bad, future and pre-UDiFF dates without upstream fetch',async()=>{
  let calls=0;const fetchImpl=async()=>{calls++;throw new Error('no');};
  for(const d of ['31-12-2026','2026-02-30','2027-01-02','2024-07-07','2026-12-31&url=https://evil.example']){
   const r=res();await createNseBhavcopyHandler({env,fetchImpl,now:()=>new Date('2027-01-01T12:00:00Z')})(req('/api/nse-bhavcopy?date='+encodeURIComponent(d)),r);
   expect(r.statusCode).toBe(400);
  }
  expect(calls).toBe(0);
 });
 it('returns valid allowlisted file bytes with form header',async()=>{
  const seen=[];const zip=Buffer.from([0x50,0x4b,3,4,1,2]);
  const fetchImpl=async(url)=>{seen.push(url);return {ok:true,status:200,arrayBuffer:async()=>zip};};
  const r=res();await createNseBhavcopyHandler({env,fetchImpl,now:()=>new Date('2027-01-01T12:00:00Z')})(req(),r);
  expect(r.statusCode).toBe(200);expect(Buffer.from(r.body)).toEqual(zip);
  expect(r.headers['x-bhavcopy-form']).toBe('udiff');
  expect(seen).toEqual(['https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20261231_F_0000.csv.zip']);
 });
 it('upstream 403 on every form is 502, all 404 is 404',async()=>{
  for(const [status,want] of [[403,502],[404,404]]){
   const r=res();await createNseBhavcopyHandler({env,fetchImpl:async()=>({ok:false,status,arrayBuffer:async()=>new ArrayBuffer(0)}),now:()=>new Date('2027-01-01T12:00:00Z')})(req(),r);
   expect(r.statusCode).toBe(want);expect(JSON.parse(r.body).error).toBeTruthy();
  }
 });
});
