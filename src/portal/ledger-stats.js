import {strategiesFor} from './book';

// Pure, testable summaries of the complete paper record. Inputs are rows exactly as returned by
// /api/dashboard (trades, fills). Nothing is estimated: a figure whose inputs are missing is null.
const IST_DAY = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit'});
const IST_HOUR = new Intl.DateTimeFormat('en-GB', {timeZone: 'Asia/Kolkata', hour: '2-digit', hour12: false});
const finite = v => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v));

export function istDate(ts) { const d = new Date(ts ?? ''); return Number.isNaN(d.getTime()) ? null : IST_DAY.format(d); }
export function istHour(ts) { const d = new Date(ts ?? ''); return Number.isNaN(d.getTime()) ? null : Number(IST_HOUR.format(d)) % 24; }

export const RANGES = [['today', 'Today'], ['week', 'This week'], ['month', 'This month'], ['last_month', 'Last month'], ['last_3_months', 'Last 3 months'], ['last_6_months', 'Last 6 months'], ['last_year', 'Last year'], ['all', 'All time'], ['custom', 'Custom']];

const iso = d => d.toISOString().slice(0, 10);
// Inclusive [from, to] IST calendar-day bounds for a range, relative to the IST day `day` (YYYY-MM-DD).
export function rangeBounds(range, day, custom) {
  if (range === 'custom') { const [f, t] = custom ?? []; const ok = v => /^\d{4}-\d{2}-\d{2}$/.test(v ?? ''); return ok(f) && ok(t) ? (f <= t ? [f, t] : [t, f]) : [null, null]; }
  if (range === 'all' || !/^\d{4}-\d{2}-\d{2}$/.test(day ?? '')) return [null, null];
  const d = new Date(day + 'T00:00:00Z');
  const shift = (months) => { const x = new Date(d); x.setUTCDate(1); x.setUTCMonth(x.getUTCMonth() + months); return x; };
  if (range === 'today') return [day, day];
  if (range === 'week') { const x = new Date(d); x.setUTCDate(x.getUTCDate() - ((x.getUTCDay() + 6) % 7)); return [iso(x), day]; }
  if (range === 'month') return [iso(shift(0)), day];
  if (range === 'last_month') { const end = shift(0); end.setUTCDate(0); return [iso(shift(-1)), iso(end)]; }
  if (range === 'last_3_months') return [iso(shift(-3)), day];
  if (range === 'last_6_months') return [iso(shift(-6)), day];
  if (range === 'last_year') { const x = new Date(d); x.setUTCFullYear(x.getUTCFullYear() - 1); return [iso(x), day]; }
  return [null, null];
}
export function inRange(ts, [from, to]) { if (!from) return true; const d = istDate(ts); return d !== null && d >= from && d <= to; }

const sum = list => list.reduce((a, v) => a + Number(v), 0);
const pnlOf = t => (finite(t.realized_pnl) ? Number(t.realized_pnl) : null);

