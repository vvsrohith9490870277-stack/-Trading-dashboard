// JM-2 (W53): Action Sheet maths. Pure helpers, no fetching, so the
// morning/evening home screen and its Vitest tests share one source.
//
// Locked-in manual rules live ONLY in the ONE shared config
// automation/paper-trading/manual_rules.json (source: W53 brief,
// VVS rules), imported here and by JM-1's Python digest/alerts from
// the identical file. Nothing here invents
// a price: a missing reference close or stop yields nulls, shown as
// unavailable, never zero.

import manualRules from '../automation/paper-trading/manual_rules.json';

export const GAP_SKIP_PCT = manualRules.gap_skip_pct;
export const GTT_LIMIT_FACTOR = manualRules.gtt_limit_factor;
export const RISK_PER_TRADE_INR = manualRules.risk_per_trade_inr;
export const TICKET_MIN_INR = manualRules.ticket_min_inr;
export const TICKET_MAX_INR = manualRules.ticket_max_inr;
export const SLEEVE_INR = manualRules.sleeve_inr;
export const MAX_SLOTS = manualRules.max_slots;
export const PAPER_TICKET_INR = manualRules.paper_ticket_inr;
export const BROKERS = ['Groww', 'Upstox', 'Fyers'];

const num = v => (v === null || v === undefined || v === '' || !Number.isFinite(Number(v)) ? null : Number(v));
const round2 = v => (v === null ? null : Math.round(v * 100) / 100);

// Morning before the 15:30 IST close, evening from 15:30 IST (brief:
// morning 09:15 layout, evening 18:00 layout; the switch is the close).
export function actionSheetMode(now = new Date()) {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false,
  }).formatToParts(now);
  const hour = Number(parts.find(p => p.type === 'hour')?.value ?? 0) % 24;
  const minute = Number(parts.find(p => p.type === 'minute')?.value ?? 0);
  return hour * 60 + minute < 15 * 60 + 30 ? 'morning' : 'evening';
}

// Highest entry still allowed: reference close + 1.5%. Above this the
// pick is skipped for the day (gap-skip ceiling).
export function maxEntryPrice(refClose) {
  const ref = num(refClose);
  return ref === null || ref <= 0 ? null : round2(ref * (1 + GAP_SKIP_PCT / 100));
}

// GTT sell limit sits 0.5% below the stop trigger so a fast fall still
// fills instead of jumping over a limit placed exactly at the trigger.
export function gttLimitPrice(stop) {
  const s = num(stop);
  return s === null || s <= 0 ? null : round2(s * GTT_LIMIT_FACTOR);
}

// Risk-first quantity. Sized at the worst allowed entry (the +1.5%
// ceiling) so the ₹200 risk budget holds even if VVS buys at the
// ceiling: qty = floor(200 / (entry - stop)), then capped so the
// ticket stays within ₹5,000 and within the sleeve money left.
// Returns null when entry/stop cannot support sizing (missing stop,
// stop at/above entry); qty 0 when one share already breaks a cap.
export function riskFirstQty({entry, stop, sleeveLeftInr = SLEEVE_INR} = {}) {
  const e = num(entry), s = num(stop), left = num(sleeveLeftInr);
  if (e === null || e <= 0 || s === null || s <= 0 || s >= e || left === null) return null;
  const byRisk = Math.floor(RISK_PER_TRADE_INR / (e - s));
  const byTicket = Math.floor(TICKET_MAX_INR / e);
  const bySleeve = Math.floor(Math.max(0, left) / e);
  const qty = Math.max(0, Math.min(byRisk, byTicket, bySleeve));
  const notional = round2(qty * e);
  return {
    qty,
    notionalInr: notional,
    riskInr: round2(qty * (e - s)),
    cappedBy: qty === 0 ? (bySleeve === 0 ? 'sleeve' : byTicket === 0 ? 'ticket' : 'risk')
      : qty === byRisk && byRisk <= byTicket && byRisk <= bySleeve ? 'risk'
      : qty === byTicket && byTicket <= bySleeve ? 'ticket' : 'sleeve',
    belowTicketMin: qty > 0 && notional < TICKET_MIN_INR,
  };
}

// One actionable buy from a rank-1 top-pick row, or null when the row
// is not buyable by hand today. Stale envelopes, late finals, bear
// regime and unfillable manual buys are never actionable.
export function actionableBuy(row, {stale = false, regime = null, sleeveLeftInr = SLEEVE_INR} = {}) {
  if (!row || row.rank !== 1 || row.label !== 'TOP_PICK' || !row.symbol) return null;
  if (stale || row.late || row.not_affordable === 1) return null;
  if (row.manual_buy && row.manual_buy.fillable === false) return null;
  if (regime === 'bear') return null;
  const ref = num(row.ref_close);
  const stop = num(row.indicative_stop?.level);
  const maxEntry = maxEntryPrice(ref);
  if (ref === null || ref <= 0 || maxEntry === null) return null;
  const sizing = stop === null ? null : riskFirstQty({entry: maxEntry, stop, sleeveLeftInr});
  return {
    strategy: Number(row.strategy),
    symbol: String(row.symbol).replace(/-EQ$/, ''),
    rawSymbol: row.symbol,
    name: row.name ?? null,
    state: row.state ?? null,
    refClose: ref,
    maxEntry,
    stop,
    stopBasis: row.indicative_stop?.basis ?? null,
    gttLimit: gttLimitPrice(stop),
    sizing,
    // Copyable only with a real stop and at least one share inside caps.
    copyable: Boolean(sizing && sizing.qty > 0),
  };
}

