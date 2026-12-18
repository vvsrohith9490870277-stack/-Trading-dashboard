// WP-52.5 request coalescing: identical concurrent dashboard requests
// share one fetch, and a page-1 limit=25 read may share a concurrent
// limit=100 read of the same view (Performance/PaperDesk useAllPages vs
// LedgerBrowser PagedTab) by slicing rows. Fetch is stubbed; no network.
import React from 'react';
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest';
import {cleanup,renderHook,waitFor} from '@testing-library/react';
import {clearDashboardInFlight,clearStaticCache,fetchAllPages,useDashboard} from '../src/portal/data';
import {refreshToken} from '../src/refreshToken';

function deferredFetch(payload){
  let resolve,reject;const gate=new Promise((res,rej)=>{resolve=res;reject=rej;});
  const fetcher=vi.fn(()=>gate.then(()=>({ok:true,json:async()=>payload})));
  vi.stubGlobal('fetch',fetcher);
  return {fetcher,resolve,reject};
}
const rows=n=>Array.from({length:n},(_,i)=>({id:i+1,symbol:`S${i}-EQ`}));

beforeEach(()=>{clearStaticCache();clearDashboardInFlight?.();window.history.replaceState(null,'','/');});
afterEach(()=>{cleanup();vi.unstubAllGlobals();clearDashboardInFlight?.();});

describe('request coalescing',()=>{
  it('3 mounts of the identical request share 1 fetch',async()=>{
    const {fetcher,resolve}=deferredFetch({total:2,page:1,limit:100,rows:rows(2)});
    const params={view:'trades',page:'1',limit:'100',scope:'all'};
    const a=renderHook(()=>useDashboard(params,0));
    const b=renderHook(()=>useDashboard(params,0));
    const c=renderHook(()=>useDashboard(params,0));
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(a.result.current.loading).toBe(true);
    resolve();
    await waitFor(()=>expect(a.result.current.data?.total).toBe(2));
    expect(b.result.current.data.total).toBe(2);
    expect(c.result.current.data.rows).toHaveLength(2);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it('limit=25 shares a concurrent limit=100 page-1 read by slicing rows',async()=>{
    const {fetcher,resolve}=deferredFetch({total:40,page:1,limit:100,totalCapped:false,rows:rows(40)});
    const big=renderHook(()=>useDashboard({view:'positions',page:'1',limit:'100',scope:'all'},0));
    const small=renderHook(()=>useDashboard({view:'positions',page:'1',limit:'25',scope:'all'},0));
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(String(fetcher.mock.calls[0][0])).toContain('limit=100');
    resolve();
    await waitFor(()=>expect(small.result.current.data?.rows).toHaveLength(25));
    expect(small.result.current.data).toMatchObject({total:40,limit:25,page:1,totalCapped:false});
    expect(small.result.current.data.rows[24].id).toBe(25);
    expect(big.result.current.data.rows).toHaveLength(40);
    expect(big.result.current.data.limit).toBe(100);
  });
  it('limit=100 never shares a smaller limit=25 read, and different params never share',async()=>{
    const {fetcher,resolve}=deferredFetch({total:40,page:1,limit:25,rows:rows(25)});
    renderHook(()=>useDashboard({view:'positions',page:'1',limit:'25',scope:'all'},0));
    renderHook(()=>useDashboard({view:'positions',page:'1',limit:'100',scope:'all'},0));
    renderHook(()=>useDashboard({view:'positions',page:'1',limit:'25',scope:'all',strategy:'1'},0));
    renderHook(()=>useDashboard({view:'positions',page:'2',limit:'25',scope:'all'},0));
    expect(fetcher).toHaveBeenCalledTimes(4);
    resolve();
  });
  it('a manual refresh never shares a routine in-flight read',async()=>{
    const {fetcher,resolve}=deferredFetch({total:0,page:1,limit:25,rows:[]});
    const routine=refreshToken(0,false),manual=refreshToken(1,true);
    renderHook(()=>useDashboard({view:'trades',page:'1',limit:'25'},routine));
    renderHook(()=>useDashboard({view:'trades',page:'1',limit:'25'},manual));
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(String(fetcher.mock.calls[1][0])).toContain('refresh=1');
    resolve();
  });
  it('unmounting one subscriber does not abort the shared fetch for the others',async()=>{
    const {fetcher,resolve}=deferredFetch({total:1,page:1,limit:25,rows:rows(1)});
    const params={view:'fills',page:'1',limit:'25'};
    const a=renderHook(()=>useDashboard(params,0));
    const b=renderHook(()=>useDashboard(params,0));
    expect(fetcher).toHaveBeenCalledTimes(1);
    const signal=fetcher.mock.calls[0][1]?.signal;
    a.unmount();
    expect(signal?.aborted).toBe(false);
    resolve();
    await waitFor(()=>expect(b.result.current.data?.total).toBe(1));
  });
  it('when every subscriber leaves, the next mount fetches fresh (pending never sticks)',async()=>{
    const first=deferredFetch({total:1,page:1,limit:25,rows:rows(1)});
    const params={view:'toppicks'};
    const a=renderHook(()=>useDashboard(params,0));
    expect(first.fetcher).toHaveBeenCalledTimes(1);
    a.unmount();
    expect(first.fetcher.mock.calls[0][1]?.signal?.aborted).toBe(true);
    const second=deferredFetch({available:true,total:0,rows:[]});
    const b=renderHook(()=>useDashboard(params,0));
    expect(second.fetcher).toHaveBeenCalledTimes(1);
    second.resolve();
    await waitFor(()=>expect(b.result.current.data?.available).toBe(true));
  });
  it('a shared failure reaches every subscriber and the next read retries',async()=>{
    let calls=0;
    vi.stubGlobal('fetch',vi.fn(async()=>{calls++;if(calls===1)throw new Error('network down');return {ok:true,json:async()=>({total:0,rows:[]})};}));
    const params={view:'signals',page:'1',limit:'25'};
    const a=renderHook(()=>useDashboard(params,0));
    const b=renderHook(()=>useDashboard(params,0));
    await waitFor(()=>expect(a.result.current.error).toBe('network down'));
    expect(b.result.current.error).toBe('network down');
    expect(calls).toBe(1);
    const c=renderHook(()=>useDashboard(params,0));
    await waitFor(()=>expect(c.result.current.data?.total).toBe(0));
    expect(calls).toBe(2);
  });
  it('fetchAllPages shares its page-1 limit=100 read with a concurrent hook',async()=>{
    const {fetcher,resolve}=deferredFetch({total:2,page:1,limit:100,rows:rows(2)});
    const hook=renderHook(()=>useDashboard({view:'trades',page:'1',limit:'100'},0));
    const all=fetchAllPages({view:'trades'});
    expect(fetcher).toHaveBeenCalledTimes(1);
    resolve();
    const out=await all;
    expect(out).toMatchObject({total:2,complete:true});
    expect(out.rows).toHaveLength(2);
    await waitFor(()=>expect(hook.result.current.data?.total).toBe(2));
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it('fetchAllPages never calls a capped total complete',async()=>{
    vi.stubGlobal('fetch',vi.fn(async()=>({ok:true,json:async()=>({total:100,totalCapped:true,page:1,limit:100,rows:rows(100)})})));
    const out=await fetchAllPages({view:'trades'});
    expect(out.complete).toBe(false);
    expect(out.meta.totalCapped).toBe(true);
  });
});