export function tradeStats(trades) {
  const list = [...trades].sort((a, b) => String(a.closed_at).localeCompare(String(b.closed_at)));
  const valued = list.filter(t => pnlOf(t) !== null);
  const wins = valued.filter(t => pnlOf(t) > 0), losses = valued.filter(t => pnlOf(t) < 0);
  const grossProfit = sum(wins.map(pnlOf)), grossLoss = sum(losses.map(pnlOf));
  const nets = list.map(t => t.net_pnl_paise);
  const netComplete = list.length > 0 && nets.every(finite);
  const charges = list.map(t => t.charges_paise);
  const holds = list.map(t => t.hold_hours).filter(finite).map(Number);
  const rets = list.map(t => t.pnl_pct).filter(finite).map(Number);
  const matched = list.filter(t => t.entry_matched && finite(t.entry_price));
  let longestWin = 0, longestLoss = 0, run = 0, current = null;
  for (const t of valued) {
    const sign = pnlOf(t) > 0 ? 1 : pnlOf(t) < 0 ? -1 : 0;
    run = sign !== 0 && current && Math.sign(current) === sign ? current + sign : sign;
    current = run;
    if (run > 0) longestWin = Math.max(longestWin, run);
    if (run < 0) longestLoss = Math.max(longestLoss, -run);
  }
  const bySymbol = groupBy(valued, t => t.symbol);
  const best = valued.length ? valued.reduce((a, t) => (pnlOf(t) > pnlOf(a) ? t : a)) : null;
  const worst = valued.length ? valued.reduce((a, t) => (pnlOf(t) < pnlOf(a) ? t : a)) : null;
  const sameDay = list.filter(t => t.opened_at && istDate(t.opened_at) === istDate(t.closed_at)).length;
  return {
    count: list.length, valued: valued.length, wins: wins.length, losses: losses.length, flats: valued.length - wins.length - losses.length,
    winRate: valued.length ? wins.length / valued.length * 100 : null, lossRate: valued.length ? losses.length / valued.length * 100 : null,
    grossPnl: valued.length ? sum(valued.map(pnlOf)) : null, grossProfit: wins.length ? grossProfit : null, grossLoss: losses.length ? grossLoss : null,
    netPnl: netComplete ? sum(nets) / 100 : null, netMissing: list.filter(t => !finite(t.net_pnl_paise)).length,
    charges: list.length && charges.every(finite) ? sum(charges) / 100 : null,
    avgProfit: wins.length ? grossProfit / wins.length : null, avgLoss: losses.length ? grossLoss / losses.length : null,
    profitFactor: wins.length && losses.length ? grossProfit / Math.abs(grossLoss) : null,
    expectancy: valued.length ? sum(valued.map(pnlOf)) / valued.length : null,
    largestProfit: wins.length ? Math.max(...wins.map(pnlOf)) : null, largestLoss: losses.length ? Math.min(...losses.map(pnlOf)) : null,
    best, worst, avgHoldHours: holds.length ? sum(holds) / holds.length : null, avgReturnPct: rets.length ? sum(rets) / rets.length : null,
    avgEntry: matched.length ? sum(matched.map(t => t.entry_price)) / matched.length : null,
    avgExit: list.length ? sum(list.map(t => t.exit_price).filter(finite)) / Math.max(1, list.filter(t => finite(t.exit_price)).length) : null,
    mostProfitableSymbol: bySymbol.length ? bySymbol.reduce((a, g) => (g.pnl > a.pnl ? g : a)) : null,
    mostLosingSymbol: bySymbol.length ? bySymbol.reduce((a, g) => (g.pnl < a.pnl ? g : a)) : null,
    longestWin, longestLoss, currentStreak: current, sameDay, overnight: list.length - sameDay, unmatched: list.filter(t => !t.entry_matched).length,
  };
}

// Groups with trades/wins/win rate/P&L/avg hold. `key` returns the group label (e.g. symbol, strategy, industry).
export function groupBy(trades, key) {
  const m = new Map();
  for (const t of trades) {
    const k = key(t) ?? 'Unclassified';
    const g = m.get(k) ?? {key: k, trades: 0, wins: 0, losses: 0, pnl: 0, valued: 0, holds: [], allocation: 0, profit: 0, loss: 0};
    g.trades++;
    const p = pnlOf(t);
    if (p !== null) { g.valued++; g.pnl += p; if (p > 0) { g.wins++; g.profit += p; } if (p < 0) { g.losses++; g.loss += p; } }
    if (finite(t.hold_hours)) g.holds.push(Number(t.hold_hours));
    if (finite(t.entry_price) && finite(t.qty)) g.allocation += Number(t.entry_price) * Number(t.qty);
    m.set(k, g);
  }
  return [...m.values()].map(({holds, ...g}) => ({...g, winRate: g.valued ? g.wins / g.valued * 100 : null, avgHoldHours: holds.length ? sum(holds) / holds.length : null}))
    .sort((a, b) => b.trades - a.trades || String(a.key).localeCompare(String(b.key)));
}

