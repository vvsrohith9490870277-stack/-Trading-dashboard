// Turso read budget (fix/dashboard-read-burn): a refresh token separates
// an explicit Refresh-button click from mount and five-minute timer polls.
// Only the manual token may send refresh=1 / cache:'no-store' and bypass
// the API/CDN caches; automatic polls reuse cached responses. The token
// rides the existing refreshKey prop ({key, manual}); a bare number is a
// legacy automatic refresh.
export function refreshToken(key = 0, manual = false) {
  return {key, manual: Boolean(manual)};
}
export function nextRefreshToken(current, manual = false) {
  return {key: Number(refreshTokenKey(current) || 0) + 1, manual: Boolean(manual)};
}
export function refreshTokenKey(token) {
  return token && typeof token === 'object' ? token.key ?? 0 : token ?? 0;
}
export function isManualRefresh(token) {
  return Boolean(token && typeof token === 'object' && token.manual);
}
// A manual flag belongs to one refresh event: the first effect run for a
// new token key may bypass caches, later runs for the same key (page,
// tab, or search changes after the click) are routine automatic loads.
export function takeManualRefresh(ref, token) {
  const key = refreshTokenKey(token);
  const manual = isManualRefresh(token) && ref.current !== key;
  ref.current = key;
  return manual;
}
export function manualRefreshQuery(manual) {
  return manual ? '&refresh=1' : '';
}
export function manualFetchOptions(manual, options = {}) {
  return manual ? {...options, cache: 'no-store'} : options;
}
