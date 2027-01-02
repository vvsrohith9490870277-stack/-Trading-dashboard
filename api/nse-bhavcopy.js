// Vercel function: authenticated official-NSE Bhavcopy egress fetch.
// Fail closed until NSE_BHAVCOPY_SECRET (or the existing
// NSE_SURVEILLANCE_SECRET) is set on Vercel and Render; no deploy here.
import {createNseBhavcopyHandler} from '../server/nse-bhavcopy.mjs';
export {createNseBhavcopyHandler};
export default createNseBhavcopyHandler();