export function fillStats(fills) {
  const buys = fills.filter(f => f.side === 'BUY'), sells = fills.filter(f => f.side === 'SELL');
  const turnover = fills.every(f => finite(f.costs?.turnover_paise)) && fills.length ? sum(fills.map(f => f.costs.turnover_paise)) / 100 : null;
  const charges = fills.every(f => finite(f.costs?.charges_paise)) && fills.length ? sum(fills.map(f => f.costs.charges_paise)) / 100 : null;
  const notional = sum(fills.filter(f => finite(f.price) && finite(f.qty)).map(f => Number(f.price) * Number(f.qty)));
  return {count: fills.length, buys: buys.length, sells: sells.length, turnover, charges, notional, missingCosts: fills.filter(f => !f.costs).length,
    avgSize: fills.length ? notional / fills.length : null,
    buyValue: buys.length ? sum(buys.filter(f => finite(f.price) && finite(f.qty)).map(f => Number(f.price) * Number(f.qty))) : null};
}

// Fills bucketed by IST clock hour ("09:00–10:00"), with realized gross P&L of sells in that hour.
export function sessionSlots(fills) {
  const m = new Map();
  for (const f of fills) {
    const h = istHour(f.filled_at);
    if (h === null) continue;
    const slot = `${String(h).padStart(2, '0')}:00–${String((h + 1) % 24).padStart(2, '0')}:00`;
    const g = m.get(slot) ?? {slot, fills: 0, buys: 0, sells: 0, pnl: 0};
    g.fills++; if (f.side === 'BUY') g.buys++; else { g.sells++; if (finite(f.realized_pnl)) g.pnl += Number(f.realized_pnl); }
    m.set(slot, g);
  }
  return [...m.values()].sort((a, b) => a.slot.localeCompare(b.slot));
}

export function signalKind(reason) {
  const r = String(reason ?? '');
  if (r.startsWith('daily_entry')) return 'Entry';
  if (r.startsWith('daily_exit')) return 'Daily exit';
  if (r === 'observed_LTP_below_close_highwater_stop' || r === 'trail_gap' || r === 'trail_touch') return 'Stop exit';
  if (r === 'pending_exit_carry') return 'Carried exit';
  return '—';
}
export function exitSource(reason) {
  const r = String(reason ?? '');
  if (r.startsWith('daily_exit')) return 'Completed-bar daily exit rule';
  if (r === 'observed_LTP_below_close_highwater_stop') return 'Intraday stop check (LTP below close high-water stop)';
  if (r === 'trail_gap') return 'Trail stop: session opened at or below the stop, filled at the open';
  if (r === 'trail_touch') return 'Trail stop: session low touched the stop, filled at the stop';
  if (r === 'pending_exit_carry') return 'Exit carried from a lower-circuit session';
  return 'Recorded by engine';
}

