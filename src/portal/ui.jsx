import {Fragment, useMemo, useState} from 'react';
import {ArrowDown, ArrowUp, ChevronLeft, ChevronRight, CircleAlert, Inbox} from 'lucide-react';
import {badgeFor} from './fitness';
import {EVIDENCE_KINDS, evidenceLabel} from './adaptive';

export function Section({eyebrow, title, actions, children, className = '', id}) {
  return <section className={`ad-section ${className}`} id={id}>
    {(title || actions) && <header className="ad-section-head">
      <div>{eyebrow && <span className="ad-eyebrow">{eyebrow}</span>}{title && <h2>{title}</h2>}</div>
      {actions && <div className="ad-section-actions">{actions}</div>}
    </header>}
    {children}
  </section>;
}

export function Tile({label, value, hint, tone = 'flat', accent}) {
  return <div className={`ad-tile ad-${tone}`} style={accent ? {'--ad-accent': accent} : undefined}>
    <span className="ad-tile-label">{label}</span>
    <strong className="ad-tile-value">{value}</strong>
    {hint && <span className="ad-tile-hint">{hint}</span>}
  </div>;
}

export function Tag({children, tone = 'neutral', title}) { return <span className={`ad-tag ad-tag-${tone}`} title={title}>{children}</span>; }

// WP-52.6b fitness badge: display only, never reorders or hides anything.
// Carries both portal (ad-tag) and classic dashboard (badge) classes so the
// same component renders on Atlas Desk and the Beginner Top Picks card.
const FITNESS_TONES = {best: 'good green', partial: 'warn amber', not: 'bad rose', unclassified: 'neutral muted', unavailable: 'neutral muted'};
export function FitnessBadge({strategyId, regime}) {
  const {fitness, text} = badgeFor(strategyId, regime);
  const [portalTone, classicTone] = FITNESS_TONES[fitness].split(' ');
  return <span className={`ad-tag ad-tag-${portalTone} badge ${classicTone} fitness-badge`} data-fitness={fitness}>{text}</span>;
}

export function Callout({tone = 'info', title, children}) {
  return <div className={`ad-callout ad-callout-${tone}`} role={tone === 'error' ? 'alert' : 'note'}>
    <CircleAlert size={16} aria-hidden="true"/>
    <div>{title && <strong>{title} </strong>}{children}</div>
  </div>;
}

export function Blank({title = 'Nothing recorded yet', text = 'No matching records. Nothing has been simulated or filled in.'}) {
  return <div className="ad-blank"><Inbox size={22} aria-hidden="true"/><strong>{title}</strong><p>{text}</p></div>;
}

export function Loading({label = 'Reading…'}) { return <div className="ad-loading" role="status"><span className="ad-pulse"/>{label}</div>; }

export function Tabs({items, value, onChange, label}) {
  return <div className="ad-tabs" role="tablist" aria-label={label}>
    {items.map(([id, text, count]) => <button key={id} role="tab" aria-selected={value === id} className={value === id ? 'on' : ''} onClick={() => onChange(id)}>
      {text}{count !== undefined && count !== null && <span className="ad-count">{count}</span>}
    </button>)}
  </div>;
}

function compare(a, b) {
  if (a === b) return 0;
  if (a === null || a === undefined) return 1;
  if (b === null || b === undefined) return -1;
  return typeof a === 'number' && typeof b === 'number' ? a - b : String(a).localeCompare(String(b));
}

