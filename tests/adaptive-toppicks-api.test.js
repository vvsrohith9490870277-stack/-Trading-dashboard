// @vitest-environment node
// WP-52.9a view=adaptive-toppicks (contract C6) + zero contamination:
// book=top_picks output byte-identical with and without adaptive rows.
import {mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions} from '../server/data.mjs';

const clients=[];afterEach(()=>{clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});});
async function fixture(withAdaptive=true){
 const dir=mkdtempSync(join(tmpdir(),'atlas-atp-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(`
 CREATE TABLE paper_top_picks(namespace TEXT NOT NULL,bar_date TEXT NOT NULL,strategy INTEGER NOT NULL,rank INTEGER NOT NULL,state TEXT NOT NULL,label TEXT NOT NULL,symbol TEXT,signal_id TEXT,score REAL,unopposed INTEGER NOT NULL DEFAULT 0,components_json TEXT NOT NULL,candidates_n INTEGER NOT NULL,signals_n INTEGER NOT NULL,missing_n INTEGER NOT NULL DEFAULT 0,excluded_json TEXT NOT NULL DEFAULT '[]',ref_close REAL,shares_at_limit INTEGER,not_affordable INTEGER,limit_inr_used REAL,ranking_version TEXT NOT NULL,created_at TEXT NOT NULL,finalized_at TEXT,PRIMARY KEY(namespace,bar_date,strategy,rank));
 CREATE TABLE adaptive_top_picks(namespace TEXT NOT NULL,bar_date TEXT NOT NULL,strategy INTEGER NOT NULL,rank INTEGER NOT NULL,symbol TEXT,ref_close REAL,shares_at_limit INTEGER,fillable INTEGER,fill_note TEXT,fitness TEXT,regime TEXT,computed_at TEXT,PRIMARY KEY(namespace,bar_date,strategy,rank));`);
 await db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
  args:['paper_v2','2026-12-17',7,1,'FINAL','TOP_PICK','ABB-EQ','sig1',90,0,'{}',3,3,0,'[]',100,150,0,15000,'top_pick_v1','2026-12-17T03:40:00Z','2026-12-17T03:40:00Z']});
 if(withAdaptive){
  await db.batch([
   {sql:'INSERT INTO adaptive_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',args:['adaptive_v1','2026-12-17',101,1,'AAA-EQ',100,150,1,null,'unclassified','unclassified','2026-12-17T12:00:00Z']},
   {sql:'INSERT INTO adaptive_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',args:['adaptive_v1','2026-12-17',101,2,'CCC-EQ',20000,0,0,'not fillable: one share above Rs15,000 limit','unclassified','unclassified','2026-12-17T12:00:00Z']},
   {sql:'INSERT INTO adaptive_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','2026-12-17',101,1,'LEAK-EQ',10,1500,1,null,'best','bull','2026-12-17T12:00:00Z']},
  ],'write');
 }
 return db;
}
async function capture(db,query,now=new Date('2026-12-17T10:00:00Z')){
 const seen=[];const exec=async(sql,args)=>{const rows=(await db.execute({sql,args})).rows;seen.push(sql);return rows;};
 return {seen,out:await readDashboard(parseOptions(query),exec,now)};
}

describe('view=adaptive-toppicks (C6)',()=>{
 it('registered, bounded, adaptive_v1 rows only, cash_gate present',async()=>{
  const db=await fixture();
  const {seen,out}=await capture(db,{view:'adaptive-toppicks',book:'adaptive'});
  expect(out.available).toBe(true);
  expect(out.cash_gate).toBe('green');
  expect(out.rows.map(r=>r.symbol)).toEqual(['AAA-EQ','CCC-EQ']);
  expect(out.rows[0]).toMatchObject({bar_date:'2026-12-17',strategy:101,rank:1,ref_close:100,shares_at_limit:150,fillable:1,fitness:'unclassified',regime:'unclassified'});
  expect(out.rows[1].fillable).toBe(0);
  expect(seen.length).toBeLessThanOrEqual(3);
  expect(seen.every(s=>/LIMIT/i.test(s))).toBe(true);
  expect(seen.join(' ')).not.toMatch(/paper_top_picks|paper_signals/);
 });
 it('empty table reads unavailable, never invented picks',async()=>{
  const db=await fixture(false);
  const {out}=await capture(db,{view:'adaptive-toppicks',book:'adaptive'});
  expect(out.available).toBe(false);expect(out.rows).toEqual([]);
 });
 it('zero contamination: book=top_picks byte-identical with/without adaptive rows',async()=>{
  const a=await capture(await fixture(true),{view:'toppicks',book:'top_picks'});
  const b=await capture(await fixture(false),{view:'toppicks',book:'top_picks'});
  expect(JSON.stringify(a.out)).toBe(JSON.stringify(b.out));
 });
});
