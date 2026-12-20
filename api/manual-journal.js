// JM-3 manual trade journal endpoint (Vercel function).
// Auth-guarded GET/POST; see server/manual-journal.mjs. Writes go only
// to manual_trade_journal, never to the paper book. Fail closed (503)
// until MANUAL_JOURNAL_SECRET and a write-capable DB token are set on
// Vercel and schema.sql has been applied (engine.py init).
import {createManualJournalHandler} from '../server/manual-journal.mjs';
export {createManualJournalHandler};
export default createManualJournalHandler();