// Realized P&L per IST calendar month of the exit (gross; net only when every trade has fee rows).
export function monthlyPnl(trades) {
  const m = new Map();
  for (const t of trades) {
    const d = istDate(t.closed_at); if (!d || !finite(t.realized_pnl)) continue;
    const k = d.slice(0, 7), a = m.get(k) ?? {month: k, trades: 0, pnl: 0};
    a.trades += 1; a.pnl += Number(t.realized_pnl); m.set(k, a);
  }
  return [...m.values()].sort((a, b) => a.month.localeCompare(b.month));
}
// Win/loss distribution: count of closed trades per gross return-% bucket (only trades with a matched entry).
export const RETURN_BUCKETS = [['< −5%', r => r < -5], ['−5% to −2%', r => r >= -5 && r < -2], ['−2% to 0%', r => r >= -2 && r < 0], ['0% (flat)', r => r === 0], ['0% to 2%', r => r > 0 && r <= 2], ['2% to 5%', r => r > 2 && r <= 5], ['> 5%', r => r > 5]];
export function returnDistribution(trades) {
  const rets = trades.map(t => t.pnl_pct).filter(finite).map(Number);
  return RETURN_BUCKETS.map(([label, test]) => ({label, trades: rets.filter(test).length}));
}
// Closed trades and fills per IST session day.
export function tradeFrequency(trades, fills) {
  const m = new Map();
  const add = (d, k) => { if (!d) return; const a = m.get(d) ?? {day: d, closed: 0, fills: 0}; a[k] += 1; m.set(d, a); };
  for (const t of trades) add(istDate(t.closed_at), 'closed');
  for (const f of fills) add(istDate(f.filled_at), 'fills');
  return [...m.values()].sort((a, b) => a.day.localeCompare(b.day));
}
// Current allocation of open positions (market value at mark; cost basis when the mark is missing is NOT substituted).
export function allocation(positions, keyOf) {
  const m = new Map(); let total = 0, missing = 0;
  for (const p of positions) {
    if (!finite(p.market_value)) { missing += 1; continue; }
    const k = keyOf(p) ?? 'Unclassified', a = m.get(k) ?? {key: k, positions: 0, value: 0};
    a.positions += 1; a.value += Number(p.market_value); total += Number(p.market_value); m.set(k, a);
  }
  return {rows: [...m.values()].map(a => ({...a, share: total ? a.value / total * 100 : null})).sort((a, b) => b.value - a.value), total, missing};
}
// Strategy 07 open risk to the trail stops, from the positions' exit plans.
export function stopRisk(positions) {
  const s7 = positions.filter(p => p.exit_plan?.stop?.kind === 'trail');
  const priced = s7.filter(p => finite(p.exit_plan.stop.level));
  const withMark = priced.filter(p => finite(p.exit_plan.stop.open_risk_to_stop));
  const nearest = withMark.filter(p => finite(p.exit_plan.stop.distance_pct)).sort((a, b) => a.exit_plan.stop.distance_pct - b.exit_plan.stop.distance_pct)[0] ?? null;
  return {positions: s7.length, priced: priced.length, withMark: withMark.length,
    openRisk: withMark.length ? withMark.reduce((a, p) => a + Number(p.exit_plan.stop.open_risk_to_stop), 0) : null,
    entryRisk: priced.length && priced.every(p => finite(p.exit_plan.stop.risk_total)) ? priced.reduce((a, p) => a + Number(p.exit_plan.stop.risk_total), 0) : null,
    nearest};
}

// JM-23 honesty helpers. Gross = realized_pnl before charges; net =
// net_pnl_paise/100 after charges. The two are never mixed: net figures
// are null unless every closed trade carries a net value.
export function grossNetSummary(trades) {
  const list = [...trades].sort((a, b) => String(a.closed_at).localeCompare(String(b.closed_at)));
  const gross = list.filter(t => pnlOf(t) !== null);
  const netComplete = list.length > 0 && list.every(t => finite(t.net_pnl_paise));
  const netOf = t => Number(t.net_pnl_paise) / 100;
  return {
    closedTrades: list.length,
    grossPnl: gross.length ? sum(gross.map(pnlOf)) : null,
    netPnl: netComplete ? sum(list.map(netOf)) : null,
    charges: list.length && list.every(t => finite(t.charges_paise)) ? sum(list.map(t => t.charges_paise)) / 100 : null,
    grossWinRate: gross.length ? gross.filter(t => pnlOf(t) > 0).length / gross.length * 100 : null,
    netWinRate: netComplete ? list.filter(t => netOf(t) > 0).length / list.length * 100 : null,
    netMissing: list.filter(t => !finite(t.net_pnl_paise)).length,
  };
}

