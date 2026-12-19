const nf = (d) => new Intl.NumberFormat('en-IN', {minimumFractionDigits: d, maximumFractionDigits: d});
export const isNum = v => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v));
export function fmt(v, d = 2) { return isNum(v) ? nf(d).format(Number(v)) : '—'; }
export function inr(v, d = 2) { return isNum(v) ? (Number(v) < 0 ? '−₹' : '₹') + nf(d).format(Math.abs(Number(v))) : '—'; }
export function signedInr(v, d = 2) { return isNum(v) ? (Number(v) > 0 ? '+' : '') + inr(v, d) : '—'; }
export function pct(v, d = 1, signed = false) { return isNum(v) ? (signed && Number(v) > 0 ? '+' : '') + nf(d).format(Number(v)) + '%' : '—'; }
export function tone(v) { return !isNum(v) ? 'flat' : Number(v) > 0 ? 'up' : Number(v) < 0 ? 'down' : 'flat'; }
export function ticker(symbol) { return String(symbol ?? '').replace(/-EQ$/, ''); }
export function istTime(v, withDate = true) {
  if (!v) return '—';
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return '—';
  return new Intl.DateTimeFormat('en-IN', {timeZone: 'Asia/Kolkata', ...(withDate ? {day: '2-digit', month: 'short'} : {}), hour: '2-digit', minute: '2-digit', hour12: false}).format(d) + ' IST';
}
// Same as istTime but with seconds, for audit rows where same-minute events must stay distinguishable.
export function istTimeSec(v, withDate = true) {
  if (!v) return '—';
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return '—';
  return new Intl.DateTimeFormat('en-IN', {timeZone: 'Asia/Kolkata', ...(withDate ? {day: '2-digit', month: 'short'} : {}), hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false}).format(d) + ' IST';
}
export const STRATEGY_NAMES = ['Donchian / Turtle', 'Supertrend', 'RSI Pullback', 'Dual MA', 'Bollinger Reversion', 'MACD Trend', '52W Momentum'];
export const STRATEGY_HUES = ['#6c7cff', '#ff8a4c', '#2bb8a3', '#e35d9c', '#c9a227', '#4aa3df', '#9b6bff'];
// Adaptive book names: static copy of the J5 registry_summary names in
// public/data/adaptive-candidates.json (source of truth). A1-A8 names
// already carry their A-code; C101-C109 do not.
export const ADAPTIVE_STRATEGY_NAMES = {
  101: 'Minervini Trend Template + breakout',
  102: 'Connors RSI(2) in uptrend',
  103: 'Bollinger squeeze breakout (Method I)',
  104: 'Wilder ADX/DMI trend',
  105: '12-1 cross-sectional momentum (adapted)',
  106: 'Sector-adjusted 12-1 momentum (top 30)',
  107: 'Dual MA crossover (S4) + 2x ATR(14) protective stop',
  108: 'Dual MA crossover (S4) + 20-session time stop (not profitable)',
  109: 'Dual MA crossover (S4) + ATR-based position sizing',
  201: 'A1 Volume-confirmed 55-session breakout',
  202: 'A2 Pullback cross above SMA20 in uptrend',
  203: 'A3 Williams %R oversold bounce in range',
  204: 'A4 63-session strength breakout',
  205: 'A5 NR7 contraction breakout',
  206: 'A6 Defensive low-volatility trend',
  207: 'A7 Gap-and-go momentum',
  208: 'A8 Balanced multi-factor score',
};
const ADAPTIVE_HUES = ['#7c5cff', '#ff6b9d', '#00a896', '#f4a259', '#5b8e7d', '#bc4b51',
  '#3a86ff', '#8338ec', '#ff006e', '#fb5607', '#ffbe0b', '#06d6a0', '#118ab2',
  '#073b4c', '#9d4edd', '#2a9d8f', '#e76f51'];
export function strategyName(id) {
  const n = Number(id);
  return STRATEGY_NAMES[n - 1] ?? ADAPTIVE_STRATEGY_NAMES[n] ?? `Strategy ${id}`;
}
// Short code: S1-S7 frozen, C101-C109 shadow, A1-A8 replay-only.
export function strategyCode(id) {
  const n = Number(id);
  if (n >= 1 && n <= 7) return `S${n}`;
  if (n >= 101 && n <= 109) return `C${n}`;
  if (n >= 201 && n <= 208) return `A${n - 200}`;
  return `Strategy ${id}`;
}
export function strategyHue(id) {
  const n = Number(id);
  if (n >= 1 && n <= 7) return STRATEGY_HUES[n - 1];
  const adaptive = [...Array(9)].map((_, i) => 101 + i).concat([...Array(8)].map((_, i) => 201 + i));
  const i = adaptive.indexOf(n);
  return i >= 0 ? ADAPTIVE_HUES[i] : '#8a8f98';
}
