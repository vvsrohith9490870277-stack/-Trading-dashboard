// Vercel function: authenticated official-NSE ASM/GSM egress fetch.
// Fail closed until NSE_SURVEILLANCE_SECRET is set on Vercel (and the
// same value on Render); no deployment/env change in this branch.
import {createNseSurveillanceHandler} from '../server/nse-surveillance.mjs';
export {createNseSurveillanceHandler};
export default createNseSurveillanceHandler();
