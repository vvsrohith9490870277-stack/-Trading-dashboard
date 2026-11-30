// Turso read budget: the dashboard's five-minute auto-refresh only runs while
// the tab is visible and the NSE cash session is open (09:15-15:30 IST,
// Monday-Friday). Outside that window the ledger cannot change except by the
// nightly jobs, so timer reads would only spend the database's read quota.
// A manual Refresh click is never gated.
export const AUTO_REFRESH_MS = 300000;
const IST_OFFSET_MS = 330 * 60000;
export function inMarketHoursIST(now = new Date()) {
  const ist = new Date(now.getTime() + IST_OFFSET_MS);
  const day = ist.getUTCDay();
  if (day === 0 || day === 6) return false;
  const minute = ist.getUTCHours() * 60 + ist.getUTCMinutes();
  return minute >= 9 * 60 + 15 && minute < 15 * 60 + 30;
}
export function autoRefreshAllowed(now = new Date(), doc = typeof document === 'undefined' ? null : document) {
  if (doc && doc.hidden) return false;
  return inMarketHoursIST(now);
}