// Max drawdown of the closed-trade equity curve (cumulative P&L in close
// order, starting at 0). Net after charges when every trade has a net
// value, otherwise gross and labelled basis:'gross'. Null with no trades.
export function maxDrawdown(trades) {
  const list = [...trades].sort((a, b) => String(a.closed_at).localeCompare(String(b.closed_at)));
  if (!list.length) return null;
  const netComplete = list.every(t => finite(t.net_pnl_paise));
  const valued = netComplete ? list : list.filter(t => pnlOf(t) !== null);
  if (!valued.length) return null;
  const valueOf = t => netComplete ? Number(t.net_pnl_paise) / 100 : pnlOf(t);
  let equity = 0, peak = 0, maxDd = 0, peakAt = null, troughAt = null, peakDate = null;
  for (const t of valued) {
    equity += valueOf(t);
    if (equity > peak) { peak = equity; peakDate = istDate(t.closed_at); }
    const dd = equity - peak;
    if (dd < maxDd) { maxDd = dd; peakAt = peakDate; troughAt = istDate(t.closed_at); }
  }
  return {maxDrawdown: maxDd, currentDrawdown: equity - peak, peakEquity: peak, finalEquity: equity,
    peakDay: peakAt, troughDay: troughAt, basis: netComplete ? 'net' : 'gross', closedTrades: valued.length};
}

// Indicative open risk across ALL open positions, from DOWNSIDE protective
// levels only: the S7 trail stop and downside rule levels (S1 close below
// prior low, S2 Supertrend flip down, S7 SMA50 leg) — see
// server/exit-plan.mjs ruleLevel / src/exitRules.js. Upside exit targets
// (S3 close above SMA5, S5 close at/above Bollinger middle) are NOT stops:
// those positions have no downside level, so they go in the unpriced bucket
// with their deployed value, never as negative risk cancelling real stops.
// A downside level already breached (mark at/below it) contributes 0, never
// a negative. Positions without a downside level are counted and their
// deployed value reported separately — never silently 0.
const DOWNSIDE_RULE_STRATEGIES = new Set([1, 2, 7]);
const UPSIDE_RULE_STRATEGIES = new Set([3, 5]);
function hasDownsideLevel(p, stop) {
  if (!stop || !finite(stop.level)) return false;
  if (stop.kind === 'trail') return true;
  const strategy = Number(p.strategy);
  if (DOWNSIDE_RULE_STRATEGIES.has(strategy)) return true;
  if (UPSIDE_RULE_STRATEGIES.has(strategy)) return false;
  // Unknown strategy: only a label that plainly says the exit triggers on a
  // fall counts; anything else stays unpriced rather than guessed.
  const label = String(stop.label ?? '');
  return /\bbelow\b/i.test(label) && !/\babove\b/i.test(label);
}
export function openRisk(positions) {
  let risk = 0, priced = 0, unpriced = 0, unpricedValue = 0, deployed = 0, deployedKnown = true;
  for (const p of positions) {
    const value = finite(p.market_value) ? Number(p.market_value)
      : finite(p.mark_price) && finite(p.qty) ? Number(p.mark_price) * Number(p.qty) : null;
    if (value === null) deployedKnown = false; else deployed += value;
    const stop = p.exit_plan?.stop;
    let r = null;
    if (hasDownsideLevel(p, stop)) {
      if (finite(stop.open_risk_to_stop)) r = Number(stop.open_risk_to_stop);
      else if (finite(p.mark_price) && finite(p.qty)) r = (Number(p.mark_price) - Number(stop.level)) * Number(p.qty);
    }
    if (r === null) { unpriced++; if (value !== null) unpricedValue += value; }
    else { priced++; risk += Math.max(0, r); }
  }
  return {positions: positions.length, priced, unpriced,
    riskToStop: positions.length ? risk : 0,
    unpricedValue, deployed: deployedKnown ? deployed : null};
}

// Per-strategy breakdown for a book (J6): every strategy in
// strategiesFor(book) gets a row, even with no closed trades, so an
// adaptive strategy with no evidence renders explicit zeros/N/A in
// the table instead of disappearing. Paper books: exactly seven.
export function strategyBreakdown(trades, book) {
  const grouped = new Map(groupBy(trades, r => Number(r.strategy)).map(g => [g.key, g]));
  return strategiesFor(book, trades).map(id => grouped.get(id) ?? {
    key: id, trades: 0, wins: 0, losses: 0, pnl: 0, valued: 0,
    winRate: null, avgHoldHours: null, allocation: 0, profit: 0, loss: 0,
  });
}