// All actionable buys in strategy order, allocating the ₹15,000 sleeve
// and the 3 slots in that order. Buys past the slot/sleeve limit stay
// listed with qty 0 so VVS sees why they wait, never silently dropped.
export function actionableBuys(rows, {stale = false, regime = null} = {}) {
  const rank1 = (Array.isArray(rows) ? rows : [])
    .filter(r => r && r.rank === 1)
    .sort((a, b) => Number(a.strategy) - Number(b.strategy));
  let sleeveLeft = SLEEVE_INR;
  let slotsUsed = 0;
  const buys = [];
  for (const row of rank1) {
    const buy = actionableBuy(row, {stale, regime, sleeveLeftInr: sleeveLeft});
    if (!buy) continue;
    if (slotsUsed >= MAX_SLOTS) {
      buys.push({...buy, sizing: buy.sizing ? {...buy.sizing, qty: 0, notionalInr: 0, riskInr: 0, cappedBy: 'slots'} : null, copyable: false, waitReason: 'slots full (3 / 3) — wait for a slot'});
      continue;
    }
    if (buy.copyable) {
      slotsUsed += 1;
      sleeveLeft = round2(sleeveLeft - buy.sizing.notionalInr);
    }
    buys.push(buy);
  }
  return {buys, slotsUsed, slotsMax: MAX_SLOTS, sleeveLeftInr: sleeveLeft};
}

// Broker symbol spellings for the copy block. Groww/Upstox use the bare
// NSE symbol; Fyers prefixes the exchange and keeps the -EQ series.
export function brokerSymbol(symbol, broker) {
  const bare = String(symbol ?? '').replace(/-EQ$/, '');
  return broker === 'Fyers' ? `NSE:${bare}-EQ` : bare;
}

const inr2 = v => (v === null || v === undefined ? '—' : `₹${Number(v).toFixed(2)}`);

// One-tap copy text for a buy, formatted per broker. Delivery (CNC),
// limit at the +1.5% ceiling, GTT stop-loss trigger + limit below it.
export function orderText(buy, broker = 'Groww') {
  if (!buy || !buy.copyable) return '';
  const lines = [
    `${broker} · BUY ${brokerSymbol(buy.symbol, broker)} · ${buy.sizing.qty} shares · Delivery (CNC)`,
    `Limit price: ${inr2(buy.maxEntry)} (max entry, +${GAP_SKIP_PCT}% over ref close ${inr2(buy.refClose)} — skip if it opens above this)`,
    `Ticket: ${inr2(buy.sizing.notionalInr)} of ₹${SLEEVE_INR.toLocaleString('en-IN')} sleeve · risk to stop ${inr2(buy.sizing.riskInr)} (₹${RISK_PER_TRADE_INR} budget)`,
    `GTT stop-loss: trigger ${inr2(buy.stop)}, limit ${inr2(buy.gttLimit)} (${Number(((1 - GTT_LIMIT_FACTOR) * 100).toFixed(4))}% below trigger)`,
  ];
  return lines.join('\n');
}

// Calendar days held in IST (entry day = day 0), null when unrecorded.
export function daysHeld(entryAt, now = new Date()) {
  const t = Date.parse(entryAt ?? '');
  if (!Number.isFinite(t)) return null;
  const istDay = ms => Math.floor((ms + 19800000) / 86400000);
  return Math.max(0, istDay(now.getTime()) - istDay(t));
}

// Distance from the last mark down to the stop, % of the mark. Uses the
// server exit_plan distance when present; otherwise computes from the
// rule/trail level. Null when either side is missing — never guessed.
export function distanceToStopPct(position) {
  const stop = position?.exit_plan?.stop;
  const server = num(stop?.distance_pct);
  if (server !== null) return server;
  const mark = num(position?.mark_price), level = num(stop?.level);
  if (mark === null || mark <= 0 || level === null) return null;
  return (mark - level) / mark * 100;
}

export function positionStopLevel(position) {
  return num(position?.exit_plan?.stop?.level);
}

// ntfy delivery health from the insights read (JM-1 persists the last
// ntfy status; until that lands, an OPEN ntfy finding is the signal).
// 'failed' only on positive evidence, 'unknown' when the read failed,
// 'ok' when the read succeeded with no open ntfy failure recorded.
export function ntfyHealth(insights, error = '') {
  if (error || !insights) return {state: 'unknown', detail: 'ntfy delivery status unknown — the alert read failed'};
  const summary = insights.summary ?? {};
  const persisted = insights.ntfy ?? summary.ntfy ?? null;
  if (persisted && typeof persisted === 'object') {
    const status = String(persisted.status ?? persisted.state ?? '').toLowerCase();
    if (['failed', 'failure', 'error', '429'].includes(status) || Number(persisted.http_status) === 429)
      return {state: 'failed', detail: `ntfy delivery failed${persisted.http_status ? ` (HTTP ${persisted.http_status})` : ''} — alerts may not reach your phone`};
    if (['ok', 'sent', 'delivered', 'success'].includes(status))
      return {state: 'ok', detail: 'ntfy delivery OK'};
  }
  const open = (Array.isArray(insights.rows) ? insights.rows : []).find(r =>
    r && r.status === 'OPEN' && /ntfy/i.test(`${r.detector ?? ''} ${r.detail ?? ''}`));
  if (open) return {state: 'failed', detail: `ntfy delivery problem open (${open.detector}) — alerts may not reach your phone`};
  return {state: 'ok', detail: 'ntfy: no delivery failure recorded'};
}
