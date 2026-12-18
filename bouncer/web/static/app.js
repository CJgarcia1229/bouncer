/* Bouncer Control Room: vanilla JS, zero dependencies, zero external URLs, strict CSP safe.
   Data contract: docs/api.md. All untrusted strings from the broker are escaped before reaching the DOM. */
'use strict';

/* ================================================================ theme boot (immediate) */
const THEME_KEY = 'bouncer-theme';
function getStoredTheme() {
  try { const t = localStorage.getItem(THEME_KEY); return (t === 'dark' || t === 'light') ? t : null; }
  catch (e) { return null; }
}
function applyTheme(t) {
  if (t === 'dark' || t === 'light') document.documentElement.dataset.theme = t;
  else delete document.documentElement.dataset.theme;
}
function effectiveTheme() {
  const cur = document.documentElement.dataset.theme;
  if (cur === 'dark' || cur === 'light') return cur;
  return (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
}
applyTheme(getStoredTheme());

/* ================================================================ basics & icons */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const meta = n => (document.querySelector(`meta[name="bouncer-${n}"]`) || {}).content || '';
const AUTH_LOCKED = meta('auth') === 'locked';
const CSRF = meta('csrf');
const ACTIONS = meta('actions') === 'true';
const DEMO = meta('mode') === 'demo';
const VERSION = meta('version');
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const sleep = ms => new Promise(r => setTimeout(r, ms));
const num = (v, d = 0) => (typeof v === 'number' && isFinite(v) ? v : d);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const safeFmt = fn => v => (v == null || (typeof v === 'number' && !isFinite(v))) ? '–' : fn(v);

const ICO = {
  search: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><circle cx="7" cy="7" r="4.5"/><path d="M10.5 10.5L14 14"/></svg>',
  sun: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/></svg>',
  moon: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.2 10.1A5.5 5.5 0 0 1 5.9 2.8a5.6 5.6 0 1 0 7.3 7.3Z"/></svg>',
  pause: '<svg class="ico" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><rect x="3.5" y="2.8" width="3.2" height="10.4" rx="1"/><rect x="9.3" y="2.8" width="3.2" height="10.4" rx="1"/></svg>',
  play: '<svg class="ico" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4.2 2.9a.7.7 0 0 1 1.05-.6l8.1 5.1a.7.7 0 0 1 0 1.2l-8.1 5.1a.7.7 0 0 1-1.05-.6V2.9Z"/></svg>',
  copy: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="8" rx="1.6"/><path d="M10.5 5.5V3.8A1.3 1.3 0 0 0 9.2 2.5H3.8A1.3 1.3 0 0 0 2.5 3.8v5.4a1.3 1.3 0 0 0 1.3 1.3h1.7"/></svg>',
  filter: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 3.2h12L9.5 8.5v4.3l-3-1.4V8.5L2 3.2Z"/></svg>',
  refresh: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 8a5.5 5.5 0 1 1-1.4-3.7M13.5 2.5v2.7h-2.7"/></svg>',
  lock: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="10" height="7" rx="1.8"/><path d="M5.2 7V5a2.8 2.8 0 0 1 5.6 0v2"/></svg>',
  close: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>',
  download: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.5v7.8M5 7.5l3 3 3-3M2.5 12.8h11"/></svg>',
  alert: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.2 14 13H2L8 2.2Z"/><path d="M8 6.4v3.2M8 11.4h.01"/></svg>',
  hold: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><circle cx="8" cy="8" r="5.8"/><path d="M6.4 5.6v4.8M9.6 5.6v4.8"/></svg>',
  keys: '<svg class="ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M6.3 6.3a1.8 1.8 0 1 1 2.7 1.5c-.6.4-1 .8-1 1.5M8 11.6h.01"/></svg>',
};

class ApiError extends Error {
  constructor(status, msg, down, authRequired) {
    super(msg);
    this.status = status;
    this.down = !!down;
    this.authRequired = !!authRequired;
  }
}

async function api(route, { query, method = 'GET', body, signal } = {}) {
  let url = '/api/' + route;
  if (query) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) if (v !== undefined && v !== null && v !== '') qs.set(k, v);
    const s = qs.toString();
    if (s) url += '?' + s;
  }
  const init = { method, signal, headers: {}, cache: 'no-store' };
  if (method === 'POST') {
    init.headers['Content-Type'] = 'application/json';
    init.headers['X-Bouncer-CSRF'] = CSRF;
    init.body = JSON.stringify(body || {});
  }
  let r;
  try { r = await fetch(url, init); }
  catch (e) {
    if (e.name === 'AbortError') throw e;
    throw new ApiError(0, 'The dashboard server is not answering.', true, false);
  }
  let j = {};
  try { j = await r.json(); } catch (e) { /* non-JSON error page */ }
  if (!r.ok) {
    if (r.status === 401 && j.auth_required) {
      enterLockedState();
      throw new ApiError(401, j.error || 'Authentication required', false, true);
    }
    throw new ApiError(r.status, j.error || ('HTTP ' + r.status), r.status === 503 || j.broker_down, false);
  }
  return j;
}

/* ================================================================ state */
const S = {
  locked: AUTH_LOCKED,
  status: null,
  pendingStatus: null,   // buffered when stream is paused
  fetchedAt: 0,
  down: null,
  paused: false,
  longPoll: true,
  view: 'overview',
  sub: '',               // audit sub view: '' | 'denials'
  ovMachine: '',         // machine quick-filter on Overview
  jobView: null,
  expanded: null,
  fleetHidden: false,
  ovQuery: '',           // search text filter on Overview
  perfMachine: '',       // machine filter on Performance
  drawer: null,
  drawerLease: null,
  drawerData: null,
  logUI: { open: false, q: '', follow: true, wrap: true },
  range: 6,
  metrics: null, stats: null, peaks: null,
  audit: { events: [], next: null, loading: false, preset: 'all', gen: 0, filters: { machine: '', lease: '', kind: '', actor: '', q: '' }, loaded: false },
  denials: null,
  denialRule: '',
  denialQuery: '',
};

/* ================================================================ formatting & clipboard */
const fmtGB = v => (v == null || !isFinite(v)) ? '–' : (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(1));
const fmtGBu = v => fmtGB(v) + ' GB';
function fmtDur(s, short) {
  if (s == null || !isFinite(s)) return '–';
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (s < 3600) return short ? m + 'm' : m + 'm ' + String(s % 60).padStart(2, '0') + 's';
  const h = Math.floor(m / 60);
  if (h < 48) {
    const rm = m % 60;
    if (short && rm === 0) return h + 'h';
    return h + 'h ' + String(rm).padStart(2, '0') + 'm';
  }
  const d = Math.floor(h / 24), rh = h % 24;
  if (short && rh === 0) return d + 'd';
  return d + 'd ' + rh + 'h';
}
const tzName = () => (S.status && S.status.timezone) || undefined;
const _fmtCache = {};
function dtf(key, opts) {
  const k = key + '|' + tzName();
  if (!_fmtCache[k]) {
    try { _fmtCache[k] = new Intl.DateTimeFormat('en-GB', Object.assign({ timeZone: tzName() }, opts)); }
    catch (e) { _fmtCache[k] = new Intl.DateTimeFormat('en-GB', opts); }
  }
  return _fmtCache[k];
}
const fmtClock = ts => ts == null ? '–' : dtf('c', { hour: '2-digit', minute: '2-digit', hour12: false }).format(ts * 1000);
const fmtClockS = ts => ts == null ? '–' : dtf('cs', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(ts * 1000);
const fmtDay = ts => dtf('d', { weekday: 'short', day: 'numeric', month: 'short' }).format(ts * 1000);
const fmtDT = ts => ts == null ? '–' : fmtDay(ts) + ' ' + fmtClockS(ts);
const dayKey = ts => dtf('dk', { year: 'numeric', month: '2-digit', day: '2-digit' }).format(ts * 1000);
const nowS = () => (S.status ? S.status.now + (Date.now() - S.fetchedAt) / 1000 : Date.now() / 1000);
const ago = ts => ts == null ? '–' : fmtDur(nowS() - ts, true) + ' ago';
const agoSpan = (ts, bare) => ts == null ? '–' : `<span data-ago="${ts}"${bare ? ' data-bare' : ''}>${esc(bare ? fmtDur(nowS() - ts, true) : ago(ts))}</span>`;
const sinceSpan = ts => ts == null ? '–' : `<span data-since="${ts}">${esc(fmtDur(nowS() - ts))}</span>`;
function etaText(ts) {
  if (ts == null) return '<span class="dim">unknown</span>';
  const d = ts - nowS();
  return `<b data-until="${ts}">${d <= 5 ? 'any moment' : 'in ' + esc(fmtDur(d, true))}</b><div class="sub">${esc(fmtClock(ts))}</div>`;
}
const shortId = s => String(s || '').replace(/[^0-9a-zA-Z]/g, '').slice(0, 6);
const ownerName = o => String(o || '').split('@')[0] || '–';

async function copyText(txt, label) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(txt);
    } else {
      const ta = document.createElement('textarea');
      ta.value = txt;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    toast(label || 'Copied to clipboard');
  } catch (e) {
    toast('Could not copy to clipboard', true);
  }
}

/* ================================================================ DOM helper that keeps focus */
function setHTML(el, html) {
  if (!el || el._h === html) return;
  const a = document.activeElement;
  const key = a && el.contains(a) && a.dataset ? a.dataset.fk : null;
  el.innerHTML = html;
  el._h = html;
  if (key) {
    const n = el.querySelector(`[data-fk="${CSS.escape(key)}"]`);
    if (n) n.focus({ preventScroll: true });
  }
}
const btn = (act, ref, label, cls = '', extra = '') =>
  `<button type="button" class="btn ${cls}" data-act="${act}" data-ref="${esc(ref)}" data-fk="${act}:${esc(ref)}" ${extra}>${label}</button>`;
const refLink = id => id ? `<button type="button" class="lease-link" data-act="open" data-ref="${esc(id)}"><span class="id-pill">${esc(id)}</span></button>` : '<span class="dim">–</span>';

/* ================================================================ chips (crisp 10x10 monochrome SVGs) */
const GLYPH = {
  play:    '<svg viewBox="0 0 12 12" aria-hidden="true"><path fill="currentColor" d="M3 2.1 10 6 3 9.9Z"/></svg>',
  diamond: '<svg viewBox="0 0 12 12" aria-hidden="true"><path fill="currentColor" d="M6 1.5 10.5 6 6 10.5 1.5 6Z"/></svg>',
  dots:    '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="2.5" cy="6" r="1.25" fill="currentColor"/><circle cx="6" cy="6" r="1.25" fill="currentColor"/><circle cx="9.5" cy="6" r="1.25" fill="currentColor"/></svg>',
  pause:   '<svg viewBox="0 0 12 12" aria-hidden="true"><rect x="2.6" y="2.2" width="2.4" height="7.6" rx=".7" fill="currentColor"/><rect x="7" y="2.2" width="2.4" height="7.6" rx=".7" fill="currentColor"/></svg>',
  stop:    '<svg viewBox="0 0 12 12" aria-hidden="true"><rect x="2.6" y="2.6" width="6.8" height="6.8" rx="1.2" fill="currentColor"/></svg>',
  check:   '<svg viewBox="0 0 12 12" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" d="M2.2 6.3 4.8 8.9 9.8 3.3"/></svg>',
  cross:   '<svg viewBox="0 0 12 12" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" d="M3 3l6 6M9 3l-6 6"/></svg>',
  slash:   '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4.3" fill="none" stroke="currentColor" stroke-width="1.45"/><path stroke="currentColor" stroke-width="1.45" d="M3.1 8.9 8.9 3.1"/></svg>',
  clock:   '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4.4" fill="none" stroke="currentColor" stroke-width="1.4"/><path fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" d="M6 3.5V6l1.8 1.2"/></svg>',
  alert:   '<svg viewBox="0 0 12 12" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round" d="M6 1.8 10.7 10H1.3Z"/><path stroke="currentColor" stroke-width="1.4" stroke-linecap="round" d="M6 4.7v2.3M6 8.6h.01"/></svg>',
  link:    '<svg viewBox="0 0 12 12" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" d="M4.7 7.3 7.3 4.7M4.4 4.8 3.2 6a2 2 0 1 0 2.8 2.8l1.2-1.2M7.6 7.2 8.8 6A2 2 0 1 0 6 3.2L4.8 4.4"/></svg>',
  sq:      '<svg viewBox="0 0 12 12" aria-hidden="true"><rect x="3.2" y="3.2" width="5.6" height="5.6" rx="1.4" fill="currentColor"/></svg>',
  dot:     '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="2.6" fill="currentColor"/></svg>',
};
const STATE = {
  running:          ['ok',   GLYPH.play,    'Running'],
  granted:          ['info', GLYPH.diamond, 'Granted'],
  queued:           ['warn', GLYPH.dots,    'Queued'],
  paused_suspended: ['hold', GLYPH.pause,   'Suspended'],
  paused_stopped:   ['hold', GLYPH.stop,    'Paused'],
  stopping:         ['warn', GLYPH.stop,    'Stopping'],
  done:             ['ok',   GLYPH.check,   'Done'],
  failed:           ['bad',  GLYPH.cross,   'Failed'],
  cancelled:        ['',     GLYPH.slash,   'Cancelled'],
  expired:          ['',     GLYPH.clock,   'Expired'],
  lost:             ['bad',  GLYPH.alert,   'Lost'],
};
function stateChip(st, sm) {
  const [c, g, t] = STATE[st] || ['', GLYPH.dot, st || 'Unknown'];
  return `<span class="chip ${c}${sm ? ' sm' : ''}"><span class="g" aria-hidden="true">${g}</span>${esc(t)}</span>`;
}
const CAUSE = {
  mem: ['warn', 'Memory'], cpu: ['warn', 'CPU'], gpu: ['warn', 'GPU'], slot: ['warn', 'Slot'], worktree: ['warn', 'Worktree'],
  lane: ['info', 'Model lane'], usage: ['info', 'Usage limit'], hold: ['hold', 'Hold'], after: ['info', 'Dependency'],
  backfill: ['', 'Backfill'], disk: ['bad', 'Disk'], psi: ['bad', 'Pressure'], unreachable: ['bad', 'Unreachable'],
  not_before: ['', 'Scheduled'], other: ['', 'Other'],
};
const CAUSE_GLYPH = {
  hold: GLYPH.pause,
  unreachable: GLYPH.alert,
  disk: GLYPH.alert,
  psi: GLYPH.alert,
  usage: GLYPH.clock,
  not_before: GLYPH.clock,
  after: GLYPH.link,
};
function causeChip(c) {
  if (!c) return '';
  const [cls, t] = CAUSE[c] || ['', c];
  return `<span class="chip cause ${cls}"><span class="g" aria-hidden="true">${CAUSE_GLYPH[c] || GLYPH.sq}</span>${esc(t)}</span>`;
}
/* ================================================================ unlock screen */
function enterLockedState() {
  if (S.locked && $('#unlock-root') && !$('#unlock-root').hidden) return;
  S.locked = true;
  document.documentElement.dataset.auth = 'locked';
  renderUnlock();
}

function renderUnlock() {
  const root = $('#unlock-root');
  if (!root) return;
  root.hidden = false;
  renderTop();
  if (root._rendered) return;
  root._rendered = true;
  root.innerHTML = `<div class="unlock-card">
    <div class="unlock-head">
      <div class="unlock-icon">${ICO.lock}</div>
      <div><h1>Unlock Bouncer</h1><p>Local session authentication required</p></div>
    </div>
    <p class="unlock-note">Paste the session token printed by <code>bouncer web</code>, or launch <code>bouncer gui</code> to sign in automatically with your user token.</p>
    <form id="unlock-form" novalidate style="display:grid;gap:12px;">
      <label class="field">
        <span>Access token</span>
        <div class="unlock-input-wrap">
          <input type="password" id="unlock-tok" name="token" placeholder="Paste token…" autocomplete="off" spellcheck="false" required autofocus>
          <button type="button" class="btn" id="unlock-vis" aria-label="Show or hide token">Show</button>
        </div>
      </label>
      <div id="unlock-err" class="err-inline" role="alert" hidden></div>
      <button type="submit" class="btn primary" id="unlock-go">Unlock dashboard</button>
    </form>
  </div>`;
  const inp = $('#unlock-tok'), vis = $('#unlock-vis'), err = $('#unlock-err'), go = $('#unlock-go');
  vis.addEventListener('click', () => {
    const show = inp.type === 'password';
    inp.type = show ? 'text' : 'password';
    vis.textContent = show ? 'Hide' : 'Show';
    inp.focus();
  });
  $('#unlock-form').addEventListener('submit', async e => {
    e.preventDefault();
    const token = inp.value.trim();
    if (!token) { err.textContent = 'Enter the token from bouncer web.'; err.hidden = false; inp.focus(); return; }
    err.hidden = true;
    go.disabled = true;
    try {
      const r = await fetch('/auth', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token }),
        cache: 'no-store',
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        err.textContent = j.error || 'Invalid token.';
        err.hidden = false;
        go.disabled = false;
        inp.select();
        return;
      }
      location.reload();
    } catch (ex) {
      err.textContent = 'Could not reach the local server.';
      err.hidden = false;
      go.disabled = false;
    }
  });
}

/* ================================================================ top bar & banners */
function lanesPillsHTML(st, extraCls = '') {
  if (!st) return '';
  const cls = extraCls ? ' ' + extraCls : '';
  let h = '';
  const l = st.lanes || {};
  for (const k of Object.keys(l)) {
    const used = num(l[k].used), cap = Math.max(1, num(l[k].cap));
    const pct = clamp(used / cap * 100, 0, 100);
    const lbl = k.charAt(0).toUpperCase() + k.slice(1);
    h += `<span class="lane-pill${cls}" title="${esc(lbl)} lane: ${used} of ${cap} in use"><span>${esc(lbl)}</span><b>${used}/${cap}</b><span class="lane-bar${used >= cap ? ' full' : ''}"><i style="width:${pct.toFixed(0)}%"></i></span></span>`;
  }
  const u = st.usage || {};
  if (u.claude_blocked_until) {
    h += `<span class="chip warn sm${cls}" title="${esc(u.claude_note || '')}">Claude reset ${esc(fmtClock(u.claude_blocked_until))}</span>`;
  }
  if (u.codex && u.codex.primary_pct != null) {
    const pct = clamp(Math.round(u.codex.primary_pct), 0, 100);
    h += `<span class="lane-pill${cls}" title="Codex usage: ${pct}% primary, ${Math.round(num(u.codex.secondary_pct))}% secondary"><span>Codex usage</span><b>${pct}%</b><span class="lane-bar${pct >= 85 ? ' full' : ''}"><i style="width:${pct}%"></i></span></span>`;
  }
  return h;
}

