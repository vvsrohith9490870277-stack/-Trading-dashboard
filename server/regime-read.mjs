// Contract C3 (WP-52.7a): view=regime returns the last 60 rows of
// market_regime_daily (written by Junior Muse WP-52.6a), newest first:
// {rows:[{trade_date,regime_raw,regime,inputs,policy_version,computed_at}]}.
// One PK range read (trade_date <= today, ORDER BY trade_date DESC
// LIMIT 60), cached in-process for 10 minutes so routine polls do not
// re-read Turso. A missing table (regime writer not landed yet) is an
// honest empty list, never invented regimes.
export const REGIME_TTL_MS = 10 * 60 * 1000;
export const REGIME_SQL = 'SELECT trade_date,regime_raw,regime,inputs_json,policy_version,computed_at FROM market_regime_daily WHERE trade_date<=? ORDER BY trade_date DESC LIMIT 60';
const REGIMES = ['bull', 'pullback', 'choppy', 'bear', 'unclassified'];
let cache = null;
export function resetRegimeCache() { cache = null; }
const dayOf = now => new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit'}).format(now);
export async function readRegime(select, now = new Date()) {
  if (cache && now.getTime() - cache.at < REGIME_TTL_MS) return cache.value;
  let rows;
  try { rows = await select(REGIME_SQL, [dayOf(now)]); }
  catch (e) {
    if (!/no such (table|column)/i.test(String(e?.message ?? ''))) throw e;
    rows = [];
  }
  const value = {rows: rows.map(r => {
    let inputs = {};
    try { const parsed = JSON.parse(r.inputs_json ?? '{}'); if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) inputs = parsed; } catch { /* unreadable inputs stay empty, never guessed */ }
    return {
      trade_date: r.trade_date,
      regime_raw: REGIMES.includes(r.regime_raw) ? r.regime_raw : 'unclassified',
      regime: REGIMES.includes(r.regime) ? r.regime : 'unclassified',
      inputs,
      policy_version: typeof r.policy_version === 'string' ? r.policy_version : null,
      computed_at: typeof r.computed_at === 'string' ? r.computed_at : null,
    };
  })};
  cache = {at: now.getTime(), value};
  return value;
}
