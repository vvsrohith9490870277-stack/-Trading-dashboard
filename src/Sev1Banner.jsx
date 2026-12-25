import {useEffect, useState} from 'react';
import {AUTO_REFRESH_MS, autoRefreshAllowed} from './refreshPolicy';

// JM-22: a SEV1 support finding must be visible on every screen, not only
// in the insights log nobody opened. This banner polls view=insights
// (always the live paper_v2 namespace — no book param, so the archive and
// Top Picks books still show live faults; never refresh=1, the API serves
// insights from cache by design) on mount, on the shell's refresh key, and
// on the same market-hours timer as the rest of the dashboard. When the
// read fails (insights 503s while Turso is blocked) the banner says the
// alert status is unknown instead of looking calm.
const BANNER_STYLE = {
  background: '#7f1d1d', color: '#fff', padding: '12px 28px', fontSize: 14,
  lineHeight: 1.45, borderBottom: '2px solid #ef4444',
};
const STALE_STYLE = {
  background: '#713f12', color: '#fff', padding: '8px 28px', fontSize: 13,
  lineHeight: 1.45, borderBottom: '2px solid #eab308',
};
// Current = session_day today IST, or recorded today IST (late detector
// for an older session still alarms). Matches server/data.mjs summary.
function istToday() {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(new Date());
}
function isCurrentSev1(row, today) {
  return row.session_day === today
    || String(row.recorded_at ?? '').startsWith(today);
}

export default function Sev1Banner({refreshKey = 0} = {}) {
  const [state, setState] = useState({kind: 'loading', openSev1: 0, detectors: []});
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const load = () => {
      fetch('/api/dashboard?view=insights&limit=200', {signal: controller.signal})
        .then(async r => {
          const d = await r.json().catch(() => null);
          if (!r.ok || !d || d.available === false || !d.summary) throw new Error('insights unavailable');
          return d;
        })
        .then(d => {
          if (!active) return;
          const open = (d.rows ?? [])
            .filter(row => row.status === 'OPEN' && row.severity === 'SEV1');
          // Legacy payload without the current/stale split: alarm on all
          // open SEV1 (fail-closed, never hide a possible fresh fault).
          const hasSplit = d.summary.open_sev1_current !== undefined;
          const today = istToday();
          const current = hasSplit
            ? open.filter(row => isCurrentSev1(row, today)) : open;
          const detectors = [...new Set(
            current.map(row => row.detector).filter(Boolean))];
          setState({
            kind: 'ok',
            openSev1: Number(hasSplit
              ? d.summary.open_sev1_current
              : (d.summary.open_sev1 ?? detectors.length)),
            staleSev1: hasSplit ? Number(d.summary.open_sev1_stale ?? 0) : 0,
            detectors,
          });
        })
        .catch(e => { if (active && e.name !== 'AbortError') setState({kind: 'unknown', openSev1: 0, detectors: []}); });
    };
    load();
    const id = setInterval(() => { if (autoRefreshAllowed()) load(); }, AUTO_REFRESH_MS);
    return () => { active = false; controller.abort(); clearInterval(id); };
  }, [refreshKey]);

  if (state.kind === 'unknown') {
    return <div role="alert" style={BANNER_STYLE}>
      <strong>Alert status unknown.</strong> The support-alert read failed, so a serious fault
      could be open without showing here. Treat today&apos;s signals with caution until this clears.
    </div>;
  }
  if (state.kind === 'loading') {
    // JM-2: while the first insights read is in flight the banner must
    // say so — rendering nothing looked exactly like "no SEV1 open".
    return <div role="status" aria-live="polite" style={{background: '#334155', color: '#fff', padding: '12px 28px', fontSize: 14, lineHeight: 1.45}}>
      Checking alert status…
    </div>;
  }
  if (state.kind !== 'ok') return null;
  if (state.openSev1 <= 0) {
    // Ended-session SEV1 rows still open in the log: visible as a stale
    // note, not a red do-not-buy alarm for today's signals.
    if (!(state.staleSev1 > 0)) return null;
    const s = state.staleSev1;
    return <div role="status" style={STALE_STYLE}>
      {s} older SEV1 fault{s === 1 ? '' : 's'} from earlier sessions still
      open in the support log. No SEV1 for today&apos;s session.
    </div>;
  }
  const n = state.openSev1;
  return <div role="alert" style={BANNER_STYLE}>
    <strong>SEV1 alert open: {n} serious fault{n === 1 ? '' : 's'}{state.detectors.length ? ` (${state.detectors.join(', ')})` : ''}.</strong>{' '}
    Signals may be broken — do not buy by hand until this clears.
    {state.staleSev1 > 0 ? ` (${state.staleSev1} older SEV1 also open in the log.)` : ''}
  </div>;
}