function renderTop() {
  const demoBadge = $('#demo-badge');
  if (demoBadge) demoBadge.hidden = !DEMO;
  const dark = effectiveTheme() === 'dark';
  const themeBtn = `<button type="button" class="icon-btn" data-act="toggle-theme" data-fk="theme" title="Switch to ${dark ? 'light' : 'dark'} theme (t)" aria-label="Switch to ${dark ? 'light' : 'dark'} theme">${dark ? ICO.sun : ICO.moon}</button>`;

  if (S.locked) {
    setHTML($('#topr'), themeBtn);
    return;
  }

  const st = S.status;
  let h = '';
  h += `<button type="button" class="cmdk-btn" data-act="cmdk" data-fk="cmdk" aria-label="Search jobs and actions" title="Command palette (⌘K / Ctrl+K)">${ICO.search}<span class="cmdk-txt">Search jobs and actions</span><kbd>${/Mac/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'}</kbd></button>`;
  h += `<button type="button" class="icon-btn${S.paused ? ' paused' : ''}" data-act="toggle-pause" data-fk="pause" title="${S.paused ? 'Resume live updates (p)' : 'Pause live updates while inspecting (p)'}" aria-label="${S.paused ? 'Resume live updates' : 'Pause live updates'}">${S.paused ? ICO.play : ICO.pause}</button>`;
  h += themeBtn;
  h += `<button type="button" class="icon-btn opt-keys" data-act="shortcuts" data-fk="shortcuts" title="Keyboard shortcuts (?)" aria-label="Keyboard shortcuts">${ICO.keys}</button>`;

  let liveCls = '', liveInner = '';
  if (S.down) {
    liveCls = ' bad';
    liveInner = '<span class="dot bad"></span><span>Offline</span>';
  } else if (S.paused) {
    liveCls = ' paused';
    liveInner = '<span class="dot warn"></span><span>Paused</span>';
  } else if (!st) {
    liveInner = '<span class="dot"></span><span>Connecting…</span>';
  } else {
    liveInner = `<span class="dot ok pulse"></span><span>${S.longPoll ? 'Live' : 'Polling'}</span><span class="live-clock dim">${esc(fmtClock(nowS()))}</span>`;
  }
  h += `<span class="live-pill${liveCls}" title="${st ? esc((st.timezone || '') + ' · v' + st.version) : ''}">${liveInner}</span>`;
  setHTML($('#topr'), h);
}

function renderBanner() {
  if (S.locked) return;
  let h = '';
  const st = S.status;
  if (S.down) {
    const never = !st;
    h += `<div class="banner bad" role="alert"><div><h2>bouncerd isn't running</h2>
      <p>Start it with <code>bouncer service start</code> or <code>bouncer daemon</code>. This page reconnects automatically${never ? '' : '; showing the last received snapshot'}.</p>
      ${S.down.status && S.down.status !== 503 ? `<p class="dim">${esc(S.down.message)}</p>` : ''}</div></div>`;
  }
  if (st && st.config_error) h += `<div class="banner bad"><div><h2>Config error</h2><p>${esc(st.config_error)}</p></div></div>`;
  if (st && st.tick_error) h += `<div class="banner warn"><div><h2>Scheduler tick failed</h2><p>${esc(st.tick_error)}</p></div></div>`;
  setHTML($('#banner'), h);
  $('#main').classList.toggle('stale', !!S.down && !!st);
}

/* ================================================================ cross-highlighting & floating tooltip */
let hlLeaseId = null;
function setHighlightLease(id) {
  if (hlLeaseId === id) return;
  if (hlLeaseId) {
    $$(`[data-lease-id="${CSS.escape(hlLeaseId)}"]`).forEach(el => el.classList.remove('is-hl'));
  }
  hlLeaseId = id || null;
  if (hlLeaseId) {
    $$(`[data-lease-id="${CSS.escape(hlLeaseId)}"]`).forEach(el => el.classList.add('is-hl'));
  }
}

let activeTipEl = null;
function showFloatTip(target) {
  const tip = $('#float-tip');
  if (!tip || !target) return;
  if (target === activeTipEl && !tip.hidden && document.contains(activeTipEl)) return;
  const title = target.dataset.tipTitle || '';
  const strong = target.dataset.tipStrong || '';
  const body = target.dataset.tipBody || '';
  const hint = target.dataset.tipHint || '';
  const badge = target.dataset.tipBadge || '';
  if (!title && !body && !strong) { hideFloatTip(); return; }
  activeTipEl = target;
  tip.innerHTML = `<div class="ft-h"><span>${esc(title)}</span>${badge ? `<span class="chip sm ${esc(target.dataset.tipCls || '')}">${esc(badge)}</span>` : ''}</div>` +
    ((strong || body) ? `<div class="ft-v">${strong ? `<b>${esc(strong)}</b> ` : ''}${esc(body)}</div>` : '') +
    (hint ? `<div class="ft-hint">${esc(hint)}</div>` : '');
  tip.hidden = false;
  const pad = 12;
  const segRect = target.getBoundingClientRect();
  const tipRect = tip.getBoundingClientRect();
  let top = segRect.bottom + 8;
  if (segRect.bottom + tipRect.height + 16 > window.innerHeight && segRect.top - tipRect.height - 8 >= pad) {
    top = segRect.top - tipRect.height - 8;
  }
  const left = clamp(
    segRect.left + segRect.width / 2 - tipRect.width / 2,
    pad,
    Math.max(pad, window.innerWidth - tipRect.width - pad)
  );
  tip.style.left = Math.round(left) + 'px';
  tip.style.top = Math.round(top) + 'px';
}
function hideFloatTip() {
  activeTipEl = null;
  const tip = $('#float-tip');
  if (tip) tip.hidden = true;
}

/* ================================================================ overview */
function runningOf(m) { return (S.status.running || []).filter(v => v.machine === m); }

