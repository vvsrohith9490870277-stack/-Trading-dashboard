import {useEffect,useState} from 'react';
// Turso read budget (fix/dashboard-read-burn): automation views (scan,
// analytics, qualifiers, prefilter) change at most once a day, so routine
// loads never pass refresh=1/no-store — the API's per-view cache and the
// CDN absorb repeat and multi-tab reads instead of rescanning Turso on
// every five-minute auto-refresh.
export function useAutomation(view,refreshKey=0,params={}){const [data,setData]=useState(null),[error,setError]=useState(''),[busy,setBusy]=useState(false);const query=new URLSearchParams({view,...params}).toString();useEffect(()=>{const c=new AbortController();setBusy(true);setError('');setData(null);fetch('/api/dashboard?'+query,{signal:c.signal}).then(async r=>{const d=await r.json();if(!r.ok||d.available===false)throw Error(d.error?.message??d.message??'This automated read is unavailable.');return d;}).then(setData).catch(e=>{if(e.name!=='AbortError')setError(e.message);}).finally(()=>{if(!c.signal.aborted)setBusy(false);});return()=>c.abort();},[query,refreshKey]);return {data,error,busy};}
