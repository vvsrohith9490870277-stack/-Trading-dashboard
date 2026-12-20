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
          const detectors = [...new Set((d.rows ?? [])
            .filter(row => row.status === 'OPEN' && row.severity === 'SEV1')
            .map(row => row.detector).filter(Boolean))];
          setState({kind: 'ok', openSev1: Number(d.summary.open_sev1 ?? detectors.length), detectors});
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
  if (state.kind !== 'ok' || state.openSev1 <= 0) return null;
  const n = state.openSev1;
  return <div role="alert" style={BANNER_STYLE}>
    <strong>SEV1 alert open: {n} serious fault{n === 1 ? '' : 's'}{state.detectors.length ? ` (${state.detectors.join(', ')})` : ''}.</strong>{' '}
    Signals may be broken — do not buy by hand until this clears.
  </div>;
}