const icon = paths => `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
const device = {
  local: icon('<rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8m-4-4v4"/>'),
  remote: icon('<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><path d="M7 6.5h.2M7 17.5h.2"/>'),
  cpu: icon('<rect x="5" y="5" width="14" height="14" rx="2"/><path d="M9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/>'),
  gpu: icon('<path d="M2 4v16M2 6h19v11H2M7 17v2h7v-2"/><circle cx="14" cy="11.5" r="3"/><path d="M6 10v3"/>'),
  arrow: icon('<path d="m9 6 6 6-6 6"/>'),
  down: icon('<path d="m6 9 6 6 6-6"/>'),
};

// Fetch history separately from the status stream. A new broker may have no samples yet.
let trendAt = 0, trendBusy = false;
const trends = new Map();
async function loadTrends() {
  if (trendBusy || S.paused || S.down || Date.now() - trendAt < 30000) return;
  trendBusy = true;
  try {
    const data = await api('metrics', { query: { hours: 1 } });
    trends.clear();
    for (const row of data.samples || []) {
      if (!trends.has(row.machine)) trends.set(row.machine, []);
      trends.get(row.machine).push(row);
    }
    if (!S.paused && !S.locked && S.view === 'overview') renderMachines();
  } catch {
    trends.clear(); // Current readings and hardware controls still work without history.
  } finally {
    trendAt = Date.now();
    trendBusy = false;
  }
}

function memoryTrend(name, index) {
  const rows = trends.get(name) || [];
  const valid = r => r.reachable !== false && Number.isFinite(r.mem_used_gb);
  const values = rows.filter(valid).map(r => r.mem_used_gb);
  if (values.length < 2) return '';
  const floor = Math.min(...values), span = Math.max(1, Math.max(...values) - floor);
  const start = rows[rows.length - 1].ts - 3600;
  // Break the line at missing samples, so downtime never looks like stable usage.
  let parts = [], prev = null;
  for (const row of rows) {
    if (!valid(row)) { prev = null; continue; }
    const x = clamp((row.ts - start) / 3600 * 180, 0, 180).toFixed(1);
    const y = (41 - (row.mem_used_gb - floor) / span * 34).toFixed(1);
    if (!prev || row.ts - prev.ts > 45) parts.push({ x, path: `M${x} ${y}` });
    else parts.at(-1).path += `L${x} ${y}`;
    Object.assign(parts.at(-1), { end: x, y });
    prev = row;
  }
  const last = parts.at(-1);
  return `<svg class="sparkline" viewBox="-2 0 187 52" preserveAspectRatio="none" aria-hidden="true">
    <defs><linearGradient id="sparkline-${index}" x2="0" y2="1">
      <stop stop-color="currentColor" stop-opacity=".26"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/>
    </linearGradient></defs>
    ${parts.map(p => `<path d="${p.path}V52H${p.x}Z" fill="url(#sparkline-${index})"/>
      <path d="${p.path}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`).join('')}
    ${prev ? `<circle cx="${last.end}" cy="${last.y}" r="3" fill="currentColor"/>` : ''}
  </svg>`;
}

function fleetHeader(st, names) {
  const online = names.filter(n => st.machines[n].reachable !== false);
  const free = online.reduce((sum, n) => sum + num(st.machines[n].mem?.free_gb), 0);
  const lanes = lanesPillsHTML(st);
  return `<div class="fleet-title"><h1><button class="fleet-toggle" type="button" data-act="toggle-fleet" data-fk="fleet" aria-controls="ov-machines" aria-expanded="${!S.fleetHidden}">Machines ${device.down}</button></h1><span>${online.length}/${names.length} online</span>
    ${online.length ? `<span>${fmtGB(free)} GB free</span>` : ''}</div>
    ${lanes ? `<div class="lanes-strip">${lanes}</div>` : ''}`;
}

function ledgerHTML(name, m) {
  const mem = m.mem || {};
  const total = num(mem.total_gb) || num(mem.cap_gb) || 1;
  const pct = g => clamp(g / total * 100, 0, 100);
  const jobs = runningOf(name);
  let drawn = 0, segs = '';
  const unmW = pct(num(mem.unmanaged_gb));
  if (unmW > 0.1) {
    segs += `<div class="sg unm" style="width:${unmW.toFixed(2)}%" data-tip-title="Unmanaged memory" data-tip-strong="${esc(fmtGBu(mem.unmanaged_gb))}" data-tip-body="used outside Bouncer leases"></div>`;
  }
  for (const v of jobs) {
    const meas = num(v.measured_gb);
    const res = Math.max(num(v.res && v.res.mem_gb), meas);
    drawn += res;
    const w = pct(res);
    const susp = (v.state || '').startsWith('paused');
    const utilPct = res > 0 ? Math.round(clamp(meas / res * 100, 0, 100)) : 0;
    const hlCls = hlLeaseId === v.id ? ' is-hl' : '';
    segs += `<div data-fk="segment:${esc(v.id)}" aria-label="Inspect ${esc(v.id)} · ${esc(v.name)}" class="sg job${susp ? ' susp' : ''}${hlCls}" style="width:${w.toFixed(2)}%" role="button" tabindex="0" data-act="open" data-ref="${esc(v.id)}" data-lease-id="${esc(v.id)}" data-tip-title="${esc(v.id + ' · ' + v.name)}" data-tip-badge="${esc(susp ? 'Suspended' : 'Running')}" data-tip-cls="${susp ? 'hold' : 'ok'}" data-tip-strong="${esc(fmtGBu(meas) + ' / ' + fmtGBu(res))}" data-tip-body="(${utilPct}% of reservation)" data-tip-hint="Click to inspect lease">` +
      `<i class="fill" style="width:${res ? clamp(meas / res * 100, 0, 100).toFixed(1) : 0}%"></i>` +
      (w > 12 ? `<span class="tx">${esc(v.id)}</span>` : '') + `</div>`;
  }
  const rest = num(mem.reserved_gb) - drawn;
  if (rest > 0.05) {
    segs += `<div class="sg job" style="width:${pct(rest).toFixed(2)}%" data-tip-title="Other reservations" data-tip-strong="${esc(fmtGBu(rest))}" data-tip-body="reserved"></div>`;
  }
  const used = num(mem.unmanaged_gb) + Math.max(num(mem.reserved_gb), drawn);
  const free = Math.max(0, num(mem.cap_gb) - used);
  const freeW = pct(free);
  if (freeW > 0.1) {
    segs += `<div class="sg free" style="width:${freeW.toFixed(2)}%" data-tip-title="Free under cap" data-tip-strong="${esc(fmtGBu(mem.free_gb != null ? mem.free_gb : free))}" data-tip-body="available for new leases"></div>`;
  }
  const beyond = total - num(mem.cap_gb);
  if (beyond > 0.05) {
    segs += `<div class="sg sys" style="flex:1" data-tip-title="System reserve" data-tip-strong="${esc(fmtGBu(beyond))}" data-tip-body="kept above the ${esc(fmtGBu(mem.cap_gb))} cap"></div>`;
  }
  const capPct = clamp(num(mem.cap_gb) / total * 100, 0, 100);
  const over = used > num(mem.cap_gb) + 0.05;
  const basis = mem.basis === 'commit' ? 'commit' : 'RAM';
  const hasSusp = jobs.some(v => (v.state || '').startsWith('paused'));
  const activeUse = jobs.filter(v => !(v.state || '').startsWith('paused')).reduce((a, v) => a + num(v.measured_gb), 0);
  const suspUse = jobs.filter(v => (v.state || '').startsWith('paused')).reduce((a, v) => a + num(v.measured_gb), 0);
  return `<div class="sec-block">
    <div class="sec-lbl"><span>Memory · ${basis}</span><span class="val">free <b class="${over ? 'note-bad' : ''}">${fmtGB(mem.free_gb)} GB</b> · cap ${fmtGB(mem.cap_gb)} / ${fmtGB(mem.total_gb)} GB</span></div>
    <div class="ledger-sc">
      <div class="ledger" role="group" aria-label="${esc(name)} ${basis}: unmanaged ${fmtGB(mem.unmanaged_gb)} GB, reserved ${fmtGB(mem.reserved_gb)} GB, free ${fmtGB(mem.free_gb)} GB, cap ${fmtGB(mem.cap_gb)} GB">${segs}</div>
      ${beyond > 0.05 ? `<span class="capmark" style="left:calc(${capPct.toFixed(2)}% - 1px)" title="Cap ${fmtGB(mem.cap_gb)} GB"></span>` : ''}
    </div>
    <div class="nums">
      <span><i class="sw unm"></i>outside <b>${fmtGB(mem.unmanaged_gb)}</b></span>
      <span><i class="sw res"></i>reserved <b>${fmtGB(mem.reserved_gb)}</b></span>
      ${(!hasSusp || activeUse > 0.05) ? `<span><i class="sw use"></i>active <b>${fmtGB(activeUse)}</b></span>` : ''}
      ${hasSusp ? `<span><i class="sw susp"></i>suspended <b>${fmtGB(suspUse)}</b></span>` : ''}
      <span><i class="sw free"></i>free <b class="${over ? 'note-bad' : ''}">${fmtGB(mem.free_gb)}</b></span>
    </div>
  </div>`;
}

function cpuHTML(c, osName) {
  if (!c) return '';
  const count = num(c.count) || num(c.cap) || 1;
  const hasLoad = Array.isArray(c.load) && c.load.length > 0 && c.load[0] != null && isFinite(c.load[0]);
  const load = hasLoad ? c.load[0] : null;
  const resPct = clamp(num(c.reserved) / count * 100, 0, 100);
  const capPct = clamp(num(c.cap) / count * 100, 0, 100);
  return `<div class="meter-box">
    <div class="meter-head">
      <span class="nm">CPU <span class="dim" style="font-weight:500">${count} cores</span></span>
      <span class="vals">
        <span>res <b>${num(c.reserved)}</b>/${num(c.cap)}</span>
        ${hasLoad
          ? `<span>load <b>${load.toFixed(1)}</b></span>`
          : `<span class="chip plain sm">${osName === 'windows' ? 'Load N/A on Windows' : 'Load N/A'}</span>`}
      </span>
    </div>
    <div class="bar" role="img" aria-label="CPU: ${num(c.reserved)} reserved of cap ${num(c.cap)}, ${count} cores${hasLoad ? ', load ' + load.toFixed(1) : ', load unavailable'}">
      <i class="a" style="width:${resPct.toFixed(1)}%"></i>
      ${hasLoad ? `<i class="b accent" style="width:${clamp(load / count * 100, 0, 100).toFixed(1)}%;height:3px;top:auto;bottom:0"></i>` : ''}
      <span class="tick" style="left:calc(${capPct.toFixed(1)}% - 1px)" title="CPU cap ${num(c.cap)}"></span>
    </div>
  </div>`;
}

function gpuHTML(g) {
  const used = num(g.used_mb), total = num(g.total_mb) || 1;
  const vramPct = clamp(used / total * 100, 0, 100);
  const utilPct = clamp(num(g.util), 0, 100);
  const shortName = String(g.name || g.id).replace(/^NVIDIA (GeForce )?/, '');
  const holders = (g.holders || []).map(refLink).join('');
  return `<div class="meter-box">
    <div class="meter-head">
      <span class="nm">${esc(shortName)} <span class="id-pill">${esc(g.id)}</span></span>
      <span class="vals">
        <span>VRAM <b>${fmtGB(used / 1024)}</b>/${fmtGB(total / 1024)} GB</span>
        <span>util <b>${Math.round(utilPct)}%</b></span>
      </span>
    </div>
    <div class="bar thin" role="img" aria-label="${esc(g.id)} VRAM ${fmtGB(used / 1024)} of ${fmtGB(total / 1024)} GB, utilisation ${Math.round(utilPct)} percent">
      <i class="a" style="width:${vramPct.toFixed(1)}%"></i>
      <i class="b ok" style="width:${utilPct.toFixed(1)}%;height:3px;top:auto;bottom:0"></i>
    </div>
    <div class="gpu-foot">
      <span class="gpu-holders">${g.holders && g.holders.length ? '<span>Held by</span>' + holders : '<span class="dim">Idle — no lease holds it</span>'}</span>
      ${g.shared ? '<span class="chip plain sm">shared</span>' : ''}
    </div>
  </div>`;
}

function calloutsHTML(name, m) {
  let h = '';
  if (m.reachable === false) {
    h += `<div class="m-callout bad"><span class="m-callout-ico">${ICO.alert}</span><div class="m-callout-body">
      <div class="m-callout-hd"><strong>${esc(name)} is unreachable</strong></div>
      <div class="m-callout-txt">${esc(m.note || 'Node did not answer. Queue is paused until it returns; running jobs continue on the host.')}</div>
    </div></div>`;
  }
  const p = m.pause_trigger || {};
  const holds = m.holds || [];
  if (p.active) {
    h += `<div class="m-callout hold"><span class="m-callout-ico">${ICO.hold}</span><div class="m-callout-body">
      <div class="m-callout-hd"><strong>Game pause · ${esc(p.what || 'trigger active')}</strong><span class="ago">${agoSpan(p.since)}</span></div>
      <div class="m-callout-txt">Running jobs suspended while active; resumes automatically after quiet window.</div>
    </div></div>`;
  }
  for (const x of holds) {
    if (x.kind === 'pause' && p.active) continue;
    const title = x.kind === 'manual' ? 'Manual hold' : x.kind === 'window' ? 'Maintenance window' : x.kind === 'pause' ? 'Paused' : x.kind;
    h += `<div class="m-callout hold"><span class="m-callout-ico">${ICO.hold}</span><div class="m-callout-body">
      <div class="m-callout-hd"><strong>${esc(title)}</strong><span class="ago">${agoSpan(x.since)}</span></div>
      <div class="m-callout-txt">${esc(x.reason || 'No new jobs admitted.')}</div>
    </div></div>`;
  }
  return h;
}

function metaRailHTML(m) {
  const parts = [];
  const slots = m.slots || {};
  const sk = Object.keys(slots);
  if (sk.length) {
    const items = sk.map(k => {
      const s = slots[k];
      const pips = Array.from({ length: s.cap }, (_, i) => `<i class="pip${i < s.used ? ' on' : ''}"></i>`).join('');
      const holders = s.holders && s.holders.length ? `<span class="slot-holders">${s.holders.map(refLink).join('')}</span>` : '';
      return `<span class="slot-pill"><b>${esc(k)}</b><span class="pips" aria-hidden="true">${pips}</span><span>${s.used}/${s.cap}</span>${holders}</span>`;
    }).join('');
    parts.push(`<div class="meta-line"><span class="mlbl">Slots</span>${items}</div>`);
  }
  const disks = m.disks || {}, gates = m.disk_gates || {};
  const dk = Object.keys(disks);
  if (dk.length) {
    const items = dk.map(k => {
      const val = disks[k], gate = gates[k];
      const low = gate != null && val < gate;
      const near = !low && gate != null && val < gate * 1.3;
      return `<span class="disk-pill${low ? ' low' : near ? ' near' : ''}" title="${gate != null ? 'Gate ' + gate + ' GB' : ''}"><span>${esc(k)}</span><b>${fmtGB(val)} GB</b>${low ? '<span>&lt; ' + esc(gate) + 'G gate</span>' : ''}</span>`;
    }).join('');
    parts.push(`<div class="meta-line"><span class="mlbl">Disks</span>${items}</div>`);
  }
  const top = (m.unmanaged_top || []).slice(0, 4);
  if (top.length) {
    const items = top.map(t => `<span class="proc-chip"><span>${esc(t.name)}</span><b>${fmtGB(t.gb)}G</b></span>`).join('');
    parts.push(`<div class="meta-line" title="Largest processes outside Bouncer"><span class="mlbl">Outside</span>${items}</div>`);
  }
  return parts.length ? `<div class="meta-rail">${parts.join('')}</div>` : '';
}

function machineCard(name, m, index) {
  const manual = (S.status.manual_holds || []).find(h => h.machine === name);
  const down = m.reachable === false;
  const l = m.link || {};
  const stale = num(l.state_age_s) > 20;
  const errs = l.errors || [];
  const hasHold = (m.holds && m.holds.length > 0) || (m.pause_trigger && m.pause_trigger.active);
  const lowDisk = Object.keys(m.disks || {}).some(k => (m.disk_gates || {})[k] != null && m.disks[k] < m.disk_gates[k]);

  const [tone, label] = down ? ['bad', 'Offline'] : errs.length ? ['bad', 'Link error'] :
    stale ? ['warn', 'Stale'] : lowDisk ? ['warn', 'Low disk'] :
    m.pause_trigger?.active ? ['hold', 'Game pause'] : hasHold ? ['warn', manual ? 'On hold' : 'Paused'] : ['ok', 'Online'];
  const expanded = S.expanded === name;
  const mem = m.mem || {};
  const local = (l.mode || m.type) === 'local';
  const os = { linux: 'Linux', macos: 'macOS', windows: 'Windows', darwin: 'macOS' }[m.os] || m.os;
  const isFiltered = S.ovMachine === name;
  const gpus = m.gpus || [];
  const ageTxt = l.state_age_s != null ? (l.state_age_s < 1 ? l.state_age_s.toFixed(1) + 's' : fmtDur(l.state_age_s, true)) : '';

  const summary = down ? 'Last known values' : stale ? `Last seen ${ageTxt} ago` :
    [os, local ? 'Local' : (l.mode || m.type || '').toUpperCase()].filter(Boolean).join(' · ');
  const hint = [m.note, ...errs, ...(m.holds || []).map(h => h.reason)].filter(Boolean).join(' · ');
  const gpuBusy = gpus.filter(g => g.holders?.length).length;
  const sparkline = down || stale ? '' : memoryTrend(name, index);
  return `<article class="mcard st-${tone}${down ? ' down' : ''}${isFiltered ? ' is-filtered' : ''}" aria-label="${esc(name)}">
    <button class="machine-toggle" type="button" data-act="machine-details" data-ref="${esc(name)}" data-fk="details:${esc(name)}"
      aria-expanded="${expanded}" aria-controls="hardware-${index}" title="${esc(hint || 'Show hardware and scheduling controls')}">
      <span class="host-head">
        <span class="host-icon">${local ? device.local : device.remote}</span>
        <span class="host"><strong>${esc(name)}</strong><small>${esc(summary)}</small></span>
        <span class="health"><i class="dot ${tone}"></i>${label}</span>
      </span>
      <span class="readings">
        <span class="memory"><small>${mem.basis === 'commit' ? 'Commit' : 'Memory'} used${sparkline ? '<span class="history-label"> · 1h</span>'  : ''}</small>
          <span><strong>${fmtGB(mem.used_gb)}</strong> / ${fmtGB(mem.total_gb)} GB</span></span>
        ${sparkline}
      </span>
      <span class="host-foot">
        ${m.cpu ? `<span>${device.cpu} CPU <b>${num(m.cpu.reserved)}/${num(m.cpu.cap)}</b></span>` : ''}
        ${gpus.length ? `<span>${device.gpu} GPU <b>${gpuBusy}/${gpus.length}</b></span>` : ''}
        <span class="details-link">${expanded ? 'Less' : 'Details'} ${device.down}</span>
      </span>
    </button>
  </article>
  <div class="hardware panel" id="hardware-${index}"${expanded ? '' : ' hidden'}>
    <div class="mcard-h">
      <h3>${esc(name)}</h3><span class="dim">${esc(l.mode || m.type)}${ageTxt ? ' · ' + esc(ageTxt) + ' ago' : ''}</span>
      <div class="sp">
        <button type="button" class="btn sm${isFiltered ? ' primary' : ''}" data-act="filter-machine" data-ref="${esc(name)}" data-fk="fm:${esc(name)}" aria-pressed="${isFiltered}">${ICO.filter} ${isFiltered ? 'All jobs' : 'Filter jobs'}</button>
        ${ACTIONS ? (manual ? btn('release', name, 'Release', 'sm hold-btn') : btn('hold', name, 'Hold…', 'sm')) : ''}
      </div>
    </div>
    ${errs.length ? `<div class="m-callout bad"><span class="m-callout-ico">${ICO.alert}</span><div class="m-callout-body"><div class="m-callout-hd"><strong>Link errors</strong></div><div class="m-callout-txt">${errs.map(esc).join('<br>')}</div></div></div>` : ''}
    ${calloutsHTML(name, m)}
    <div class="hardware-grid">
      <div class="hardware-usage">${ledgerHTML(name, m)}${cpuHTML(m.cpu, m.os)}</div>
      ${gpus.length ? `<div class="gpu-stack">${gpus.map(gpuHTML).join('')}</div>` : ''}
    </div>
    ${metaRailHTML(m)}
  </div>`;
}

function leaseMatchesFilter(v) {
  if (S.ovMachine && v.machine !== S.ovMachine) return false;
  const q = S.ovQuery.trim().toLowerCase();
  if (!q) return true;
  const hay = [v.id, v.name, v.owner, v.kind, v.machine, v.actor, v.t3_thread, v.wait_cause, v.wait_reason].filter(Boolean).join(' ').toLowerCase();
  return hay.includes(q);
}

function updateFilterBar() {
  const st = S.status;
  if (!st) return;
  const sel = $('#ov-machine');
  if (!sel) return;
  const names = Object.keys(st.machines || {});
  if (S.ovMachine && !names.includes(S.ovMachine)) S.ovMachine = '';
  setHTML(sel, '<option value="">All machines</option>' + names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join(''));
  sel.value = S.ovMachine;
  const clr = $('#ov-search-clear'), hint = $('#ov-search-hint');
  if (clr && hint) {
    const hasQ = !!S.ovQuery;
    clr.hidden = !hasQ;
    hint.hidden = hasQ;
  }
}

const jobIcons = {
  build: icon('<path d="m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5"/>'),
  test: icon('<path d="M9 3h6M10 3v7l-6 9a1.4 1.4 0 0 0 1 2h14a1.4 1.4 0 0 0 1-2l-6-9V3M7 15h10"/>'),
  agent: icon('<rect x="3" y="7" width="18" height="13" rx="4"/><path d="M12 3v4m-3 5v2m6-2v2M1 12v3m22-3v3"/>'),
  render: icon('<path d="m12 3 10 5-10 5L2 8zm-10 9 10 5 10-5M2 16l10 5 10-5"/>'),
  ml: device.cpu,
  job: icon('<path d="M4 5l7 7-7 7m8 0h8"/>'),
};

function jobName(v) {
  const kind = (v.kind || '').split('-')[0];
  const glyph = Object.hasOwn(jobIcons, kind) ? kind : 'job';
  const t3 = v.t3_thread ? `<span title="T3 thread ${esc(v.t3_thread)}"> · T3</span>` : '';
  return `<td class="col-lease"><button type="button" class="lease-link" data-act="open" data-ref="${esc(v.id)}" data-fk="open:${esc(v.id)}">
    <span class="job-icon ${glyph}">${jobIcons[glyph]}</span>
    <span class="identity"><span class="nm">${esc(v.name || v.id)}</span>
    <small>${esc(v.id)} · ${esc(ownerName(v.owner))}${t3}</small></span>
  </button></td>`;
}

function jobActions(v) {
  return `<td class="act"><div class="act-grp">
    ${btn('copy-cli', v.id, ICO.copy, 'sm ghost icon-only', `title="Copy CLI command for ${esc(v.id)}" aria-label="Copy CLI command for ${esc(v.id)}"`)}
    ${btn('inspect', v.id, device.arrow, 'sm ghost icon-only', `title="Job details and actions" aria-label="Inspect ${esc(v.id)}"`)}
  </div></td>`;
}

function jobMachine(v) {
  return `<td class="placement">${esc(v.machine)}<small>${esc(v.kind)}</small></td>`;
}

function runningTable(rows) {
  let h = '<div class="scroll-x"><table class="t"><thead><tr><th>Job</th><th>Status</th><th>Machine</th><th>Resources</th><th>Memory used / reserved</th><th>Elapsed / estimate</th><th class="num">Actions</th></tr></thead><tbody>';
  for (const v of rows) {
    const r = v.res || {};
    const res = num(r.mem_gb), meas = v.measured_gb;
    const el = v.started_at ? nowS() - v.started_at : 0;
    const est = num(v.est_min) * 60;
    const cpu = v.cpu_alloc ?? r.cpu;
    const gpu = v.gpu_assigned || r.gpu;
    const overrun = est && el > est;
    const extra = [gpu, ...(r.slots || []), r.claude && 'Claude', r.codex && 'Codex'].filter(Boolean).join(' · ');
    h += `<tr class="${hlLeaseId === v.id ? 'is-hl' : ''}" data-lease-row="${esc(v.id)}" data-lease-id="${esc(v.id)}">
      ${jobName(v)}
      <td class="result">${stateChip(v.state)}</td>
      ${jobMachine(v)}
      <td class="allocation">${cpu ? esc(cpu) + ' CPU' : '–'}<small>${esc(extra)}</small></td>
      <td class="memory-cell"><div class="pg"><span class="tx"><b>${fmtGB(meas)}</b> / ${fmtGB(res)} GB</span>
        <div class="bar${meas > res ? ' over' : ''}"><i class="b" style="width:${res ? clamp(num(meas) / res * 100, 0, 100).toFixed(1) : 0}%"></i></div></div></td>
      <td class="time-cell"><div class="pg"><span class="tx"><b>${sinceSpan(v.started_at)}</b>${est ? ` / ${esc(fmtDur(est, true))}` : ''}</span>
        ${est ? `<div class="bar ${overrun ? 'over' : ''}"><i class="b accent" style="width:${clamp(el / est * 100, 0, 100).toFixed(1)}%"></i></div>` : ''}</div></td>
      ${jobActions(v)}
    </tr>`;
  }
  return h + '</tbody></table></div>';
}

function queueTable(rows) {
  const ranks = new Map(S.status.queue.map((v, i) => [v.id, i + 1]));
  let h = '<div class="scroll-x"><table class="t"><thead><tr><th>#</th><th>Job</th><th>Machine</th><th>Priority</th><th>Waiting</th><th>Why it waits</th><th>Expected start</th><th class="num">Actions</th></tr></thead><tbody>';
  for (const v of rows) {
    h += `<tr data-lease-row="${esc(v.id)}">
      <td class="rank dim">${ranks.get(v.id)}</td>
      ${jobName(v)}${jobMachine(v)}
      <td class="priority">${esc(v.eff_prio ?? v.prio)}</td>
      <td class="waited">${sinceSpan(v.queued_at)}</td>
      <td class="why">${causeChip(v.wait_cause)}<span class="txt">${esc((v.wait_reason || 'Waiting for the next scheduler check.').replace(/^waiting: /i, ''))}</span></td>
      <td class="eta">${etaText(v.eta)}</td>
      ${jobActions(v)}
    </tr>`;
  }
  return h + '</tbody></table></div>';
}

function recentTable(rows) {
  // The local broker returns the newest IDs last. Surface the latest completions first.
  rows.sort((a, b) => num(b.ended_at) - num(a.ended_at));
  let h = '<div class="scroll-x"><table class="t"><thead><tr><th>Job</th><th>Result</th><th>Machine</th><th>Duration</th><th>Peak / reserved</th><th>Ended</th><th class="num">Actions</th></tr></thead><tbody>';
  for (const v of rows) {
    const dur = v.started_at && v.ended_at ? v.ended_at - v.started_at : null;
    const resMem = num(v.res?.mem_gb);
    const over = resMem && v.peak_gb > resMem + 0.05;
    h += `<tr data-lease-row="${esc(v.id)}">
      ${jobName(v)}
      <td class="result">${stateChip(v.state)}${v.exit_code ? `<small>exit ${esc(v.exit_code)}</small>` : ''}</td>
      ${jobMachine(v)}
      <td class="duration">${dur == null ? '–' : esc(fmtDur(dur))}</td>
      <td class="peak"><b${over ? ' class="over-tx" title="Peak exceeded reservation"' : ''}>${fmtGB(v.peak_gb)}</b> / ${fmtGB(resMem)} GB</td>
      <td class="ended">${agoSpan(v.ended_at)}</td>
      ${jobActions(v)}
    </tr>`;
  }
  return h + '</tbody></table></div>';
}

const views = [
  ['run', 'Active', 'running', runningTable],
  ['queue', 'Queued', 'queue', queueTable],
  ['recent', 'Recent', 'recent', recentTable],
];

function renderMachines() {
  const st = S.status;
  const names = Object.keys(st.machines || {});
  setHTML($('#fleet-header'), fleetHeader(st, names));
  const machines = $('#ov-machines');
  machines.hidden = S.fleetHidden;
  machines.style.setProperty('--columns', Math.max(1, Math.min(3, names.length)));
  setHTML(machines, names.length ? names.map((n, i) => machineCard(n, st.machines[n], i)).join('') :
    '<div class="empty panel"><strong>No machines configured</strong>Add a machine to your Bouncer configuration to start scheduling jobs.</div>');
}

function renderOverview() {
  const root = $('#view-overview');
  const st = S.status;
  if (!st) {
    setHTML(root, S.down ? '<div class="panel empty"><strong>Waiting for bouncerd</strong>The dashboard shows machines, jobs and the queue as soon as the broker answers.</div>' : '<div class="empty">Connecting to Bouncer…</div>');
    return;
  }
  if (!root.querySelector('#ov-machines')) {
    root.innerHTML = `<div class="stack">
      <section aria-label="Machines">
        <div id="fleet-header"></div>
        <div id="ov-machines" class="machines"></div>
      </section>
      <section class="jobs" aria-label="Jobs">
        <div class="jobs-heading"><h2>Jobs</h2><div id="queue-summary"></div></div>
        <div class="panel">
          <div class="filter-bar">
            <div class="job-views" id="job-views" role="group" aria-label="Job status"></div>
            <div class="job-filters">
              <div class="search-box">
                <span class="s-ico">${ICO.search}</span>
                <input type="search" id="ov-search" aria-label="Filter jobs" placeholder="Filter jobs…" autocomplete="off" value="${esc(S.ovQuery)}">
                <kbd class="s-hint" id="ov-search-hint">/</kbd>
                <button type="button" class="s-clear" id="ov-search-clear" hidden aria-label="Clear search">&times;</button>
              </div>
              <select id="ov-machine" aria-label="Filter jobs by machine"></select>
            </div>
          </div>
          ${views.map(([key,label]) => `<section id="ov-${key}" aria-label="${label} jobs" hidden></section>`).join('')}
        </div>
      </section>
    </div>`;
    $('#ov-machine').addEventListener('change', e => {
      S.ovMachine = e.target.value;
      renderOverview();
    });
    const inp = $('#ov-search');
    inp.addEventListener('input', () => {
      S.ovQuery = inp.value;
      updateFilterBar();
      renderOverviewTables();
    });
    $('#ov-search-clear').addEventListener('click', () => {
      S.ovQuery = '';
      inp.value = '';
      updateFilterBar();
      renderOverviewTables();
      inp.focus();
    });
  }
  updateFilterBar();
  renderMachines();
  loadTrends();
  renderOverviewTables();
}

function renderOverviewTables() {
  const st = S.status;
  if (!st || !$('#ov-run')) return;
  const filtered = S.ovMachine || S.ovQuery.trim();
  const matching = views.map(([, , field]) => (st[field] || []).filter(leaseMatchesFilter));
  const selected = S.jobView || views[matching.findIndex(rows => rows.length)]?.[0] || 'run';
  const buttons = views.map(([key, label, field, render], i) => {
    const rows = matching[i];
    const on = selected === key;
    const el = $('#ov-' + key);
    el.hidden = !on;
    if (on) {
      const empty = filtered
        ? `<strong>No matching ${label.toLowerCase()} jobs</strong>${btn('clear-filters', '', 'Clear filters', 'sm')}`
        : ['<strong>No active jobs</strong>Jobs appear here when the broker starts them.', '<strong>Queue is empty</strong>No jobs are waiting for resources.', '<strong>No recent jobs</strong>Finished jobs will appear here.'][i];
      setHTML(el, rows.length ? render(rows) : `<div class="empty">${empty}</div>`);
    }
    return btn('job-view', key, `${label} <span>${rows.length}</span>`, 'ghost', `aria-pressed="${on}" aria-controls="ov-${key}"`);
  });
  setHTML($('#job-views'), buttons.join(''));
  const queue = matching[1];
  const next = queue.filter(v => v.eta != null).sort((a,b) => a.eta - b.eta)[0];
  const oldest = queue.reduce((old,v) => !old || v.queued_at < old.queued_at ? v : old, null);
  setHTML($('#queue-summary'), oldest ?
    `<button type="button" class="next-up" data-act="show-queue" data-fk="show-queue">${GLYPH.clock} Longest wait <b>${agoSpan(oldest.queued_at,true)}</b>${next ? `<span>Next start <b>${esc(fmtClock(next.eta))}</b></span>` : ''}${device.arrow}</button>` : '');
}

function showQueue() {
  S.jobView = 'queue';
  if (S.view !== 'overview') location.hash = '#overview';
  else renderOverviewTables();
  requestAnimationFrame(() => {
    const control = $('#job-views [data-ref="queue"]');
    control?.focus({ preventScroll: true });
    control?.closest('.jobs').scrollIntoView({ block: 'nearest' });
  });
}

/* ================================================================ charts (SVG + synchronized crosshairs) */
const CHARTS = new Map();
const MGROUPS = new Map();
let chartSeq = 0;

function zoneOffsetS(tsS) {
  const f = dtf('parts', { year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric', hourCycle: 'h23' });
  const p = {};
  for (const x of f.formatToParts(tsS * 1000)) p[x.type] = +x.value;
  return (Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - Math.floor(tsS) * 1000) / 1000;
}
function timeTicks(t0, t1, maxTicks) {
  const span = Math.max(1, t1 - t0);
  const steps = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800];
  const step = steps.find(s => span / s <= maxTicks) || 172800;
  const off = zoneOffsetS(t0);
  const out = [];
  for (let t = Math.ceil((t0 + off) / step) * step - off; t <= t1; t += step) out.push(t);
  return { ticks: out, step };
}
function tickLabel(t, step, span) {
  if (step >= 86400) return dtf('tl-d', { weekday: 'short', day: 'numeric' }).format(t * 1000);
  if (span > 2 * 86400) return dtf('tl-dh', { weekday: 'short', hour: '2-digit', minute: '2-digit', hour12: false }).format(t * 1000);
  return fmtClock(t);
}
function niceAxis(max, integer) {
  if (!(max > 0)) return integer ? { ymax: 4, step: 1 } : { ymax: 1, step: 0.25 };
  if (integer) {
    const raw = max / 4;
    const step = raw <= 1 ? 1 : raw <= 2 ? 2 : raw <= 5 ? 5 : Math.ceil(raw / 5) * 5;
    return { ymax: step * Math.max(2, Math.ceil(max / step - 1e-9)), step };
  }
  const raw = max / 4, p = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / p;
  const step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
  return { ymax: step * Math.ceil(max / step - 1e-9), step };
}
function bucketize(ts, cols, max) {
  const n = ts.length;
  if (n <= max) return { ts, cols };
  const size = Math.ceil(n / max), t2 = [], c2 = cols.map(() => []);
  for (let i = 0; i < n; i += size) {
    const e = Math.min(n, i + size);
    t2.push(ts[e - 1]);
    cols.forEach((c, k) => {
      let s = 0, m = 0;
      for (let j = i; j < e; j++) if (c[j] != null && isFinite(c[j])) { s += c[j]; m++; }
      c2[k].push(m ? s / m : null);
    });
  }
  return { ts: t2, cols: c2 };
}

function fmtAxisNum(v, step, suffix = '') {
  if (v == null || !isFinite(v)) return '–';
  const dec = step >= 1 ? 0 : step >= 0.1 ? 1 : 2;
  return (dec === 0 ? String(Math.round(v)) : v.toFixed(dec)) + suffix;
}
function vramAxis(capGb, obsGb) {
  const snappedCap = Math.abs(capGb - Math.round(capGb)) < 0.25 ? Math.round(capGb) : capGb;
  const top = Math.max(snappedCap, obsGb || 0);
  const presets = [[8, 2], [12, 3], [16, 4], [24, 6], [32, 8], [48, 12], [64, 16], [80, 20], [96, 24], [128, 32]];
  for (const [ym, ys] of presets) {
    if (top <= ym + 1e-6) return { ymax: ym, ystep: ys };
  }
  const ax = niceAxis(top, true);
  return { ymax: ax.ymax, ystep: ax.step };
}
function chartHTML(spec) {
  const id = 'c' + (++chartSeq);
  const W = spec.W || 420, H = spec.H || 156, L = 40, R = 10, T = 10, B = 22;
  const pw = W - L - R, ph = H - T - B;
  const b = bucketize(spec.ts, spec.series.map(s => s.vals), Math.max(60, Math.floor(pw / 2)));
  const ts = b.ts, series = spec.series.map((s, i) => Object.assign({}, s, { vals: b.cols[i] }));
  const extraCls = spec.spanCls ? ' ' + spec.spanCls : '';
  if (!ts.length) return `<div class="chart${extraCls}"><div class="chart-h"><h4>${esc(spec.title)}</h4></div><div class="empty">No samples in this range yet.</div></div>`;
  const t0 = spec.t0 != null ? spec.t0 : ts[0], t1 = spec.t1 != null ? spec.t1 : ts[ts.length - 1];
  let ymax = spec.ymax, ystep = spec.ystep || null;
  if (!ymax) {
    ymax = 0;
    series.forEach(s => s.vals.forEach(v => { if (v != null && isFinite(v) && v > ymax) ymax = v; }));
    const ax = niceAxis(ymax * (spec.intAxis ? 1 : 1.06), !!spec.intAxis);
    ymax = ax.ymax;
    ystep = ystep || ax.step;
  } else if (!ystep) {
    ystep = (ymax % 4 === 0) ? ymax / 4 : niceAxis(ymax, !!spec.intAxis).step;
  }
  const X = t => L + (t1 === t0 ? 0 : (t - t0) / (t1 - t0) * pw);
  const Y = v => T + ph - clamp(v / ymax, 0, 1) * ph;
  const yt = [];
  for (let v = 0; v <= ymax + ystep * 0.01; v += ystep) yt.push(v);
  const fmt = safeFmt(spec.fmt || (v => fmtAxisNum(v, ystep)));
  const yFmt = safeFmt(spec.yFmt ? (v => spec.yFmt(v, ystep)) : (v => fmtAxisNum(v, ystep)));

  let g = '<g class="grid ax">';
  yt.forEach((v, idx) => {
    const yy = Y(v).toFixed(1);
    g += `<line class="${idx === 0 ? 'base' : ''}" x1="${L}" x2="${W - R}" y1="${yy}" y2="${yy}"/><text x="${L - 6}" y="${(Y(v) + 3.5).toFixed(1)}" text-anchor="end">${esc(yFmt(v))}</text>`;
  });
  const tk = timeTicks(t0, t1, Math.max(3, Math.floor(pw / 95)));
  tk.ticks.forEach(t => { g += `<text x="${X(t).toFixed(1)}" y="${H - 5}" text-anchor="middle">${esc(tickLabel(t, tk.step, t1 - t0))}</text>`; });
  g += '</g>';

  let z = '';
  (spec.zones || []).forEach(([a, c]) => {
    const x1 = X(Math.max(a, t0)), x2 = X(Math.min(c, t1));
    z += `<rect class="zone" x="${x1.toFixed(1)}" y="${T}" width="${Math.max(2, x2 - x1).toFixed(1)}" height="${ph}"/>`;
  });

  let defs = '<defs>', paths = '';
  const y0Str = Y(0).toFixed(1);
  series.forEach((s, si) => {
    let d = '', areaD = '', segD = '', run = false, lastX = 0, firstX = 0;
    const flushArea = () => {
      if (segD) { areaD += `${segD}L${lastX},${y0Str}L${firstX},${y0Str}Z`; segD = ''; }
    };
    s.vals.forEach((v, i) => {
      if (v == null || !isFinite(v)) { flushArea(); run = false; return; }
      const x = X(ts[i]).toFixed(1), y = Y(v).toFixed(1);
      if (!run) {
        const move = `M${x},${y}`;
        d += move; segD = move; firstX = x; run = true;
      } else {
        const seg = s.step ? `H${x}V${y}` : `L${x},${y}`;
        d += seg; segD += seg;
      }
      lastX = x;
    });
    flushArea();
    if (s.area && areaD) {
      const gid = `g-${id}-${si}`;
      defs += `<linearGradient id="${gid}" class="${s.cls}" x1="0" y1="0" x2="0" y2="1"><stop class="s-stop-top" offset="0%"/><stop class="s-stop-bot" offset="100%"/></linearGradient>`;
      paths += `<path class="s-area ${s.cls}" style="fill:url(#${gid})" d="${areaD}"/>`;
    }
    if (d) paths += `<path class="s-line ${s.cls}" d="${d}"${s.dash ? ` stroke-dasharray="${s.dash}"` : ''}/>`;
  });
  defs += '</defs>';

  const legend = series.map(s => `<span class="li"><svg viewBox="0 0 18 8" aria-hidden="true"><line class="sw-l ${s.cls}" x1="0" x2="18" y1="4" y2="4"${s.dash ? ` stroke-dasharray="${s.dash}"` : ''}/></svg>${esc(s.label)}</span>`).join('') +
    ((spec.zones || []).length ? '<span class="li"><svg viewBox="0 0 18 8" aria-hidden="true"><rect class="zone" x="0.5" y="0.5" width="17" height="7" rx="1"/></svg>unreachable</span>' : '');

  const last = ts.length - 1;
  const maxOf = vals => {
    let pk = null;
    for (const v of vals) if (v != null && isFinite(v) && (pk == null || v > pk)) pk = v;
    return pk;
  };
  const nowParts = series.filter(s => s.now !== false).map(s => {
    const sf = safeFmt(s.fmt || fmt);
    let pkHtml = '';
    if (s.showPeak) {
      const pk = maxOf(s.vals);
      if (pk != null) {
        const pf = safeFmt(s.pkFmt || s.fmt || fmt);
        pkHtml = ` <span class="dim">(pk ${esc(pf(pk))})</span>`;
      }
    }
    return `<span>${esc(s.label)} <b>${esc(sf(s.vals[last]))}</b>${pkHtml}</span>`;
  });
  if (spec.peakMode === 'all') {
    let allPk = null;
    const activeSeries = series.filter(s => s.now !== false);
    for (const s of activeSeries) {
      const pk = maxOf(s.vals);
      if (pk != null && (allPk == null || pk > allPk)) allPk = pk;
    }
    if (allPk != null) {
      const pf = safeFmt(spec.pkFmt || (activeSeries[0] && activeSeries[0].fmt) || fmt);
      nowParts.push(`<span class="dim" title="Peak across all series in range">pk ${esc(pf(allPk))}</span>`);
    }
  }
  const ariaLatest = series.map(s => `${s.label} ${safeFmt(s.fmt || fmt)(s.vals[last])}`).join(', ');
  const mgroup = spec.mgroup || '';
  CHARTS.set(id, { id, mgroup, ts, series, W, H, L, R, T, ph, pw, t0, t1, fmt, X, Y, spec });
  if (mgroup) {
    if (!MGROUPS.has(mgroup)) MGROUPS.set(mgroup, []);
    MGROUPS.get(mgroup).push(id);
  }

  return `<div class="chart${extraCls}" data-cid="${id}" data-mgroup="${esc(mgroup)}" tabindex="0" role="group" aria-label="${esc(spec.title)}. Latest: ${esc(ariaLatest)}. Use left and right arrow keys to inspect.">
    <div class="chart-h">
      <h4>${esc(spec.title)}</h4>
      ${spec.badge ? `<span class="chip plain sm">${esc(spec.badge)}</span>` : ''}
      <span class="now">${nowParts.join('')}</span>
      <span class="sync-readout" hidden></span>
    </div>
    <div class="legend">${legend}</div>
    <svg class="plot" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" preserveAspectRatio="xMidYMid meet" aria-hidden="true">${defs}${g}${z}${paths}<line class="xh" y1="${T}" y2="${T + ph}" x1="0" x2="0" style="display:none"/><g class="hds"></g></svg>
    <div class="tip" hidden></div>
  </div>`;
}

function nearestIdx(ts, t) {
  let lo = 0, hi = ts.length - 1;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (ts[mid] < t) lo = mid + 1; else hi = mid; }
  if (lo > 0 && Math.abs(ts[lo - 1] - t) < Math.abs(ts[lo] - t)) lo--;
  return lo;
}

function bindCharts(root) {
  const domById = new Map();
  $$('.chart[data-cid]', root).forEach(el => {
    const id = el.dataset.cid;
    const c = CHARTS.get(id);
    if (!c) return;
    domById.set(id, {
      el, c,
      svg: $('svg.plot', el),
      xh: $('.xh', el),
      hds: $('.hds', el),
      tip: $('.tip', el),
      nowEl: $('.now', el),
      syncEl: $('.sync-readout', el),
      idx: null,
    });
  });

  function showOne(entry, i, withTooltip) {
    const { el, c, svg, xh, hds, tip, nowEl, syncEl } = entry;
    entry.idx = clamp(i, 0, c.ts.length - 1);
    const idx = entry.idx;
    const x = c.X(c.ts[idx]);
    xh.setAttribute('x1', x); xh.setAttribute('x2', x); xh.style.display = '';
    hds.innerHTML = c.series.filter(s => s.vals[idx] != null && isFinite(s.vals[idx])).map(s =>
      `<circle class="hd ${s.cls}" cx="${x}" cy="${c.Y(s.vals[idx])}" r="3.6"/>`).join('');
    el.classList.add('is-synced');
    if (withTooltip) {
      if (syncEl) syncEl.hidden = true;
      if (nowEl) nowEl.hidden = false;
      tip.hidden = false;
      tip.innerHTML = `<div class="tm">${esc(fmtDT(c.ts[idx]))}</div>` + c.series.map(s => {
        const sf = safeFmt(s.fmt || c.fmt);
        return `<div class="ln"><span><svg viewBox="0 0 18 8" width="16" height="8" aria-hidden="true"><line class="sw-l ${s.cls}" x1="0" x2="18" y1="4" y2="4"${s.dash ? ` stroke-dasharray="${s.dash}"` : ''}/></svg>${esc(s.label)}</span><b>${esc(sf(s.vals[idx]))}</b></div>`;
      }).join('');
      const sr = svg.getBoundingClientRect(), pr = el.getBoundingClientRect();
      const k = sr.width / c.W;
      let left = (sr.left - pr.left) + x * k + 12;
      if (left + tip.offsetWidth > pr.width - 6) left = (sr.left - pr.left) + x * k - tip.offsetWidth - 12;
      tip.style.left = Math.max(6, left) + 'px';
      tip.style.top = (sr.top - pr.top + 4) + 'px';
    } else {
      tip.hidden = true;
      if (syncEl && nowEl) {
        const txt = c.series.slice(0, 2).map(s => `${s.label} ${safeFmt(s.fmt || c.fmt)(s.vals[idx])}`).join(' · ');
        syncEl.textContent = `${fmtClock(c.ts[idx])} · ${txt}`;
        syncEl.hidden = false;
        nowEl.hidden = true;
      }
    }
  }

  function hideOne(entry) {
    entry.idx = null;
    entry.xh.style.display = 'none';
    entry.hds.innerHTML = '';
    entry.tip.hidden = true;
    entry.el.classList.remove('is-synced');
    if (entry.syncEl) entry.syncEl.hidden = true;
    if (entry.nowEl) entry.nowEl.hidden = false;
  }

  function syncGroup(mgroup, tVal, sourceId) {
    const ids = (mgroup && MGROUPS.get(mgroup)) || [sourceId];
    for (const id of ids) {
      const entry = domById.get(id);
      if (!entry) continue;
      showOne(entry, nearestIdx(entry.c.ts, tVal), id === sourceId);
    }
  }

  function clearGroup(mgroup, sourceId) {
    const ids = (mgroup && MGROUPS.get(mgroup)) || [sourceId];
    for (const id of ids) {
      const entry = domById.get(id);
      if (entry) hideOne(entry);
    }
  }

  domById.forEach(entry => {
    const { el, c, svg } = entry;
    svg.addEventListener('pointermove', e => {
      const r = svg.getBoundingClientRect();
      if (!r.width) return;
      const x = (e.clientX - r.left) / (r.width / c.W);
      const t = c.t0 + (x - c.L) / c.pw * (c.t1 - c.t0);
      const idx = nearestIdx(c.ts, t);
      syncGroup(c.mgroup, c.ts[idx], c.id);
    });
    svg.addEventListener('pointerleave', () => clearGroup(c.mgroup, c.id));
    el.addEventListener('keydown', e => {
      if (e.key === 'ArrowLeft') {
        const i = clamp(entry.idx == null ? c.ts.length - 1 : entry.idx - 1, 0, c.ts.length - 1);
        syncGroup(c.mgroup, c.ts[i], c.id);
        e.preventDefault();
      } else if (e.key === 'ArrowRight') {
        const i = clamp(entry.idx == null ? c.ts.length - 1 : entry.idx + 1, 0, c.ts.length - 1);
        syncGroup(c.mgroup, c.ts[i], c.id);
        e.preventDefault();
      } else if (e.key === 'Escape') {
        clearGroup(c.mgroup, c.id);
      }
    });
    el.addEventListener('blur', () => clearGroup(c.mgroup, c.id));
  });
}

/* ================================================================ performance */
const RANGES = [[1, '1 h'], [6, '6 h'], [24, '24 h'], [168, '7 d']];
function samplesByMachine() {
  const out = {};
  for (const s of (S.metrics && S.metrics.samples) || []) (out[s.machine] = out[s.machine] || []).push(s);
  for (const k in out) out[k].sort((a, b) => a.ts - b.ts);
  return out;
}
function unreachableZones(rows, interval) {
  const z = [];
  let a = null;
  rows.forEach(r => {
    if (r.reachable === false) { if (a == null) a = r.ts; }
    else if (a != null) { z.push([a, r.ts]); a = null; }
  });
  if (a != null) z.push([a, rows[rows.length - 1].ts + (interval || 15)]);
  return z;
}

function machineCharts(name, rows, W, cols) {
  const m = (S.status && S.status.machines[name]) || {};
  const ts = rows.map(r => r.ts);
  const t1 = nowS(), t0 = t1 - S.range * 3600;
  const zones = unreachableZones(rows, S.metrics && S.metrics.interval_s);
  const base = { ts, t0, t1, W, zones, mgroup: name };
  const gb = safeFmt(v => fmtGB(v) + ' GB');
  const gpus = m.gpus || [];
  const wideW = cols >= 2 ? W * 2 + 38 : W;
  let h = '';

  h += chartHTML(Object.assign({}, base, {
    title: 'Memory', fmt: gb, yFmt: (v, st) => fmtAxisNum(v, st), series: [
      { label: 'Used', cls: 'k-used', area: true, showPeak: true, pkFmt: fmtGB, vals: rows.map(r => r.mem_used_gb), fmt: gb },
      { label: 'Reserved', cls: 'k-res', step: true, dash: '6 3', vals: rows.map(r => r.mem_reserved_gb), fmt: gb },
      { label: 'Cap', cls: 'k-cap', dash: '2 3', now: false, vals: rows.map(r => r.mem_cap_gb), fmt: gb },
    ],
  }));

  const capCpu = num(m.cpu && m.cpu.cap);
  const loadVals = rows.map(r => r.cpu_load);
  const hasAnyLoad = loadVals.some(v => v != null && isFinite(v));
  const cpuSeries = [];
  if (hasAnyLoad) cpuSeries.push({ label: 'Load', cls: 'k-load', area: true, showPeak: true, vals: loadVals, fmt: safeFmt(v => v.toFixed(1)) });
  cpuSeries.push({ label: 'Reserved', cls: 'k-res', area: !hasAnyLoad, showPeak: !hasAnyLoad, step: true, dash: hasAnyLoad ? '6 3' : '', vals: rows.map(r => r.cpu_reserved), fmt: safeFmt(v => String(Math.round(v))) });
  if (capCpu) cpuSeries.push({ label: 'Cap', cls: 'k-cap', dash: '2 3', now: false, vals: rows.map(() => capCpu), fmt: safeFmt(v => String(v)) });
  h += chartHTML(Object.assign({}, base, {
    title: 'CPU',
    badge: !hasAnyLoad ? (m.os === 'windows' ? 'Load N/A on Windows' : 'Load N/A') : '',
    yFmt: (v, st) => fmtAxisNum(v, st),
    series: cpuSeries,
  }));

  if (gpus.length) {
    const gcls = ['k-g0', 'k-g1', 'k-g2'], gdash = ['', '7 3', '2 3'];
    const singleGpu = gpus.length === 1;
    h += chartHTML(Object.assign({}, base, {
      title: 'GPU utilisation', ymax: 100, ystep: 25,
      yFmt: v => Math.round(v) + '%',
      peakMode: singleGpu ? null : 'all',
      series: gpus.map((g, k) => ({
        label: g.id, cls: gcls[k % 3], dash: gdash[k % 3], area: singleGpu, showPeak: singleGpu,
        vals: rows.map(r => (r.gpu_util || [])[k]), fmt: safeFmt(v => Math.round(v) + '%'),
      })),
    }));
    let obsV = 0;
    for (const r of rows) for (const mb of (r.vram_used_mb || [])) if (mb != null && mb / 1024 > obsV) obsV = mb / 1024;
    const capVram = Math.max(0, ...gpus.map(g => num(g.total_mb) / 1024));
    const vax = vramAxis(capVram || obsV, obsV);
    const vramSeries = gpus.map((g, k) => ({
      label: g.id + ' VRAM', cls: gcls[k % 3], dash: gdash[k % 3], area: singleGpu, showPeak: singleGpu, pkFmt: fmtGB,
      vals: rows.map(r => (r.vram_used_mb || [])[k] == null ? null : r.vram_used_mb[k] / 1024), fmt: gb,
    }));
    if (capVram > 0) {
      vramSeries.push({ label: 'Cap', cls: 'k-cap', dash: '2 3', now: false, vals: rows.map(() => capVram), fmt: gb });
    }
    h += chartHTML(Object.assign({}, base, {
      title: 'GPU memory', ymax: vax.ymax, ystep: vax.ystep, fmt: gb,
      yFmt: (v, st) => fmtAxisNum(v, st),
      peakMode: singleGpu ? null : 'all',
      series: vramSeries,
    }));
  }

  // Balanced bento layout: 5th chart spans 2 cols on 3-col and 2-col grids; 3rd chart (0 GPUs) spans 2 cols on 2-col grid!
  const spanCls = gpus.length ? 'span-2' : 'span-2-md';
  const rqW = (gpus.length && cols >= 2) || (!gpus.length && cols === 2) ? wideW : W;
  h += chartHTML(Object.assign({}, base, {
    title: 'Running & queued', W: rqW, spanCls, intAxis: true, showPeak: false,
    yFmt: v => String(Math.round(v)), series: [
      { label: 'Running', cls: 'k-run', area: true, step: true, vals: rows.map(r => r.running), fmt: safeFmt(v => String(Math.round(v))) },
      { label: 'Queued', cls: 'k-que', step: true, dash: '6 3', vals: rows.map(r => r.queued), fmt: safeFmt(v => String(Math.round(v))) },
    ],
  }));
  return h;
}

function statsHTML() {
  const st = S.stats;
  if (!st) return '<section class="panel"><div class="empty">Loading throughput…</div></section>';
  const ms = st.machines || {};
  const names = Object.keys(ms).filter(n => !S.perfMachine || n === S.perfMachine);
  let t = `<section class="panel"><div class="panel-h"><h2>Throughput &amp; waiting</h2><span class="cnt">last ${esc(fmtDur(st.hours * 3600, true))}</span></div>`;
  if (!names.length) t += '<div class="empty"><strong>No leases in this range</strong>Run something with <code>bouncer run</code> and it will be counted here.</div>';
  else {
    t += '<div class="scroll-x"><table class="t"><thead><tr><th>Machine</th><th class="num">Leases</th><th>Outcomes</th><th class="num">Wait p50</th><th class="num">Wait p90</th><th class="num">Total wait</th><th class="num">Launch p50</th><th class="num">Run p50</th><th class="num">Decl/Peak</th></tr></thead><tbody>';
    for (const n of names) {
      const s = ms[n], tot = Math.max(1, s.total);
      const seg = (k, c, lbl) => s[k] ? `<i class="${c}" style="width:${(s[k] / tot * 100).toFixed(1)}%" title="${esc(lbl)}: ${s[k]}"></i>` : '';
      const outParts = [`${s.done} done`];
      if (s.failed) outParts.push(`${s.failed} fail`);
      if (s.cancelled) outParts.push(`${s.cancelled} cancel`);
      if (s.lost) outParts.push(`${s.lost} lost`);
      t += `<tr><td><b>${esc(n)}</b></td><td class="num">${s.total}</td>
        <td><div class="outcome" role="img" aria-label="${s.done} done, ${s.failed} failed, ${s.cancelled} cancelled, ${s.lost} lost">${seg('done', 'd', 'Done')}${seg('failed', 'f', 'Failed')}${seg('cancelled', 'c', 'Cancelled')}${seg('lost', 'l', 'Lost')}</div>
        <div class="sub nowrap">${outParts.join(' · ')}</div></td>
        <td class="num">${esc(fmtDur(s.wait_p50_s))}</td><td class="num">${esc(fmtDur(s.wait_p90_s))}</td><td class="num">${esc(fmtDur(s.wait_total_min * 60))}</td>
        <td class="num">${esc(fmtDur(s.launch_p50_s))}</td><td class="num">${esc(fmtDur(s.run_p50_s))}</td>
        <td class="num">${s.decl_to_peak_p50 ? s.decl_to_peak_p50.toFixed(1) + '×' : '–'}</td></tr>`;
    }
    t += '</tbody></table></div>';
  }
  t += '</section>';
  const wc = st.wait_causes || {}, keys = Object.keys(wc), sum = keys.reduce((a, k) => a + wc[k], 0) || 1, max = Math.max(1, ...keys.map(k => wc[k]));
  let c = `<section class="panel"><div class="panel-h"><h2>Why jobs waited</h2><span class="cnt">${keys.length ? sum : 0} waits</span></div>`;
  if (!keys.length) c += '<div class="empty"><strong>Nothing has waited</strong>Every lease in this range started immediately.</div>';
  else c += '<div class="bars">' + keys.map(k => {
    const cls = (CAUSE[k] && CAUSE[k][0]) || '';
    return `<div class="hbar"><span>${causeChip(k)}</span><div class="tr"><i class="${cls}" style="width:${(wc[k] / max * 100).toFixed(1)}%"></i></div><span class="v"><b>${wc[k]}</b> · ${Math.round(wc[k] / sum * 100)}%</span></div>`;
  }).join('') + '</div>';
  c += '</section>';
  return `<div class="two">${t}${c}</div>`;
}

function peaksHTML() {
  const p = S.peaks;
  if (!p) return '<section class="panel"><div class="empty">Loading learned peaks…</div></section>';
  const l = p.learned || {};
  const mk = l.by_mk || {}, dmk = l.dur_by_mk || {}, sig = l.by_sig || {}, dsig = l.dur_by_sig || {};
  const keepKey = k => !S.perfMachine || k.split('/')[0] === S.perfMachine;
  const keys = Array.from(new Set([...Object.keys(mk), ...Object.keys(dmk)])).filter(keepKey).sort();
  const maxMkGb = Math.max(1, ...keys.map(k => num(mk[k] && mk[k].gb)));
  const sk = Array.from(new Set([...Object.keys(sig), ...Object.keys(dsig)])).filter(keepKey).sort();
  const maxSigGb = Math.max(1, ...sk.map(k => num(sig[k] && sig[k].gb)));
  const row = (key, a, d, third, maxGb) => {
    const parts = key.split('/');
    const pct = a && maxGb > 0 ? clamp(num(a.gb) / maxGb * 100, 2, 100) : 0;
    const memCell = a
      ? `<div class="learn-mem"><span class="learn-bar" aria-hidden="true"><i style="width:${pct.toFixed(1)}%"></i></span><span class="learn-val"><b>${fmtGB(a.gb)}</b> GB</span></div>`
      : '<span class="dim">–</span>';
    return `<tr><td><b>${esc(parts[0])}</b></td><td><span class="chip kind">${esc(parts[1] || '')}</span></td>${third ? `<td class="id">${esc(parts.slice(2).join('/'))}</td>` : ''}
      <td class="num">${memCell}</td><td class="num dim">${a ? a.n : '–'}</td><td class="num nowrap">${d ? esc(fmtDur(d.min * 60)) : '–'}</td><td class="num dim">${d ? d.n : '–'}</td></tr>`;
  };
  let h = `<section class="panel"><div class="panel-h"><h2>What Bouncer has learned</h2><span class="r">reservation = max(declared, learned peak, measured)</span></div>`;
  if (!keys.length) return h + '<div class="empty"><strong>Nothing learned yet</strong>Peaks and durations are recorded as leases finish.</div></section>';
  h += '<div class="scroll-x"><table class="t learn-table"><colgroup><col style="width:18%"><col style="width:16%"><col style="width:28%"><col style="width:10%"><col style="width:18%"><col style="width:10%"></colgroup><thead><tr><th>Machine</th><th>Kind</th><th class="num">Peak memory</th><th class="num">Mem runs</th><th class="num">Typical duration</th><th class="num">Dur runs</th></tr></thead><tbody>' +
    keys.map(k => row(k, mk[k], dmk[k], false, maxMkGb)).join('') + '</tbody></table></div>';
  if (sk.length) h += `<details class="sig"><summary>By workload signature (${sk.length})</summary><div class="scroll-x"><table class="t learn-table"><thead><tr><th>Machine</th><th>Kind</th><th>Signature</th><th class="num">Peak memory</th><th class="num">Mem runs</th><th class="num">Typical duration</th><th class="num">Dur runs</th></tr></thead><tbody>` +
    sk.map(k => row(k, sig[k], dsig[k], true, maxSigGb)).join('') + '</tbody></table></div></details>';
  return h + '</section>';
}

function renderPerformance() {
  const root = $('#view-performance');
  if (!S.status) return;
  if (!root.querySelector('#perf-body')) {
    root.innerHTML = `<div class="perf-bar" role="group" aria-label="Performance controls">
      <span class="seg">${RANGES.map(([h, l]) => `<label><input type="radio" name="range" value="${h}"${h === S.range ? ' checked' : ''}><span>${l}</span></label>`).join('')}</span>
      <div class="filter-pills" id="perf-mpills"></div>
      <div class="r">
        <span class="chip plain sm" id="perf-note"></span>
        <button type="button" class="btn sm" data-act="refresh-perf">${ICO.refresh}<span>Refresh</span></button>
      </div>
    </div><div id="perf-body" class="stack"></div>`;
  }
  const allNames = Object.keys(S.status.machines || {});
  const mp = $('#perf-mpills');
  if (mp) {
    let mh = `<button type="button" class="pill-btn${!S.perfMachine ? ' active' : ''}" data-act="set-perf-machine" data-ref="">All machines</button>`;
    for (const n of allNames) mh += `<button type="button" class="pill-btn${S.perfMachine === n ? ' active' : ''}" data-act="set-perf-machine" data-ref="${esc(n)}">${esc(n)}</button>`;
    setHTML(mp, mh);
  }
  if (document.querySelector('#perf-body .chart:hover, #perf-body .chart:focus-within, #perf-body .chart.is-synced')) return;

  const by = samplesByMachine();
  const cw = $('#perf-body').clientWidth || Math.min(window.innerWidth - 40, 1400);
  const cols = window.innerWidth >= 1280 ? 3 : window.innerWidth >= 760 ? 2 : 1;
  const W = Math.max(300, Math.floor((cw - (cols - 1) * 12) / cols - 28));
  CHARTS.clear();
  MGROUPS.clear();
  const names = allNames.filter(n => !S.perfMachine || n === S.perfMachine);
  let h = '';
  if (!S.metrics) h += '<div class="empty panel">Loading telemetry…</div>';
  for (const n of names) {
    const rows = by[n] || [];
    const m = S.status.machines[n] || {};
    const dotCls = m.reachable === false ? 'bad' : (m.holds && m.holds.length) ? 'hold' : 'ok';
    h += `<section class="msec"><div class="msec-h"><span class="dot ${dotCls}"></span><h3>${esc(n)}</h3><span class="chip plain sm">${esc(m.os)}</span><span class="chip plain sm">${esc(m.type)}</span></div>` +
      (rows.length ? `<div class="charts">${machineCharts(n, rows, W, cols)}</div>` : '<div class="panel empty"><strong>No samples yet</strong>The broker records one sample per machine every 15 seconds.</div>') + '</section>';
  }
  h += statsHTML() + peaksHTML();
  setHTML($('#perf-body'), h);
  bindCharts($('#perf-body'));
  const note = $('#perf-note');
  if (note) {
    if (S.metrics) {
      note.textContent = `${(S.metrics.samples || []).length} samples · ${S.metrics.interval_s}s step`;
      note.hidden = false;
    } else note.hidden = true;
  }
}

async function loadPerformance() {
  const hrs = S.range;
  try {
    const [m, s, p] = await Promise.all([api('metrics', { query: { hours: hrs } }), api('stats', { query: { hours: hrs } }), api('peaks')]);
    if (hrs !== S.range) return;
    S.metrics = m; S.stats = s; S.peaks = p;
    renderPerformance();
  } catch (e) { if (!e.down && !e.authRequired) toast('Could not load performance data: ' + e.message, true); }
}

/* ================================================================ toasts & dialogs */
function toast(msg, isErr) {
  const wrap = $('#toasts');
  if (!isErr) {
    while (wrap.children.length >= 2) wrap.firstElementChild.remove();
  }
  const t = document.createElement('div');
  t.className = 'toast' + (isErr ? ' err' : '');
  t.textContent = msg;
  if (isErr) t.setAttribute('role', 'alert');
  wrap.appendChild(t);
  setTimeout(() => t.remove(), isErr ? 6500 : 2800);
}

function openDialog({ title, body, submit, danger, onSubmit, cancelLabel = 'Cancel', focusCancel, hideSubmit, onMount }) {
  const dlg = $('#dlg');
  dlg.innerHTML = `<form method="dialog" novalidate><h2 id="dlg-title">${esc(title)}</h2>${body}
    <div class="err-inline" role="alert" hidden></div>
    <div class="btns"><button type="button" class="btn" data-close ${focusCancel ? 'autofocus' : ''}>${esc(cancelLabel)}</button>
    ${hideSubmit ? '' : `<button type="submit" class="btn ${danger ? 'danger solid' : 'primary'}">${esc(submit)}</button>`}</div></form>`;
  const form = $('form', dlg), err = $('.err-inline', dlg), ok = $('button[type=submit]', dlg);
  const opener = document.activeElement;
  $('[data-close]', dlg).addEventListener('click', () => dlg.close());
  dlg.addEventListener('close', () => { if (opener && document.contains(opener)) opener.focus({ preventScroll: true }); }, { once: true });
  if (onMount) onMount(dlg, form);
  if (ok && onSubmit) {
    form.addEventListener('submit', async e => {
      e.preventDefault();
      err.hidden = true;
      ok.disabled = true;
      try { await onSubmit(new FormData(form)); dlg.close(); }
      catch (ex) { err.textContent = ex.message; err.hidden = false; ok.disabled = false; }
    });
  }
  dlg.showModal();
  if (!focusCancel) { const f = $('[autofocus], input, textarea', dlg); if (f) f.focus(); }
}

async function act(route, body, okMsg) {
  const r = await api(route, { method: 'POST', body });
  toast(okMsg);
  refreshStatus(true);
  if (S.drawer) loadDrawer();
  return r;
}
function findLease(ref) {
  const st = S.status || {};
  return [...(st.running || []), ...(st.queue || []), ...(st.recent || [])].find(v => v.id === ref) || (S.drawerLease && S.drawerLease.id === ref ? S.drawerLease : null);
}

function doCancel(ref, stop) {
  const v = findLease(ref) || { id: ref, name: '', machine: '' };
  openDialog({
    title: stop ? `Stop ${v.id} · ${v.name}?` : `Cancel ${v.id} · ${v.name}?`,
    body: `<p class="p">${stop ? `This terminates the job and its entire process tree on <b>${esc(v.machine)}</b>. Unsaved work will be lost.` : 'This removes the lease from the queue. Jobs waiting on it will stop waiting.'}</p>`,
    submit: stop ? 'Stop job' : 'Cancel lease', cancelLabel: stop ? 'Keep running' : 'Keep in queue', danger: true, focusCancel: true,
    onSubmit: () => act('cancel', { ref: v.id, stop: !!stop }, stop ? `Stopped ${v.id}` : `Cancelled ${v.id}`),
  });
}

function doPrio(ref) {
  const v = findLease(ref);
  if (!v) return;
  const presets = [['Low', 20], ['Normal', 50], ['High', 75], ['Urgent', 95]];
  openDialog({
    title: `Priority · ${v.id} ${v.name}`,
    body: `<p class="p">Higher runs first. Currently <b>${esc(v.prio)}</b>${v.eff_prio != null && v.eff_prio !== v.prio ? ` (effective <b>${esc(v.eff_prio)}</b> after wait aging)` : ''}.</p>
      <div class="field"><span>Quick presets</span>
        <div class="preset-chips" id="prio-presets">
          ${presets.map(([lbl, n]) => `<button type="button" class="pchip${v.prio === n ? ' active' : ''}" data-pset="${n}">${lbl} ${n}</button>`).join('')}
          <button type="button" class="pchip" data-pnudge="-10">-10</button>
          <button type="button" class="pchip" data-pnudge="10">+10</button>
        </div>
      </div>
      <label class="field"><span>Numeric priority</span><input type="number" name="prio" id="prio-val" value="${esc(v.prio)}" step="1" required autofocus></label>`,
    submit: 'Set priority',
    onMount: (dlg, form) => {
      const inp = $('#prio-val', form);
      const syncActive = () => {
        const cur = parseInt(inp.value, 10);
        $$('[data-pset]', form).forEach(b => b.classList.toggle('active', +b.dataset.pset === cur));
      };
      form.addEventListener('click', e => {
        const ps = e.target.closest('[data-pset]');
        if (ps) { inp.value = ps.dataset.pset; syncActive(); inp.focus(); return; }
        const pn = e.target.closest('[data-pnudge]');
        if (pn) { inp.value = String((parseInt(inp.value, 10) || 0) + parseInt(pn.dataset.pnudge, 10)); syncActive(); inp.focus(); }
      });
      inp.addEventListener('input', syncActive);
    },
    onSubmit: fd => {
      const p = parseInt(fd.get('prio'), 10);
      if (!isFinite(p)) throw new Error('Enter a whole number.');
      return act('prio', { ref: v.id, prio: p }, `Priority of ${v.id} set to ${p}`);
    },
  });
}

function doHold(machine) {
  const reasons = ['Demo recording', 'Maintenance', 'Gaming / GPU focus', 'Investigating OOM'];
  openDialog({
    title: `Hold ${machine}`,
    body: `<p class="p">No new jobs start on <b>${esc(machine)}</b> until you release the hold. The reason appears in the queue and audit log.</p>
      <div class="field"><span>Quick reasons</span>
        <div class="preset-chips">${reasons.map(r => `<button type="button" class="pchip" data-hreason="${esc(r)}">${esc(r)}</button>`).join('')}</div>
      </div>
      <label class="field"><span>Reason (required)</span><textarea name="reason" id="hold-reason" rows="2" required autofocus placeholder="Why is this machine being held?"></textarea></label>
      <label class="chk"><input type="checkbox" name="pause" checked><span><b>Suspend running jobs too</b><br><span class="dim">Uncheck to let current jobs finish while blocking new starts.</span></span></label>`,
    submit: 'Hold machine',
    onMount: (dlg, form) => {
      const ta = $('#hold-reason', form);
      const syncActive = () => {
        const cur = ta.value.trim();
        $$('[data-hreason]', form).forEach(b => b.classList.toggle('active', b.dataset.hreason === cur));
      };
      form.addEventListener('click', e => {
        const b = e.target.closest('[data-hreason]');
        if (b) { ta.value = b.dataset.hreason; syncActive(); ta.focus(); }
      });
      ta.addEventListener('input', syncActive);
    },
    onSubmit: fd => {
      const reason = String(fd.get('reason') || '').trim();
      if (!reason) throw new Error('Enter a reason so others know when to release it.');
      return act('hold', { machine, reason, pause: fd.get('pause') === 'on' }, `${machine} placed on hold`);
    },
  });
}

function doRelease(machine) {
  const h = ((S.status && S.status.manual_holds) || []).find(x => x.machine === machine);
  openDialog({
    title: `Release hold on ${machine}?`,
    body: `<p class="p">${h ? `Held for: <b>${esc(h.reason)}</b>. ` : ''}Suspended jobs resume and queued work can start immediately.</p>`,
    submit: 'Release hold',
    onSubmit: () => act('release', { machine }, `Released hold on ${machine}`),
  });
}

function openShortcuts() {
  const rows = [
    ['Command palette', '<kbd>⌘</kbd><kbd>K</kbd> or <kbd>Ctrl</kbd><kbd>K</kbd>'],
    ['Open queue', '<kbd>q</kbd>'],
    ['Focus filter search', '<kbd>/</kbd>'],
    ['Overview / Performance / Audit', '<kbd>1</kbd> <kbd>2</kbd> <kbd>3</kbd>'],
    ['Toggle Dark / Light theme', '<kbd>t</kbd>'],
    ['Pause / Resume live updates', '<kbd>p</kbd>'],
    ['Refresh data now', '<kbd>r</kbd>'],
    ['Close drawer or modal', '<kbd>Esc</kbd>'],
    ['Show this cheat sheet', '<kbd>?</kbd>'],
  ];
  openDialog({
    title: 'Keyboard shortcuts',
    body: `<div class="sc-list">${rows.map(([l, k]) => `<div class="sc-row"><span>${l}</span><span class="sc-keys">${k}</span></div>`).join('')}</div>`,
    cancelLabel: 'Done',
    hideSubmit: true,
    focusCancel: true,
  });
}

/* ================================================================ command palette (Cmd/Ctrl+K) */
let cmdkIdx = 0;
let cmdkItems = [];

function buildCmdkItems(q) {
  const needle = (q || '').trim().toLowerCase();
  const out = [];
  const push = (grp, item) => {
    if (needle) {
      const hay = [item.title, item.sub, item.badge, grp].filter(Boolean).join(' ').toLowerCase();
      if (!hay.includes(needle)) return;
    }
    out.push(Object.assign({ grp }, item));
  };

  const st = S.status;
  const pushLeases = capped => {
    if (!st) return;
    const running = st.running || [];
    const queue = st.queue || [];
    const recent = st.recent || [];
    const rList = capped ? running.slice(0, 5) : running;
    const qList = capped ? queue.slice(0, 4) : queue;
    const rGrp = capped && running.length > 5 ? `Running leases (top 5 of ${running.length})` : 'Running leases';
    const qGrp = capped && queue.length > 4 ? `Queued leases (top 4 of ${queue.length})` : 'Queued leases';
    for (const v of rList) {
      push(rGrp, { title: `${v.id} · ${v.name}`, sub: `${v.machine} · ${v.kind}`, badge: v.state, run: () => openLease(v.id) });
    }
    for (const v of qList) {
      push(qGrp, { title: `${v.id} · ${v.name}`, sub: `${v.machine} · ${v.wait_cause || 'queued'}`, badge: 'queued', run: () => openLease(v.id) });
    }
    if (!capped) {
      for (const v of recent) {
        push('Recently finished', { title: `${v.id} · ${v.name}`, sub: `${v.machine} · ${v.kind}`, badge: v.state, run: () => openLease(v.id) });
      }
    }
  };
  const pushNav = () => {
    push('Navigation', { title: 'Go to Overview', sub: 'Machines, running leases, queue', key: '1', run: () => { location.hash = '#overview'; } });
    push('Navigation', { title: 'Open queue', sub: 'Wait reasons and expected starts', key: 'Q', run: showQueue });
    push('Navigation', { title: 'Go to Performance', sub: 'Charts, throughput, learned peaks', key: '2', run: () => { location.hash = '#performance'; } });
    push('Navigation', { title: 'Go to Audit log', sub: 'Broker events and history', key: '3', run: () => { location.hash = '#audit'; } });
    push('Navigation', { title: 'Go to Hook denials', sub: 'Commands intercepted outside bouncer run', run: () => { location.hash = '#audit/denials'; } });
  };
  const pushMachines = () => {
    if (!st || !st.machines) return;
    const manualSet = new Set((st.manual_holds || []).map(h => h.machine));
    for (const name of Object.keys(st.machines)) {
      if (ACTIONS) {
        if (manualSet.has(name)) {
          push('Machines & controls', { title: `Release hold on ${name}`, sub: 'Resume scheduling', run: () => doRelease(name) });
        } else {
          push('Machines & controls', { title: `Hold ${name}…`, sub: 'Pause new starts on this machine', run: () => doHold(name) });
        }
      }
      push('Machines & controls', {
        title: `Filter Overview to ${name}`, sub: 'Show only this machine in tables', run: () => {
          S.ovMachine = name;
          if (S.view !== 'overview') location.hash = '#overview';
          else renderOverview();
        },
      });
    }
  };
  const pushPrefs = () => {
    const dark = effectiveTheme() === 'dark';
    push('Preferences', { title: `Switch to ${dark ? 'Light' : 'Dark'} theme`, sub: 'Saved in browser storage', key: 't', run: toggleTheme });
    push('Preferences', { title: S.paused ? 'Resume live stream' : 'Pause live stream', sub: 'Freeze live updates while inspecting', key: 'p', run: togglePause });
    push('Preferences', { title: 'Force refresh now', sub: 'Fetch latest telemetry immediately', key: 'r', run: () => { refreshStatus(true); if (S.view === 'performance') loadPerformance(); } });
    push('Preferences', { title: 'Keyboard shortcuts', sub: 'View all hotkeys', key: '?', run: openShortcuts });
  };

  if (needle) {
    // Searching: prioritize ALL matching leases (running + queued + recent) uncapped
    pushLeases(false);
    pushNav();
    pushMachines();
    pushPrefs();
  } else {
    // Empty query: keep Navigation & Preferences immediately visible alongside top leases
    pushNav();
    pushPrefs();
    pushLeases(true);
    pushMachines();
  }
  return out;
}

function renderCmdkList() {
  const list = $('#cmdk-list');
  if (!list) return;
  if (!cmdkItems.length) {
    list.innerHTML = '<div class="cmdk-empty">No matching leases or actions.</div>';
    return;
  }
  cmdkIdx = clamp(cmdkIdx, 0, cmdkItems.length - 1);
  let h = '', lastGrp = '';
  cmdkItems.forEach((it, i) => {
    if (it.grp !== lastGrp) { lastGrp = it.grp; h += `<div class="cmdk-grp">${esc(it.grp)}</div>`; }
    h += `<button type="button" class="cmdk-item${i === cmdkIdx ? ' active' : ''}" data-cidx="${i}" role="option" aria-selected="${i === cmdkIdx}">
      <span class="ci-main"><span class="ci-title">${esc(it.title)}</span><span class="ci-sub">${esc(it.sub || '')}</span></span>
      <span class="ci-r">${it.badge ? stateChip(it.badge, true) : ''}${it.key ? `<kbd>${esc(it.key)}</kbd>` : ''}</span>
    </button>`;
  });
  list.innerHTML = h;
  const activeEl = list.querySelector('.cmdk-item.active');
  if (activeEl) activeEl.scrollIntoView({ block: 'nearest' });
}

function openCmdk() {
  if (S.locked) return;
  const dlg = $('#cmdk');
  if (dlg.open) { dlg.close(); return; }
  dlg.innerHTML = `<div class="cmdk-in">
    <div class="cmdk-head">${ICO.search}<input type="search" id="cmdk-q" aria-label="Search jobs and actions" placeholder="Jump to a lease, switch views, hold a machine…" autocomplete="off" spellcheck="false"><kbd>Esc</kbd></div>
    <div class="cmdk-list" id="cmdk-list" role="listbox"></div>
    <div class="cmdk-foot"><span><kbd>↑</kbd> <kbd>↓</kbd> navigate · <kbd>↵</kbd> select</span><span>Bouncer v${esc(VERSION)}</span></div>
  </div>`;
  const inp = $('#cmdk-q', dlg);
  cmdkIdx = 0;
  cmdkItems = buildCmdkItems('');
  renderCmdkList();

  const runSelected = idx => {
    const it = cmdkItems[idx];
    dlg.close();
    if (it && it.run) it.run();
  };
  inp.addEventListener('input', () => {
    cmdkIdx = 0;
    cmdkItems = buildCmdkItems(inp.value);
    renderCmdkList();
  });
  inp.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { cmdkIdx = (cmdkIdx + 1) % Math.max(1, cmdkItems.length); renderCmdkList(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { cmdkIdx = (cmdkIdx - 1 + Math.max(1, cmdkItems.length)) % Math.max(1, cmdkItems.length); renderCmdkList(); e.preventDefault(); }
    else if (e.key === 'Enter' && cmdkItems.length) { runSelected(cmdkIdx); e.preventDefault(); }
  });
  $('#cmdk-list', dlg).addEventListener('click', e => {
    const b = e.target.closest('[data-cidx]');
    if (b) runSelected(+b.dataset.cidx);
  });
  $('#cmdk-list', dlg).addEventListener('pointermove', e => {
    const b = e.target.closest('[data-cidx]');
    if (b && +b.dataset.cidx !== cmdkIdx) { cmdkIdx = +b.dataset.cidx; renderCmdkList(); }
  });
  dlg.onclick = e => { if (e.target === dlg) dlg.close(); };
  dlg.showModal();
  inp.focus();
}

/* ================================================================ DevTools slide-over lease drawer */
let drawerTimer = null;
const ACTIVE = new Set(['queued', 'granted', 'running', 'paused_suspended', 'paused_stopped', 'stopping']);

function openLease(ref) {
  if (!ref || S.locked) return;
  hideFloatTip();
  if (!S.drawer) S.drawerOpener = document.activeElement;
  S.drawer = ref;
  S.drawerLease = null;
  S.drawerData = null;
  S.logUI = { open: false, q: '', follow: true, wrap: true };
  history.replaceState(null, '', routeHash());
  $('#drawer-backdrop').hidden = false;
  $('#drawer').hidden = false;
  $('#drawer-body')._h = null;
  setHTML($('#drawer-body'), `<div class="dr-h"><div class="row"><span class="id-pill">${esc(ref)}</span><div class="x-grp"><button type="button" class="btn sm" data-act="close-drawer">${ICO.close}<span>Close</span></button></div></div><h2 id="drawer-title">Loading lease…</h2></div><div class="dr-b"><p class="dim">Fetching details and log tail…</p></div>`);
  $('#drawer').focus({ preventScroll: true });
  loadDrawer(true);
  clearInterval(drawerTimer);
  drawerTimer = setInterval(() => {
    if (S.drawer && !S.paused && (!S.drawerLease || ACTIVE.has(S.drawerLease.state))) loadDrawer(false);
  }, 2000);
}

function closeDrawer() {
  if (!S.drawer) return;
  S.drawer = null;
  clearInterval(drawerTimer);
  $('#drawer').hidden = true;
  $('#drawer-backdrop').hidden = true;
  $('#drawer-body')._h = null;
  history.replaceState(null, '', routeHash());
  const trigger = S.drawerOpener;
  const key = trigger?.dataset?.fk;
  const o = document.contains(trigger) ? trigger : key && document.querySelector(`[data-fk="${CSS.escape(key)}"]`);
  if (o && document.contains(o)) o.focus({ preventScroll: true }); else $('#main').focus({ preventScroll: true });
}

async function loadDrawer(first) {
  const ref = S.drawer;
  if (!ref) return;
  try {
    const d = await api('lease', { query: { ref, n: 50, log: 250 } });
    if (S.drawer !== ref) return;
    S.drawerData = d; S.drawerLease = d.lease;
    renderDrawer(first);
  } catch (e) {
    if (S.drawer !== ref) return;
    if (e.down || e.authRequired) return;
    setHTML($('#drawer-body'), `<div class="dr-h"><div class="row"><h2 id="drawer-title">${esc(ref)}</h2><div class="x-grp"><button type="button" class="btn sm" data-act="close-drawer" data-fk="close">${ICO.close}<span>Close</span></button></div></div></div><div class="dr-b"><p class="note-bad">${esc(e.message)}</p><p class="dim">The lease may be older than the broker's history.</p></div>`);
    clearInterval(drawerTimer);
  }
}

