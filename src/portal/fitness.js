// WP-52.6b strategy fitness badges (display only; never reorders picks).
//
// Static copy of the J1 matrix in
// automation/paper-trading/strategy_fitness.json (matrix_version
// fitness_v1_provisional, branch feat/market-regime-w52). The JSON is the
// source of truth: if it changes, update this copy in the same change.
// Values are provisional until VVS approves Gate G1; A1-A8 (201-208) rows
// are placeholders until WP-52.8 definitions land. The live regime itself
// is never copied here: it is read from /api/dashboard?view=regime
// (Senior-owned server view) and a missing/failed read shows
// "Regime unavailable", never a guessed badge.
import {useDashboard} from './data';

export const REGIMES = ['bull', 'pullback', 'choppy', 'bear', 'unclassified'];
export const FITNESS_MATRIX_VERSION = 'fitness_v1_provisional';

export const FITNESS_MATRIX = {
  1: {name: "01 Donchian / Turtle baseline", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  2: {name: "02 Supertrend(10,3)", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  3: {name: "03 RSI Pullback in Uptrend", bull: 'partial', pullback: 'best', choppy: 'partial', bear: 'not'},
  4: {name: "04 Dual MA Crossover", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  5: {name: "05 Bollinger Band Reversion (20,2)", bull: 'partial', pullback: 'partial', choppy: 'best', bear: 'not'},
  6: {name: "06 MACD Trend (12,26,9)", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  7: {name: "07 52-Week High Momentum", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  101: {name: "C101 Minervini Trend Template + breakout", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  102: {name: "C102 Connors RSI(2) in uptrend", bull: 'partial', pullback: 'best', choppy: 'partial', bear: 'not'},
  103: {name: "C103 Bollinger squeeze breakout", bull: 'best', pullback: 'partial', choppy: 'partial', bear: 'not'},
  104: {name: "C104 Wilder ADX/DMI trend", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  105: {name: "C105 12-1 cross-sectional momentum", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  106: {name: "C106 Sector-adjusted 12-1 momentum", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  107: {name: "C107 Dual MA + 2x ATR protective stop", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'partial'},
  108: {name: "C108 Dual MA + 20-session time stop", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  109: {name: "C109 Dual MA + ATR position sizing", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'partial'},
  201: {name: "A1 (replay-only, definition pending WP-52.8)", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  202: {name: "A2 (replay-only, definition pending WP-52.8)", bull: 'partial', pullback: 'best', choppy: 'partial', bear: 'not'},
  203: {name: "A3 (replay-only, definition pending WP-52.8)", bull: 'partial', pullback: 'partial', choppy: 'best', bear: 'not'},
  204: {name: "A4 (replay-only, definition pending WP-52.8)", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  205: {name: "A5 (replay-only, definition pending WP-52.8)", bull: 'best', pullback: 'partial', choppy: 'partial', bear: 'not'},
  206: {name: "A6 (replay-only, definition pending WP-52.8)", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'partial'},
  207: {name: "A7 (replay-only, definition pending WP-52.8)", bull: 'best', pullback: 'partial', choppy: 'not', bear: 'not'},
  208: {name: "A8 (replay-only, definition pending WP-52.8)", bull: 'partial', pullback: 'partial', choppy: 'partial', bear: 'partial'},
};

// best|partial|not for a strategy in a regime, mirroring J1 fitness_for:
// unknown strategy, unknown regime or unclassified regime is
// "unclassified" -- shown as such, never guessed.
export function fitnessFor(strategyId, regime) {
  if (!REGIMES.includes(regime) || regime === 'unclassified') return 'unclassified';
  const value = FITNESS_MATRIX[Number(strategyId)]?.[regime];
  return ['best', 'partial', 'not'].includes(value) ? value : 'unclassified';
}

export function builtForRegime(strategyId) {
  const row = FITNESS_MATRIX[Number(strategyId)];
  if (!row) return null;
  return REGIMES.find(r => row[r] === 'best') ?? null;
}

// Normalise a regime prop: a state object from parseRegimePayload /
// useRegime, a bare regime string, or nothing (missing read).
export function regimeState(regime) {
  if (typeof regime === 'string') return REGIMES.includes(regime) ? {status: 'ok', regime} : {status: 'unavailable'};
  if (regime && typeof regime === 'object' && ['loading', 'ok', 'unavailable'].includes(regime.status)) return regime;
  return {status: 'unavailable'};
}

// Exact badge texts (WP-52.6b). Returns {fitness, text}.
export function badgeFor(strategyId, regime) {
  const state = regimeState(regime);
  if (state.status !== 'ok') return {fitness: 'unavailable', text: 'Regime unavailable'};
  const fitness = fitnessFor(strategyId, state.regime);
  if (fitness === 'best') return {fitness, text: 'Best fit for current market'};
  if (fitness === 'partial') return {fitness, text: 'Partial fit'};
  if (fitness === 'not') {
    const built = builtForRegime(strategyId);
    return built ? {fitness, text: `Not for current market — built for ${built}`}
      : {fitness: 'unclassified', text: 'Regime unclassified'};
  }
  return {fitness: 'unclassified', text: 'Regime unclassified'};
}

function parseInputs(inputs) {
  if (inputs && typeof inputs === 'object' && !Array.isArray(inputs)) return inputs;
  if (typeof inputs === 'string') {
    try { const parsed = JSON.parse(inputs); if (parsed && typeof parsed === 'object') return parsed; } catch { /* fall through */ }
  }
  return null;
}

// view=regime payload: {rows: [{trade_date, regime_raw, regime, inputs,
// policy_version, computed_at}]}. Latest trade_date wins; anything
// malformed is unavailable, never a guessed regime.
export function parseRegimePayload(data) {
  const rows = Array.isArray(data?.rows) ? data.rows.filter(r => r && typeof r === 'object') : [];
  const row = rows.filter(r => typeof r.trade_date === 'string' && REGIMES.includes(r.regime))
    .sort((a, b) => a.trade_date.localeCompare(b.trade_date)).at(-1);
  if (!row) return {status: 'unavailable'};
  return {status: 'ok', regime: row.regime, regimeRaw: row.regime_raw ?? null,
    tradeDate: row.trade_date, inputs: parseInputs(row.inputs),
    policyVersion: row.policy_version ?? null, computedAt: row.computed_at ?? null};
}

// One generic view=regime read (existing useDashboard; no data.js change).
// Failed read -> unavailable; still loading with no data -> loading.
export function useRegime(refreshKey = 0) {
  const read = useDashboard({view: 'regime'}, refreshKey);
  if (read.data) return parseRegimePayload(read.data);
  if (read.error) return {status: 'unavailable'};
  return {status: 'loading'};
}
