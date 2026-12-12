import {useEffect,useRef,useState} from 'react';
import {manualFetchOptions,takeManualRefresh} from './refreshToken';
// Turso read budget (fix/dashboard-read-burn): automation views (scan,
// analytics, qualifiers, prefilter) change at most once a day, so mount
// and five-minute timer loads never pass refresh=1/no-store — the API's
// per-view cache and the CDN absorb repeat and multi-tab reads. Only an
// explicit Refresh-button click carries the manual flag in its refresh
// token and may bypass the caches.
export function useAutomation(view,refreshKey=0,params={}){const [data,setData]=useState(null),[error,setError]=useState(''),[busy,setBusy]=useState(false);const seenToken=useRef(null);const query=new URLSearchParams({view,...params}).toString();useEffect(()=>{const manual=takeManualRefresh(seenToken,refreshKey);const c=new AbortController();setBusy(true);setError('');setData(null);fetch('/api/dashboard?'+query+(manual?'&refresh=1':''),manualFetchOptions(manual,{signal:c.signal})).then(async r=>{const d=await r.json();if(!r.ok||d.available===false)throw Error(d.error?.message??d.message??'This automated read is unavailable.');return d;}).then(setData).catch(e=>{if(e.name!=='AbortError')setError(e.message);}).finally(()=>{if(!c.signal.aborted)setBusy(false);});return()=>c.abort();},[query,refreshKey]);return {data,error,busy};}