function fact(k, v) { return v == null || v === '' ? '' : `<div class="fact-item"><dt>${esc(k)}</dt><dd>${v}</dd></div>`; }
function launchText(l) {
  if (!l) return '';
  if (l.cmd) return l.cmd.map(a => /[\s"'\\$`]/.test(a) ? JSON.stringify(a) : a).join(' ');
  return l.script || [l.type, l.worktree, l.model].filter(Boolean).join(' ');
}

function highlightMatch(line, needle) {
  if (!needle) return esc(line);
  const lo = line.toLowerCase(), q = needle.toLowerCase();
  let out = '', pos = 0, hit;
  while ((hit = lo.indexOf(q, pos)) !== -1) {
    out += esc(line.slice(pos, hit)) + '<mark>' + esc(line.slice(hit, hit + q.length)) + '</mark>';
    pos = hit + q.length;
  }
  return out + esc(line.slice(pos));
}

function renderDrawerLogs() {
  const d = S.drawerData;
  const view = $('#dr-log-view'), cnt = $('#dr-log-cnt');
  if (!d || !view) return;
  const lines = d.log_tail || [];
  const q = S.logUI.q.trim();
  const prevScroll = view.scrollTop;
  const atBottom = S.logUI.follow || (view.scrollTop + view.clientHeight >= view.scrollHeight - 16);

  const matched = [];
  for (let i = 0; i < lines.length; i++) {
    if (!q || lines[i].toLowerCase().includes(q.toLowerCase())) matched.push([i + 1, lines[i]]);
  }
  if (cnt) cnt.textContent = q ? `${matched.length} / ${lines.length} matches` : `${lines.length} lines`;
  view.classList.toggle('nowrap', !S.logUI.wrap);
  view.innerHTML = matched.length
    ? matched.map(([n, ln]) => `<div class="log-ln"><span class="ln-n">${n}</span><span class="ln-t">${highlightMatch(ln, q)}</span></div>`).join('')
    : `<div class="log-ln"><span class="ln-n">–</span><span class="ln-t" style="color:var(--term-dim)">${q ? 'No log lines match "' + esc(q) + '"' : 'Nothing logged yet.'}</span></div>`;
  view.scrollTop = (S.logUI.follow && atBottom) ? view.scrollHeight : prevScroll;

  const fb = $('#dr-log-follow'), wb = $('#dr-log-wrap');
  if (fb) {
    fb.classList.toggle('on', S.logUI.follow);
    fb.setAttribute('aria-pressed', S.logUI.follow);
  }
  if (wb) {
    wb.classList.toggle('on', S.logUI.wrap);
    wb.setAttribute('aria-pressed', S.logUI.wrap);
  }
}

function renderDrawer(first) {
  const { lease: v, history: hist, log_tail: log } = S.drawerData;
  const r = v.res || {};
  const dur = v.started_at ? (v.ended_at || nowS()) - v.started_at : null;
  const est = num(v.est_min) * 60;
  const overrun = est && dur != null && dur > est;
  const reserve = num(r.mem_gb);
  const memPct = reserve > 0 ? clamp(num(v.measured_gb) / reserve * 100, 0, 100) : 0;
  const durPct = est > 0 && dur != null ? clamp(dur / est * 100, 0, 100) : 0;
  const gpuTxt = r.gpu ? `${esc(v.gpu_assigned || r.gpu)}${r.vram_gb ? ' · ' + fmtGB(r.vram_gb) + ' GB' : ''}` : '';
  const cliCmd = `bouncer show ${v.id} --log 100`;

  const waiting = v.state === 'queued' && !log?.length;
  const hasLog = !waiting && log != null;
  const showLog = hasLog && S.logUI.open;
  const live = hasLog && ACTIVE.has(v.state) && !S.paused && !S.down;

  // Preserve scroll & log search focus across 2s live refreshes
  const prevDrScroll = ($('#drawer-body .dr-b') || {}).scrollTop || 0;
  const prevLogScroll = ($('#dr-log-view') || {}).scrollTop || 0;
  const searchFocused = document.activeElement && document.activeElement.id === 'dr-log-search';
  const selStart = searchFocused ? document.activeElement.selectionStart : null;
  const selEnd = searchFocused ? document.activeElement.selectionEnd : null;

  let h = `<div class="dr-h">
    <div class="row">
      ${stateChip(v.state)}
      <button type="button" class="copy-id-btn" data-fk="copy-id" data-act="copy-text" data-copy="${esc(v.id)}" data-label="Copied lease ID ${esc(v.id)}" title="Click to copy lease ID">${esc(v.id)} ${ICO.copy}</button>
      <div class="x-grp">
        <button type="button" class="btn sm" data-fk="copy-cli-drawer" data-act="copy-text" data-copy="${esc(cliCmd)}" data-label="Copied CLI command" title="${esc(cliCmd)}">${ICO.copy}<span>CLI</span></button>
        <button type="button" class="btn sm" data-act="close-drawer" data-fk="close">${ICO.close}<span>Close</span></button>
      </div>
    </div>
    <h2 id="drawer-title">${esc(v.name)}</h2>
    <div class="sub"><span>${esc(v.machine)}</span><span class="chip kind">${esc(v.kind)}</span><span>${esc(ownerName(v.owner))}</span>${v.t3_thread ? `<span class="chip t3">T3 ${esc(shortId(v.t3_thread))}</span>` : ''}</div>
    ${hasLog ? `<div class="job-views drawer-views" role="group" aria-label="Job information">
      ${btn('view-details', v.id, 'Details', 'ghost', `aria-pressed="${!showLog}"`)}
      ${btn('view-log', v.id, `${live ? '<i class="dot ok"></i> Live log' : 'Job log'}`, 'ghost', `aria-pressed="${showLog}"`)}
    </div>` : ''}
  </div><div class="dr-b"${showLog ? ' hidden' : ''}>`;

  // Visual Summary Strip (3 metric cards)
  const resSummary = [
    r.cpu ? `${v.cpu_alloc != null ? v.cpu_alloc : r.cpu} CPU` : '',
    gpuTxt,
    (r.slots || []).length ? `slot ${r.slots.join(',')}` : '',
    r.claude ? 'claude lane' : r.codex ? 'codex lane' : '',
  ].filter(Boolean).join(' · ') || 'CPU/Mem only';

  h += `<div class="dr-summary">
    <div class="dr-stat">
      <span class="k">Memory</span>
      <span class="v">${v.measured_gb != null ? fmtGB(v.measured_gb) : '–'} <span class="dim" style="font-size:12px;font-weight:500">/ ${fmtGB(reserve)} GB</span></span>
      <div class="bar thin"><i class="a" style="width:100%"></i><i class="b" style="width:${memPct.toFixed(1)}%"></i></div>
      <span class="s">Peak ${v.peak_gb ? fmtGB(v.peak_gb) + ' GB' : '–'}</span>
    </div>
    <div class="dr-stat">
      <span class="k">${v.state === 'queued' ? 'Waiting' : v.ended_at ? 'Duration' : 'Elapsed'}</span>
      <span class="v">${v.state === 'queued' ? sinceSpan(v.queued_at) : (dur != null ? (v.ended_at ? esc(fmtDur(dur)) : sinceSpan(v.started_at)) : '–')}</span>
      <div class="bar thin ${overrun ? 'over' : ''}"><i class="b accent" style="width:${durPct.toFixed(1)}%"></i></div>
      <span class="s">${v.state === 'queued' ? (v.eta ? 'ETA ' + esc(fmtClock(v.eta)) : 'ETA unknown') : (est ? 'Est ~' + esc(fmtDur(est, true)) : 'No estimate')}</span>
    </div>
    <div class="dr-stat">
      <span class="k">Placement</span>
      <span class="v">${esc(v.machine)}</span>
      <span class="s">${esc(resSummary)}</span>
      <span class="s">Prio <b>${esc(v.prio)}</b>${v.eff_prio != null && v.eff_prio !== v.prio ? ` (eff ${esc(v.eff_prio)})` : ''}</span>
    </div>
  </div>`;

  if (v.wait_reason && v.state === 'queued') {
    h += `<div class="m-callout hold"><span class="m-callout-ico">${ICO.hold}</span><div class="m-callout-body">
      <div class="m-callout-hd"><strong>Why it waits</strong>${causeChip(v.wait_cause)}</div>
      <div class="m-callout-txt">${esc(v.wait_reason)}</div>
      <div class="m-callout-txt dim" style="margin-top:4px">${v.eta ? 'Expected start ' + esc(fmtClock(v.eta)) + ' (in ' + esc(fmtDur(v.eta - nowS(), true)) + ')' : 'Start time not yet estimated.'}</div>
    </div></div>`;
  }
  if (v.reason && v.state !== 'queued') {
    h += `<div class="m-callout hold"><span class="m-callout-ico">${ICO.hold}</span><div class="m-callout-body">
      <div class="m-callout-hd"><strong>Status note</strong></div>
      <div class="m-callout-txt">${esc(v.reason)}</div>
    </div></div>`;
  }

  if (v.launch) {
    const ltxt = launchText(v.launch);
    h += `<div><h3>Launch command</h3><div class="cmd-box">
      <div class="cmd-box-h"><span>${esc(v.launch.type || 'cmd')}</span><button type="button" class="btn sm" data-act="copy-text" data-copy="${esc(ltxt)}" data-label="Copied launch command">${ICO.copy}<span>Copy</span></button></div>
      <pre>${esc(ltxt)}</pre>
      ${v.launch.cwd ? `<div class="cwd">cwd: ${esc(v.launch.cwd)}</div>` : ''}
    </div></div>`;
  }

  h += `<div><h3>Details</h3><dl class="facts">
    ${fact('Owner', v.owner ? `<span class="mono">${esc(v.owner)}</span>` : '')}
    ${fact('Submitted via', esc(v.actor))}
    ${fact('CPU', r.cpu ? esc(v.cpu_alloc != null ? v.cpu_alloc + ' of ' + r.cpu + ' (min ' + (r.cpu_min || 0) + ')' : r.cpu) : '')}
    ${fact('GPU', gpuTxt)}
    ${fact('Slots', (r.slots || []).map(esc).join(', '))}
    ${fact('Worktree', r.worktree ? `<span class="mono">${esc(r.worktree)}</span>` : '')}
    ${fact('Model lane', r.claude ? 'claude' : r.codex ? 'codex' : '')}
    ${fact('Waits for', (v.after || []).map(refLink).join(' '))}
    ${fact('Queued', v.queued_at ? esc(fmtDT(v.queued_at)) : '')}
    ${fact('Started', v.started_at ? esc(fmtDT(v.started_at)) : '')}
    ${fact('Ended', v.ended_at ? esc(fmtDT(v.ended_at)) : '')}
    ${fact('Waited', v.waited_s != null ? esc(fmtDur(v.waited_s)) : '')}
    ${fact('Exit code', v.exit_code != null ? esc(v.exit_code) : '')}
    ${fact('Not before', v.not_before ? esc(fmtDT(v.not_before)) : '')}
    ${fact('Gives up at', v.give_up_at ? esc(fmtDT(v.give_up_at)) : '')}
    ${fact('Retries', v.retry_count || v.retries_left ? `${v.retry_count} done, ${v.retries_left} left` : '')}
    ${fact('Signature', v.sig ? `<span class="mono">${esc(v.sig)}</span>` : '')}
  </dl></div>`;

  // Visual vertical timeline
  h += `<div><h3>Timeline</h3>${(hist || []).length
    ? '<div class="timeline">' + hist.map(e => {
        const cls = EV_CLASS[e.kind] || '';
        return `<div class="tl-row"><span class="tl-dot ${cls}"></span><span class="tl-ts">${esc(fmtClockS(e.ts))}</span><span>${eventChip(e.kind)}</span><span class="ev-msg">${esc(e.msg)}${e.actor ? ` <span class="dim">· ${esc(e.actor)}</span>` : ''}</span></div>`;
      }).join('') + '</div>'
    : '<p class="dim">No events recorded.</p>'}</div>`;

  if (!hasLog) {
    const message = waiting ? 'Log output is available after the job starts.' :
      v.log ? 'The log could not be read.' : 'No saved log. Foreground jobs stream directly to the terminal.';
    h += `<div><h3>Job log</h3><p class="dim">${message}</p></div>`;
  }
  h += '</div>';
  if (showLog) {
    h += `<div class="log-box">
      <div class="log-bar">
        <input type="search" id="dr-log-search" aria-label="Search logs" placeholder="Search logs…" value="${esc(S.logUI.q)}" autocomplete="off">
        <span class="lcnt" id="dr-log-cnt">${log.length} lines</span>
        <button type="button" class="lbtn${S.logUI.follow ? ' on' : ''}" data-fk="log-follow" id="dr-log-follow">Follow</button>
        <button type="button" class="lbtn${S.logUI.wrap ? ' on' : ''}" data-fk="log-wrap" id="dr-log-wrap">Wrap</button>
        <button type="button" class="lbtn" data-fk="log-copy" id="dr-log-copy">Copy</button>
      </div>
      <div class="log-view${S.logUI.wrap ? '' : ' nowrap'}" data-fk="log-view" id="dr-log-view" tabindex="0" aria-label="Log output"></div>
    </div>`;
  }
  if (ACTIONS && ACTIVE.has(v.state)) {
    h += `<div class="dr-f">${v.state === 'queued' ? btn('cancel', v.id, 'Cancel lease', 'danger') : btn('stop', v.id, 'Stop job', 'danger')}${btn('prio', v.id, 'Change priority')}</div>`;
  }

  setHTML($('#drawer-body'), h);
  const drBody = $('#drawer-body .dr-b');
  if (drBody && !first) drBody.scrollTop = prevDrScroll;
  if (showLog) {
    const ls = $('#dr-log-search');
    if (ls) {
      ls.oninput = () => { S.logUI.q = ls.value; renderDrawerLogs(); };
      if (searchFocused) {
        ls.focus({ preventScroll: true });
        if (selStart != null && selEnd != null) ls.setSelectionRange(selStart, selEnd);
      }
    }
    const fb = $('#dr-log-follow');
    if (fb) fb.onclick = () => { S.logUI.follow = !S.logUI.follow; renderDrawerLogs(); };
    const wb = $('#dr-log-wrap');
    if (wb) wb.onclick = () => { S.logUI.wrap = !S.logUI.wrap; renderDrawerLogs(); };
    const cb = $('#dr-log-copy');
    if (cb) cb.onclick = () => copyText((S.drawerData.log_tail || []).join('\n'), 'Copied log tail');
    renderDrawerLogs();
    const lv = $('#dr-log-view');
    if (lv && !first && !S.logUI.follow) lv.scrollTop = prevLogScroll;
    if (lv) lv.onscroll = () => {
      if (lv.scrollHeight - lv.clientHeight - lv.scrollTop > 16 && S.logUI.follow) {
        S.logUI.follow = false;
        fb.classList.remove('on');
        fb.setAttribute('aria-pressed', 'false');
      }
    };
  }
  if (first) {
    const dr = $('#drawer');
    if (dr) dr.focus({ preventScroll: true });
  }
}

/* ================================================================ audit log (newest-first, deduped, race-free) */
const EVENT_KINDS = ['submit', 'grant', 'start', 'done', 'fail', 'cancel', 'stop', 'expire', 'lost', 'pause', 'resume', 'hold', 'release', 'prio', 'retry', 'node', 'error', 'config', 'notify'];
const EV_CLASS = { done: 'ok', start: 'ok', grant: 'ok', resume: 'ok', fail: 'bad', error: 'bad', lost: 'bad', cancel: 'warn', stop: 'warn', expire: 'warn', retry: 'warn', pause: 'hold', hold: 'hold', release: 'hold', prio: 'info', submit: 'info', node: '', config: '', notify: '' };
const eventChip = k => `<span class="chip cause sm ${EV_CLASS[k] || ''}">${esc(k)}</span>`;
const AUDIT_PRESETS = {
  all:    { label: 'All events', fn: () => true },
  errors: { label: 'Errors & failures', fn: e => e.kind === 'fail' || e.kind === 'error' || e.kind === 'lost' },
  holds:  { label: 'Holds & pauses', fn: e => e.kind === 'hold' || e.kind === 'release' || e.kind === 'pause' || e.kind === 'resume' },
  user:   { label: 'User actions', fn: e => e.actor === 'web' || e.kind === 'cancel' || e.kind === 'stop' || e.kind === 'prio' || e.kind === 'hold' || e.kind === 'release' },
};
let auditTimer = null;

function mergeEvents(existing, incoming, reset) {
  const byId = new Map();
  if (!reset) {
    for (const e of existing) if (e && e.id != null) byId.set(e.id, e);
  }
  for (const e of (incoming || [])) if (e && e.id != null) byId.set(e.id, e);
  return Array.from(byId.values()).sort((a, b) => (b.id - a.id) || (num(b.ts) - num(a.ts)));
}

function renderAudit() {
  const root = $('#view-audit');
  if (!S.status) return;
  if (!root.querySelector('#aud-list')) {
    const f = S.audit.filters;
    root.innerHTML = `<nav class="subtabs" aria-label="Audit views">
        <a href="#audit" data-sub=""><span>Events</span><span class="tbadge ok" id="aud-tab-cnt" hidden></span></a>
        <a href="#audit/denials" data-sub="denials"><span>Hook denials</span><span class="tbadge warn" id="den-tab-cnt" hidden></span></a>
      </nav>
      <section class="panel" id="aud-events">
        <div class="preset-row">
          <div class="preset-pills" id="aud-presets"></div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="dim" id="aud-count" role="status" style="font-size:12px"></span>
            <button type="button" class="btn sm" data-act="export-events">${ICO.download}<span>Export JSON</span></button>
          </div>
        </div>
        <form class="filters" id="aud-filters" role="search" aria-label="Filter events">
          <label class="field"><span>Machine</span><select name="machine" id="f-machine"></select></label>
          <label class="field"><span>Event</span><select name="kind"><option value="">Any</option>${EVENT_KINDS.map(k => `<option>${k}</option>`).join('')}</select></label>
          <label class="field"><span>Lease</span><input type="text" name="lease" size="9" placeholder="L0042" value="${esc(f.lease)}" autocomplete="off"></label>
          <label class="field"><span>Actor</span><input type="text" name="actor" size="10" placeholder="web, cli, mcp…" value="${esc(f.actor)}" autocomplete="off"></label>
          <label class="field" style="flex:1 1 200px"><span>Contains</span><input type="search" name="q" placeholder="Search event messages…" value="${esc(f.q)}" autocomplete="off" style="width:100%"></label>
          <button type="button" class="btn ghost" id="f-clear" disabled>Clear</button>
        </form>
        <div id="aud-list"></div>
      </section>
      <section class="panel" id="aud-denials" hidden><div id="den-list"></div></section>`;
    $('#aud-filters').addEventListener('input', onFilterInput);
    $('#aud-filters').addEventListener('submit', e => e.preventDefault());
    $('#f-clear').addEventListener('click', () => {
      $('#aud-filters').reset();
      S.audit.preset = 'all';
      S.audit.filters = { machine: '', lease: '', kind: '', actor: '', q: '' };
      renderAuditPresets();
      syncAuditClearBtn();
      loadEvents(true);
    });
    new IntersectionObserver(es => {
      if (es.some(x => x.isIntersecting) && S.audit.next && !S.audit.loading) loadEvents(false);
    }, { rootMargin: '200px' }).observe(Object.assign(root.appendChild(document.createElement('div')), { id: 'aud-sentinel' }));
  }
  const names = Object.keys(S.status.machines || {});
  const sel = $('#f-machine');
  const opts = '<option value="">Any</option>' + names.map(n => `<option>${esc(n)}</option>`).join('');
  if (sel._o !== opts) { const cur = sel.value; sel.innerHTML = opts; sel.value = cur || S.audit.filters.machine; sel._o = opts; }
  $$('.subtabs a', root).forEach(a => { if (a.dataset.sub === S.sub) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
  $('#aud-events').hidden = S.sub === 'denials';
  $('#aud-denials').hidden = S.sub !== 'denials';
  if (S.denials != null) {
    const denTabCnt = $('#den-tab-cnt');
    if (denTabCnt) { denTabCnt.textContent = S.denials.length; denTabCnt.hidden = !S.denials.length; }
  }
  renderAuditPresets();
  syncAuditClearBtn();
  if (S.sub === 'denials') renderDenials(); else renderEvents();
}

function hasActiveAuditFilters() {
  const f = S.audit.filters;
  return S.audit.preset !== 'all' || !!(f.machine || f.kind || f.lease || f.actor || f.q);
}
function syncAuditClearBtn() {
  const b = $('#f-clear');
  if (!b) return;
  const active = hasActiveAuditFilters();
  b.disabled = !active;
  b.classList.toggle('is-active', active);
}

function renderAuditPresets() {
  const el = $('#aud-presets');
  if (!el) return;
  setHTML(el, Object.keys(AUDIT_PRESETS).map(k =>
    `<button type="button" class="pill-btn${S.audit.preset === k ? ' active' : ''}" data-act="audit-preset" data-ref="${k}">${esc(AUDIT_PRESETS[k].label)}</button>`
  ).join(''));
}

function onFilterInput(e) {
  const f = $('#aud-filters');
  S.audit.filters = { machine: f.machine.value, kind: f.kind.value, lease: f.lease.value.trim(), actor: f.actor.value.trim(), q: f.q.value.trim() };
  syncAuditClearBtn();
  clearTimeout(auditTimer);
  auditTimer = setTimeout(() => loadEvents(true), e.target.tagName === 'SELECT' ? 0 : 250);
}

function visibleAuditEvents() {
  const pred = (AUDIT_PRESETS[S.audit.preset] || AUDIT_PRESETS.all).fn;
  return S.audit.events.filter(pred);
}

function renderEvents() {
  if (!$('#aud-list')) return;
  const a = S.audit;
  const rows = visibleAuditEvents();
  const cnt = $('#aud-count');
  if (cnt) {
    if (!a.loaded) cnt.textContent = '';
    else if (a.preset !== 'all') cnt.textContent = `${rows.length} ${rows.length === 1 ? 'match' : 'matches'} in latest ${a.events.length} loaded`;
    else cnt.textContent = `${rows.length}${a.next ? '+' : ''} events`;
  }
  const tabCnt = $('#aud-tab-cnt');
  if (tabCnt && a.loaded) { tabCnt.textContent = a.events.length + (a.next ? '+' : ''); tabCnt.hidden = false; }
  if (!a.loaded) { setHTML($('#aud-list'), '<div class="empty">Loading events…</div>'); return; }
  if (!rows.length) {
    if (a.next) {
      setHTML($('#aud-list'), `<div class="empty"><strong>0 matches in latest ${a.events.length} loaded</strong>Older history may contain matching events.<div style="margin-top:10px">${btn('older', 'x', a.loading ? 'Loading…' : 'Load older events', '', a.loading ? 'disabled' : '')}</div></div>`);
    } else {
      setHTML($('#aud-list'), '<div class="empty"><strong>No events match</strong>Clear a filter or switch preset.</div>');
    }
    return;
  }
  let h = '<div class="scroll-x"><table class="t"><thead><tr><th>Time</th><th>Event</th><th>Machine</th><th>Lease</th><th>Actor</th><th>Message</th></tr></thead><tbody>', day = '';
  for (const e of rows) {
    const dk = dayKey(e.ts);
    if (dk !== day) { day = dk; h += `<tr class="ev-day"><td colspan="6">${esc(fmtDay(e.ts))}</td></tr>`; }
    h += `<tr><td class="nowrap mono">${esc(fmtClockS(e.ts))}</td><td>${eventChip(e.kind)}</td><td class="nowrap">${esc(e.machine || '')}</td><td>${e.lease ? refLink(e.lease) : '<span class="dim">–</span>'}</td><td class="nowrap dim">${esc(e.actor || '')}</td><td class="ev-msg">${esc(e.msg)}</td></tr>`;
  }
  h += '</tbody></table></div>';
  h += a.next ? `<div class="more">${btn('older', 'x', a.loading ? 'Loading…' : 'Load older events')}</div>` : '<div class="more dim">End of recorded log.</div>';
  setHTML($('#aud-list'), h);
}

async function loadEvents(reset) {
  const a = S.audit;
  if (a.loading && !reset) return;
  const myGen = reset ? (a.gen = (a.gen || 0) + 1) : a.gen;
  const prevBefore = reset ? null : a.next;
  a.loading = true;
  try {
    const q = Object.assign({ n: 100 }, a.filters);
    if (!reset && a.next) q.before = a.next;
    const d = await api('events', { query: q });
    if (myGen !== a.gen) return;
    const page = Array.isArray(d.events) ? d.events : [];
    a.events = mergeEvents(a.events, page, reset);
    if (d.next_before != null && page.length > 0) {
      const oldest = Math.min(...page.map(e => e.id));
      const cand = Math.min(d.next_before, oldest);
      a.next = (prevBefore != null && cand >= prevBefore) ? null : cand;
    } else {
      a.next = null;
    }
    a.loaded = true;
  } catch (e) { if (!e.down && !e.authRequired) toast('Could not load events: ' + e.message, true); }
  a.loading = false;
  if (S.view === 'audit') renderEvents();
}

async function refreshEventsHead() {
  const a = S.audit;
  if (!a.loaded || a.loading || S.view !== 'audit' || S.sub === 'denials') return;
  const myGen = a.gen;
  try {
    const d = await api('events', { query: Object.assign({ n: 100 }, a.filters) });
    if (myGen !== a.gen) return;
    const beforeLen = a.events.length;
    const prevTop = beforeLen ? a.events[0].id : 0;
    const merged = mergeEvents(a.events, d.events || [], false);
    if (merged.length !== beforeLen || (merged.length && merged[0].id !== prevTop)) {
      a.events = merged;
      if (S.view === 'audit' && S.sub !== 'denials') renderEvents();
    }
  } catch (e) { /* live loop handles errors */ }
}

function exportAuditJSON() {
  const rows = visibleAuditEvents();
  const blob = new Blob([JSON.stringify(rows, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `bouncer-events-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.json`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  toast(`Exported ${rows.length} events`);
}

function drawDenials() {
  const el = $('#den-list');
  if (!el) return;
  if (S.denials == null) { setHTML(el, '<div class="empty">Loading hook denials…</div>'); return; }
  const all = S.denials;
  const tabCnt = $('#den-tab-cnt');
  if (tabCnt) { tabCnt.textContent = all.length; tabCnt.hidden = !all.length; }
  if (!all.length) {
    setHTML(el, '<div class="empty"><strong>No commands have been turned away</strong>When an agent runs a heavy command outside <code>bouncer run</code>, the hook refuses it and logs it here.</div>');
    return;
  }

  // Rule breakdown counts
  const ruleCounts = {};
  for (const d of all) ruleCounts[d.rule || 'unknown'] = (ruleCounts[d.rule || 'unknown'] || 0) + 1;
  const rules = Object.entries(ruleCounts).sort((a, b) => b[1] - a[1]);

  if (!el.querySelector('#den-table-wrap')) {
    el.innerHTML = `<div class="den-bar">
        <div style="display:flex;align-items:center;gap:9px"><h2>Commands intercepted by hook</h2><span class="cnt" id="den-cnt"></span></div>
        <div class="search-box" style="min-width:min(260px,100%);flex:0 1 300px">
          <span class="s-ico">${ICO.search}</span>
          <input type="search" id="den-search" placeholder="Search commands, rules, directories…" value="${esc(S.denialQuery)}" autocomplete="off">
          <button type="button" class="s-clear" id="den-search-clear" hidden aria-label="Clear search">&times;</button>
        </div>
      </div>
      <div class="rule-pills" id="den-rules"></div>
      <div id="den-table-wrap"></div>`;
    const inp = $('#den-search', el);
    inp.addEventListener('input', () => { S.denialQuery = inp.value; drawDenials(); });
    $('#den-search-clear', el).addEventListener('click', () => {
      S.denialQuery = '';
      inp.value = '';
      drawDenials();
      inp.focus();
    });
  }
  const denClr = $('#den-search-clear', el);
  if (denClr) denClr.hidden = !S.denialQuery;

  setHTML($('#den-rules', el), `<button type="button" class="pill-btn${!S.denialRule ? ' active' : ''}" data-act="den-rule" data-ref="">All rules<span class="pcnt">${all.length}</span></button>` +
    rules.map(([r, c]) => `<button type="button" class="pill-btn${S.denialRule === r ? ' active' : ''}" data-act="den-rule" data-ref="${esc(r)}"><code>${esc(r)}</code><span class="pcnt">${c}</span></button>`).join(''));

  const q = S.denialQuery.trim().toLowerCase();
  const rows = all.filter(d => (!S.denialRule || (d.rule || 'unknown') === S.denialRule) &&
    (!q || [d.cmd, d.rule, d.cwd, d.session].filter(Boolean).join(' ').toLowerCase().includes(q)));
  const cnt = $('#den-cnt', el);
  if (cnt) cnt.textContent = (S.denialRule || q) ? `${rows.length}/${all.length}` : String(all.length);

  setHTML($('#den-table-wrap', el), rows.length
    ? '<div class="scroll-x"><table class="t"><thead><tr><th>Time</th><th>Command</th><th>Rule</th><th>Directory</th><th>Session</th><th class="num act-col">Copy</th></tr></thead><tbody>' +
      rows.map(d => `<tr><td class="nowrap mono">${esc(fmtDT(d.ts))}</td><td class="cmd">${esc(d.cmd)}</td><td><span class="chip kind">${esc(d.rule)}</span></td><td class="cmd dim">${esc(d.cwd)}</td><td class="id">${esc(d.session)}</td><td class="act"><button type="button" class="btn sm icon-only" data-act="copy-text" data-copy="${esc(d.cmd)}" data-label="Copied command" title="Copy command">${ICO.copy}</button></td></tr>`).join('') + '</tbody></table></div>'
    : '<div class="empty"><strong>No matching hook denials</strong>Try clearing the rule or text filter.</div>');
}

async function prefetchDenials() {
  if (S._denLoading) return;
  S._denLoading = true;
  try {
    S.denials = (await api('denials', { query: { n: 200 } })).denials || [];
    const tabCnt = $('#den-tab-cnt');
    if (tabCnt) { tabCnt.textContent = S.denials.length; tabCnt.hidden = !S.denials.length; }
    if (S.view === 'audit' && S.sub === 'denials') drawDenials();
  } catch (e) { /* quiet prefetch */ }
  S._denLoading = false;
}

async function renderDenials() {
  drawDenials();
  if (S._denLoading) return;
  S._denLoading = true;
  try { S.denials = (await api('denials', { query: { n: 200 } })).denials || []; drawDenials(); }
  catch (e) { if (!e.down && !e.authRequired) toast('Could not load denials: ' + e.message, true); }
  S._denLoading = false;
}

/* ================================================================ routing */
function routeHash() {
  let h = '#' + S.view + (S.sub ? '/' + S.sub : '');
  if (S.drawer) h += '?lease=' + encodeURIComponent(S.drawer);
  return h;
}
function parseHash() {
  const m = /^#([a-z]*)(?:\/([a-z]*))?(?:\?lease=(.+))?$/.exec(location.hash || '');
  const view = m && ['overview', 'performance', 'audit'].includes(m[1]) ? m[1] : 'overview';
  return { view, sub: view === 'audit' && m && m[2] === 'denials' ? 'denials' : '', lease: m && m[3] ? decodeURIComponent(m[3]) : null };
}
function route() {
  if (S.locked) return;
  const r = parseHash();
  const changed = r.view !== S.view || r.sub !== S.sub;
  S.view = r.view; S.sub = r.sub;
  $$('#tabs a').forEach(a => { if (a.dataset.view === S.view) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
  $$('.view').forEach(v => { v.hidden = v.id !== 'view-' + S.view; });
  const titles = { overview: 'Overview', performance: 'Performance', audit: 'Audit log' };
  document.title = titles[S.view] + ' · Bouncer';
  if (changed) { window.scrollTo(0, 0); onViewEnter(); }
  if (r.lease && r.lease !== S.drawer) openLease(r.lease);
  else if (!r.lease && S.drawer) closeDrawer();
  renderView();
}
function onViewEnter() {
  if (S.view === 'performance') loadPerformance();
  if (S.view === 'audit') {
    if (S.sub !== 'denials' && !S.audit.loaded) loadEvents(true);
    if (S.denials == null) prefetchDenials();
  }
}
function renderView() {
  if (S.locked) return;
  renderTop(); renderBanner();
  if (S.view === 'overview') renderOverview();
  else if (S.view === 'performance') renderPerformance();
  else renderAudit();
}

function toggleTheme() {
  const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
  applyTheme(next);
  try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
  renderTop();
  toast(`${next === 'dark' ? 'Dark' : 'Light'} theme`);
}

function togglePause() {
  S.paused = !S.paused;
  if (!S.paused) {
    if (S.pendingStatus) {
      S.status = S.pendingStatus;
      S.pendingStatus = null;
      S.fetchedAt = Date.now();
    }
    renderView();
    refreshStatus(true).catch(() => {});
    toast('Live stream resumed');
  } else {
    renderTop();
    toast('Live stream paused — press p to resume');
  }
}

/* ================================================================ live updates */
let statusSeq = 0, lastApplied = 0;
async function refreshStatus(force) {
  if (S.locked) return null;
  const seq = ++statusSeq;
  try {
    const st = await api('status');
    if (seq < lastApplied) return st;
    lastApplied = seq;
    if (S.paused && !force && S.status) {
      S.pendingStatus = st;
      return st;
    }
    const verChanged = !S.status || st.ver !== S.status.ver;
    S.status = st; S.fetchedAt = Date.now();
    if (S.down) { S.down = null; toast('Reconnected to bouncerd'); }
    renderView();
    if (verChanged) {
      refreshEventsHead();
      if (S.view === 'audit' && S.sub === 'denials') renderDenials();
    }
    return st;
  } catch (e) {
    if (e.authRequired) return null;
    S.down = e;
    renderView();
    throw e;
  }
}

async function liveLoop() {
  let ctrl = null;
  document.addEventListener('visibilitychange', () => { if (document.hidden && ctrl) ctrl.abort(); });
  for (;;) {
    if (S.locked) return;
    if (document.hidden) { await new Promise(r => document.addEventListener('visibilitychange', r, { once: true })); }
    const t0 = Date.now();
    try {
      const st = await refreshStatus(false);
      if (!st || S.locked) return;
      if (S.longPoll) {
        ctrl = new AbortController();
        try { await api('wait', { query: { ver: st.ver, timeout: 25 }, signal: ctrl.signal }); }
        catch (e) {
          if (e.name === 'AbortError') continue;
          if (e.authRequired) return;
          if (e.down) throw e;
          S.longPoll = false;
        }
      } else await sleep(2000);
    } catch (e) {
      if (e.authRequired || S.locked) return;
      await sleep(e.down ? 2500 : 4000);
    }
    const spent = Date.now() - t0;
    if (spent < 400) await sleep(400 - spent);
  }
}

function tick() {
  if (S.locked || S.paused) return;
  const n = nowS();
  $$('[data-since]').forEach(e => { e.textContent = fmtDur(n - +e.dataset.since); });
  $$('[data-ago]').forEach(e => { const d = fmtDur(n - +e.dataset.ago, true); e.textContent = e.hasAttribute('data-bare') ? d : d + ' ago'; });
  $$('[data-until]').forEach(e => { const d = +e.dataset.until - n; e.textContent = d <= 5 ? 'any moment' : 'in ' + fmtDur(d, true); });
  if (S.status) renderTop();
}

/* ================================================================ global event wiring */
document.addEventListener('click', e => {
  const actEl = e.target.closest('[data-act]');
  if (actEl) {
    const ref = actEl.dataset.ref;
    switch (actEl.dataset.act) {
      case 'view-log':
      case 'view-details':
        S.logUI.open = actEl.dataset.act === 'view-log';
        renderDrawer(false);
        if (S.logUI.open) $('#dr-log-search')?.focus({ preventScroll: true });
        return;
      case 'inspect':
      case 'open': openLease(ref); return;
      case 'close-drawer': closeDrawer(); return;
      case 'stop': doCancel(ref, true); return;
      case 'cancel': doCancel(ref, false); return;
      case 'prio': doPrio(ref); return;
      case 'hold': doHold(ref); return;
      case 'release': doRelease(ref); return;
      case 'older': loadEvents(false); return;
      case 'toggle-theme': toggleTheme(); return;
      case 'toggle-pause': togglePause(); return;
      case 'cmdk': openCmdk(); return;
      case 'shortcuts': openShortcuts(); return;
      case 'copy-cli': copyText(`bouncer show ${ref} --log 100`, `Copied CLI for ${ref}`); return;
      case 'copy-text': copyText(actEl.dataset.copy || '', actEl.dataset.label || 'Copied'); return;
      case 'toggle-fleet':
        S.fleetHidden = !S.fleetHidden;
        renderMachines();
        return;
      case 'machine-details':
        S.expanded = S.expanded === ref ? null : ref;
        renderMachines();
        return;
      case 'show-queue': showQueue(); return;
      case 'job-view':
        S.jobView = ref;
        renderOverviewTables();
        return;
      case 'clear-filters':
        S.ovMachine = S.ovQuery = $('#ov-search').value = '';
        renderOverview();
        $('#ov-search').focus();
        return;
      case 'filter-machine':
        S.ovMachine = S.ovMachine === ref ? '' : ref;
        renderOverview();
        return;
      case 'set-ov-machine':
        S.ovMachine = ref || '';
        renderOverview();
        return;
      case 'set-perf-machine':
        S.perfMachine = ref || '';
        if ($('#perf-body')) $('#perf-body')._h = null;
        renderPerformance();
        return;
      case 'refresh-perf':
        loadPerformance();
        toast('Refreshed performance telemetry');
        return;
      case 'audit-preset':
        S.audit.preset = ref || 'all';
        renderAuditPresets();
        syncAuditClearBtn();
        renderEvents();
        return;
      case 'export-events':
        exportAuditJSON();
        return;
      case 'den-rule':
        S.denialRule = ref || '';
        drawDenials();
        return;
    }
  }
  // Whole clickable table row (ignore nested buttons/links/inputs)
  if (!e.target.closest('button, a, input, select, textarea, .no-row-open')) {
    const row = e.target.closest('tr[data-lease-row]');
    if (row && !window.getSelection()?.toString()) { $('.lease-link', row)?.focus({ preventScroll: true }); openLease(row.dataset.leaseRow); return; }
  }
  if (e.target && e.target.id === 'drawer-backdrop') closeDrawer();
});

// Backdrop click to close #dlg (matching #cmdk)
$('#dlg').addEventListener('click', e => { if (e.target === $('#dlg')) $('#dlg').close(); });

// Bi-directional cross-highlighting & anchored below-ledger tooltip (zero pointermove jitter)
document.addEventListener('pointerover', e => {
  const leaseEl = e.target.closest('[data-lease-id]');
  if (leaseEl) setHighlightLease(leaseEl.dataset.leaseId);
  const tipEl = e.target.closest('[data-tip-title]');
  if (tipEl) showFloatTip(tipEl);
});
document.addEventListener('pointerout', e => {
  const leaseEl = e.target.closest('[data-lease-id]');
  if (leaseEl && (!e.relatedTarget || !leaseEl.contains(e.relatedTarget))) {
    const next = e.relatedTarget && e.relatedTarget.closest ? e.relatedTarget.closest('[data-lease-id]') : null;
    if (!next || next.dataset.leaseId !== leaseEl.dataset.leaseId) setHighlightLease(null);
  }
  const tipEl = e.target.closest('[data-tip-title]');
  if (tipEl && (!e.relatedTarget || !tipEl.contains(e.relatedTarget))) {
    const nextTip = e.relatedTarget && e.relatedTarget.closest ? e.relatedTarget.closest('[data-tip-title]') : null;
    if (!nextTip) hideFloatTip();
  }
});
document.addEventListener('focusin', e => {
  const dlgOpen = ($('#dlg') && $('#dlg').open) || ($('#cmdk') && $('#cmdk').open);
  if (S.drawer && !dlgOpen) {
    const dr = $('#drawer');
    if (dr && !dr.hidden && !dr.contains(e.target)) {
      dr.focus({ preventScroll: true });
      return;
    }
  }
  const tipEl = e.target && e.target.closest ? e.target.closest('.ledger .sg[data-tip-title]') : null;
  if (tipEl) showFloatTip(tipEl);
});
document.addEventListener('focusout', e => {
  const tipEl = e.target && e.target.closest ? e.target.closest('.ledger .sg[data-tip-title]') : null;
  if (tipEl && (!e.relatedTarget || !tipEl.contains(e.relatedTarget))) hideFloatTip();
});
window.addEventListener('scroll', hideFloatTip, { passive: true, capture: true });

// Keyboard accessibility: drawer focus trap, interactive ledger segments & global shortcuts
document.addEventListener('keydown', e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    openCmdk();
    return;
  }
  const dlgOpen = ($('#dlg') && $('#dlg').open) || ($('#cmdk') && $('#cmdk').open);
  if (e.key === 'Tab' && S.drawer && !dlgOpen) {
    const dr = $('#drawer');
    if (dr && !dr.hidden) {
      const focusables = $$('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])', dr)
        .filter(el => el.offsetParent !== null && !el.closest('[hidden]'));
      if (!focusables.length) {
        e.preventDefault();
        dr.focus({ preventScroll: true });
        return;
      }
      const firstEl = focusables[0], lastEl = focusables[focusables.length - 1];
      const cur = document.activeElement;
      if (!dr.contains(cur) || cur === dr) {
        e.preventDefault();
        (e.shiftKey ? lastEl : firstEl).focus();
        return;
      }
      if (e.shiftKey && cur === firstEl) {
        e.preventDefault();
        lastEl.focus();
        return;
      }
      if (!e.shiftKey && cur === lastEl) {
        e.preventDefault();
        firstEl.focus();
        return;
      }
    }
  }
  if (e.key === 'Enter' || e.key === ' ') {
    const seg = document.activeElement && document.activeElement.closest('.ledger .sg[data-act="open"]');
    if (seg) { e.preventDefault(); openLease(seg.dataset.ref); return; }
  }
  if (e.key === 'Escape' && S.drawer && !dlgOpen) { closeDrawer(); return; }
  if (S.locked || dlgOpen || S.drawer) return;

  const tag = (document.activeElement && document.activeElement.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (document.activeElement && document.activeElement.isContentEditable)) return;
  if (e.metaKey || e.ctrlKey || e.altKey) return;

  if (e.key === 'q') { showQueue(); }
  else if (e.key === '/') {
    e.preventDefault();
    if (S.view === 'overview' && $('#ov-search')) $('#ov-search').focus();
    else if (S.view === 'audit' && S.sub === 'denials' && $('#den-search')) $('#den-search').focus();
    else if (S.view === 'audit' && $('#aud-filters input[name="q"]')) $('#aud-filters input[name="q"]').focus();
    else openCmdk();
  } else if (e.key === '1') { location.hash = '#overview'; }
  else if (e.key === '2') { location.hash = '#performance'; }
  else if (e.key === '3') { location.hash = '#audit'; }
  else if (e.key === 't') { toggleTheme(); }
  else if (e.key === 'p') { togglePause(); }
  else if (e.key === 'r') { refreshStatus(true); if (S.view === 'performance') loadPerformance(); toast('Refreshed'); }
  else if (e.key === '?') { e.preventDefault(); openShortcuts(); }
});

document.addEventListener('change', e => {
  if (e.target.name === 'range') {
    S.range = +e.target.value;
    S.metrics = null; S.stats = null;
    renderPerformance();
    loadPerformance();
  }
});

let resizeT = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeT);
  resizeT = setTimeout(() => {
    if (S.view === 'performance' && $('#perf-body')) {
      $('#perf-body')._h = null;
      renderPerformance();
    }
  }, 150);
});
window.addEventListener('hashchange', route);

(function init() {
  if (S.locked) {
    renderUnlock();
    return;
  }
  route();
  setInterval(tick, 1000);
  setInterval(() => { if (S.view === 'performance' && !document.hidden && !S.paused && !S.locked) loadPerformance(); }, 20000);
  setInterval(() => { if (!document.hidden && !S.paused && !S.locked && S.status && Date.now() - S.fetchedAt > 5000 && !S.down) refreshStatus(false).catch(() => {}); }, 5000);
  liveLoop();
})();