// Sortable, paginated table. `columns`: [{key, title, render?, align?, sortValue?}].
export function SortTable({rows = [], columns, pageSize = 12, empty, caption, rowKey = (r, i) => r.id ?? `${r.symbol ?? ''}-${r.strategy ?? ''}-${i}`, filter, onRowClick, selectedKey, expandedKey, renderExpanded}) {
  const [sort, setSort] = useState({key: null, dir: 1});
  const [page, setPage] = useState(1);
  const [q, setQ] = useState('');
  const sorted = useMemo(() => {
    const term = q.trim().toLowerCase();
    const list = term ? rows.filter(r => JSON.stringify(r).toLowerCase().includes(term)) : rows;
    if (!sort.key) return list;
    const col = columns.find(c => c.key === sort.key);
    const val = r => (col?.sortValue ? col.sortValue(r) : r[sort.key]);
    return [...list].sort((a, b) => compare(val(a), val(b)) * sort.dir);
  }, [rows, sort, columns, q]);
  const pages = Math.max(1, Math.ceil(sorted.length / pageSize));
  const current = Math.min(page, pages);
  const visible = sorted.slice((current - 1) * pageSize, current * pageSize);
  return <div className="ad-table-wrap">
    {filter && <div className="ad-table-tools"><input className="ad-input" aria-label={`Filter ${caption ?? 'rows'}`} placeholder="Filter…" value={q} onChange={e => { setQ(e.target.value); setPage(1); }}/><span>{sorted.length} rows</span></div>}
    {visible.length ? <div className="ad-table-scroll"><table className="ad-table">
      {caption && <caption className="ad-sr">{caption}</caption>}
      <thead><tr>{columns.map(c => <th key={c.key} scope="col" className={c.align === 'right' ? 'r' : ''} aria-sort={sort.key === c.key ? (sort.dir > 0 ? 'ascending' : 'descending') : 'none'}>
        <button onClick={() => setSort(s => ({key: c.key, dir: s.key === c.key ? -s.dir : 1}))}>{c.title}{sort.key === c.key && (sort.dir > 0 ? <ArrowUp size={11}/> : <ArrowDown size={11}/>)}</button>
      </th>)}</tr></thead>
      <tbody>{visible.map((r, i) => { const k = rowKey(r, i); const expandable = Boolean(renderExpanded); const expanded = expandable && expandedKey === k;
        return <Fragment key={k}><tr className={onRowClick ? `ad-clickable${expandable ? ' ad-expandable' : ''} ${selectedKey !== undefined && selectedKey === k ? 'on' : ''}` : undefined}
        tabIndex={onRowClick ? 0 : undefined} aria-expanded={expandable ? expanded : undefined}
        onClick={onRowClick ? () => onRowClick(r, k) : undefined}
        onKeyDown={onRowClick ? e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onRowClick(r, k); } } : undefined}>{columns.map(c => <td key={c.key} className={c.align === 'right' ? 'r num' : ''}>{c.render ? c.render(r[c.key], r) : (r[c.key] ?? '—')}</td>)}</tr>
        {expanded && <tr className="ad-expand-row"><td colSpan={columns.length}>{renderExpanded(r)}</td></tr>}</Fragment>; })}</tbody>
    </table></div> : <Blank {...(empty ?? {})}/>}
    {pages > 1 && <div className="ad-pager">
      <button aria-label="Previous page" disabled={current <= 1} onClick={() => setPage(current - 1)}><ChevronLeft size={14}/></button>
      <span>{current} / {pages}</span>
      <button aria-label="Next page" disabled={current >= pages} onClick={() => setPage(current + 1)}><ChevronRight size={14}/></button>
    </div>}
  </div>;
}

// Replay / Live-shadow evidence toggle (J6). One kind at a time,
// labelled, and the two are never summed or blended.
export function EvidenceToggle({value, onChange}) {
  const other = value === 'replay' ? 'live_shadow' : 'replay';
  return <div className="ad-evidence-toggle">
    <Tabs label="Evidence kind" value={value} onChange={onChange}
      items={EVIDENCE_KINDS.map(k => [k.id, k.label])}/>
    <p className="ad-muted ad-fine">{evidenceLabel(value)} evidence — never summed with {evidenceLabel(other).toLowerCase()} evidence. Research only, never orders.</p>
  </div>;
}

export function Meter({value, max, label}) {
  const ratio = max > 0 ? Math.min(1, value / max) : 0;
  const over = max > 0 && value > max;
  return <div className={`ad-meter ${over ? 'over' : ''}`} role="meter" aria-valuemin={0} aria-valuemax={max} aria-valuenow={value} aria-label={label}>
    <span style={{width: `${ratio * 100}%`}}/>
  </div>;
}

// Definition list for a record's full detail. items: [[label, value, hint?]]
export function KeyValues({items}) {
  return <dl className="ad-kv">{items.filter(Boolean).map(([k, v, hint]) => <div key={k}><dt>{k}</dt><dd>{v ?? '—'}{hint && <small className="ad-muted"> {hint}</small>}</dd></div>)}</dl>;
}
