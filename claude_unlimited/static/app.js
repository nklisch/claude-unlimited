'use strict';

// ============================================================================
// Claude Unlimited Dashboard
// Single state store, coordinated non-overlapping refresh scheduler,
// monotonic request sequencing, and surgical DOM patching.
// ============================================================================

const $ = (id) => document.getElementById(id);

const TAG_COLORS = [
  '#43C6FF', '#35D07F', '#FFB020', '#C97BFF', '#FF5FA6',
  '#2FD9C4', '#FF5C5C', '#FFD93D', '#6C8EFF', '#5C5C63',
];
const SERIES_COLORS = [
  '#43C6FF', '#FF5FA6', '#35D07F', '#FFB020',
  '#C97BFF', '#2FD9C4', '#FF5C5C', '#5C5C63',
];
const STATS_SERIES = [
  'var(--codex)', 'var(--accent)', 'var(--warn)',
  'var(--bad)', 'var(--good)', 'var(--chip-off)',
];

// ---- Consolidated application state ----
const store = {
  // Server snapshots (kept across transient poll blips; never blanked on error)
  status: null,
  profiles: [],
  profilesLoaded: false,
  projects: [],
  projectsLoaded: false,
  summary: null,
  stats: null,
  statsRangeLoaded: null,
  activityPreview: [],
  activityPreviewLoaded: false,
  activity: [],
  activityLoaded: false,
  settings: null,
  context1mPreview: null,
  service: null,
  process: null,
  update: null,
  placeholderToken: null,
  modelMap: null,

  // Connection & session
  connectionOk: true,
  restartExpected: false,
  csrfToken: document.querySelector('meta[name=csrf-token]')?.content || '',
  csrfRecoveryStarted: false,
  lastPresencePing: 0,

  // Navigation & view state
  view: 'overview',
  settingsGroup: 'general',
  usageRange: localStorage.getItem('cu-usage-range') || '1w',
  statsRange: '1m',
  profileSearch: '',
  profileStatusFilter: 'all',
  profileSort: 'priority',
  activityFilter: null,
  expandedActivityKeys: new Set(),

  // UI & modal state
  strings: {},
  dragActive: false,
  openDetailProfileId: null,
  pendingLimitReset: null,
  limitResetInFlight: false,
  confirmCallback: null,
  addType: 'oauth',
  addAuthMode: 'api_key',
  addCodexAuthMode: 'chatgpt_subscription',
  addTagColor: null,
  detailTagColor: null,
  importBundleText: null,
  parityRows: [],
  parityMeta: { defaults: [], claude_selectable: [], claude_efforts: [] },
  parityUnmapped: [],
  selectableModels: [],
  reasoningEfforts: [],
  codexMappingHtml: null,
};

// Feature detection: deployed venv ships model_lanes + take-over-fable;
// repo main branch uses leave_on_fable_limit / fable_limit_all_profiles.
function isModelLanesMode() {
  if (store.status && Array.isArray(store.status.model_lanes)) return true;
  return !$('fableLimitAllToggle');
}

// ---- Formatting & escaping helpers ----

function esc(s) {
  return (s ?? '').toString().replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function t(key) {
  return store.strings[key] || key;
}

function formatDuration(totalSeconds) {
  const s = Math.max(0, Math.round(totalSeconds));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

function formatPastRelative(isoString) {
  const then = new Date(isoString).getTime();
  const diffSeconds = Math.max(0, (Date.now() - then) / 1000);
  if (diffSeconds < 60) return t('activity.moments_ago');
  const minutes = Math.floor(diffSeconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  const weeks = Math.floor(days / 7);
  if (weeks < 5) return `${weeks}w ago`;
  const months = Math.floor(days / 30);
  if (months < 12) return `${months}mo ago`;
  return `${Math.floor(days / 365)}y ago`;
}

function formatFutureRelative(isoString) {
  if (!isoString) return null;
  const target = new Date(isoString).getTime();
  const diffSeconds = (target - Date.now()) / 1000;
  if (diffSeconds <= 0) return '< 1m';
  return formatDuration(diffSeconds);
}

function formatTokenCount(n) {
  const v = Number(n) || 0;
  if (v >= 1_000_000_000_000) return `${(v / 1_000_000_000_000).toFixed(1)}T`;
  if (v >= 1_000_000_000) return `${(v / 1_000_000_000).toFixed(1)}B`;
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(Math.round(v));
}

function formatInt(n) {
  return (Number(n) || 0).toLocaleString();
}

function formatBytes(n) {
  if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
}

function formatCredits(balance) {
  return `$${balance.toFixed(2)}`;
}

function statsMoney(n) {
  if (n === null || n === undefined) return '—';
  const v = Number(n);
  if (!Number.isFinite(v)) return '—';
  if (v > 0 && v < 1) return `$${v.toFixed(3)}`;
  return `$${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function statsAxisMoney(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return '';
  if (v === 0) return '$0';
  if (v >= 1_000_000) return `$${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) {
    const k = v / 1_000;
    return `$${k >= 10 || Number.isInteger(k) ? Math.round(k) : k.toFixed(1)}k`;
  }
  if (v >= 10) return `$${Math.round(v)}`;
  return `$${v.toFixed(2)}`;
}

function humanizeToken(raw) {
  if (!raw) return '';
  const cleaned = String(raw).replace(/[_-]+/g, ' ').trim();
  return cleaned ? cleaned.charAt(0).toUpperCase() + cleaned.slice(1) : '';
}

function kindLabel(kind) {
  const names = { oauth: 'Claude', codex: 'Codex', api: 'API', other: 'Other' };
  return names[kind] || (kind ? kind.charAt(0).toUpperCase() + kind.slice(1) : '');
}

// ---- Surgical DOM patching (zero churn when unchanged, no fade-retriggers) ----

const _renderedHtml = new WeakMap();

function setText(el, text) {
  if (!el) return false;
  const next = String(text ?? '');
  if (el.textContent === next) return false;
  el.textContent = next;
  return true;
}

function _morphAttributes(existing, next) {
  for (const attr of Array.from(existing.attributes)) {
    if (!next.hasAttribute(attr.name)) existing.removeAttribute(attr.name);
  }
  for (const attr of Array.from(next.attributes)) {
    if (existing.getAttribute(attr.name) !== attr.value) existing.setAttribute(attr.name, attr.value);
  }
}

function _isBlankText(node) {
  return node.nodeType === 3 && !node.nodeValue.trim();
}

function _isKeyed(node) {
  return node.nodeType !== 1 || node.hasAttribute('data-id');
}

function _morphNode(existing, next) {
  if (existing.nodeType !== next.nodeType || existing.nodeName !== next.nodeName) {
    existing.replaceWith(next);
    return;
  }
  if (existing.nodeType === 3 || existing.nodeType === 8) {
    if (existing.nodeValue !== next.nodeValue) existing.nodeValue = next.nodeValue;
    return;
  }
  if (existing.nodeType !== 1) return;
  _morphAttributes(existing, next);
  _morphChildren(existing, Array.from(next.childNodes));
}

function _morphChildren(container, nextChildren) {
  for (const n of Array.from(container.childNodes)) {
    if (_isBlankText(n)) container.removeChild(n);
  }
  nextChildren = nextChildren.filter((n) => !_isBlankText(n));

  const existingChildren = Array.from(container.childNodes);
  const keyed = nextChildren.length > 0
    && nextChildren.every(_isKeyed)
    && existingChildren.every(_isKeyed)
    && (nextChildren.some((n) => n.nodeType === 1) || existingChildren.some((n) => n.nodeType === 1));

  if (!keyed) {
    const max = Math.max(existingChildren.length, nextChildren.length);
    for (let i = 0; i < max; i++) {
      const ec = existingChildren[i];
      const nc = nextChildren[i];
      if (!nc) { ec.remove(); continue; }
      if (!ec) { container.appendChild(nc); continue; }
      _morphNode(ec, nc);
    }
    return;
  }

  const existingByKey = new Map();
  for (const n of existingChildren) {
    if (n.nodeType === 1) existingByKey.set(n.getAttribute('data-id'), n);
  }

  let cursor = container.firstChild;
  const seen = new Set();
  for (const nc of nextChildren) {
    const key = nc.nodeType === 1 ? nc.getAttribute('data-id') : null;
    const matched = key !== null ? existingByKey.get(key) : null;
    if (matched) {
      seen.add(key);
      _morphNode(matched, nc);
      if (matched !== cursor) container.insertBefore(matched, cursor);
      cursor = matched.nextSibling;
    } else {
      container.insertBefore(nc, cursor);
    }
  }
  for (const [key, node] of existingByKey) {
    if (!seen.has(key)) node.remove();
  }
}

function patchHtml(el, html) {
  if (!el) return false;
  if (_renderedHtml.get(el) === html) return false;
  const isFirst = !_renderedHtml.has(el);
  _renderedHtml.set(el, html);

  const tpl = document.createElement('template');
  tpl.innerHTML = html;

  if (isFirst) {
    el.replaceChildren(tpl.content);
  } else {
    _morphChildren(el, Array.from(tpl.content.childNodes));
  }
  applyA11ySemantics(el);
  applyInputLabels(el);
  return true;
}

// ---- Accessibility (targeted, zero global MutationObserver thrash) ----

const INTERACTIVE_SELECTOR = [
  '.rail-item', '.btn', '.seg-btn', '.toggle', '.mini-chart-opt', '.mini-metric-opt',
  '.copy-btn', '.kebab-btn', '.set-nav-item', '.toast-close', '.filter-chip',
  '.select-input', '.rail-lang', '.rail-widget', '.type-card', '.check-row',
  '.stepper-btn', '.close-btn', '.advanced-toggle', '.banner-btn',
].join(',');

const LABELLABLE_SELECTOR = 'input:not([type=hidden]), select, textarea';
let _a11yIdSeq = 0;

function applyA11ySemantics(root) {
  const scope = root && root.nodeType === 1 ? root : document;
  const nodes = [];
  if (scope.matches && scope.matches(INTERACTIVE_SELECTOR)) nodes.push(scope);
  if (scope.querySelectorAll) nodes.push(...scope.querySelectorAll(INTERACTIVE_SELECTOR));
  for (const el of nodes) {
    const isSwitch = el.classList.contains('toggle');
    if (isSwitch) {
      el.setAttribute('aria-checked', el.classList.contains('off') ? 'false' : 'true');
    }
    if (el.tagName === 'BUTTON' || el.tagName === 'A') continue;
    if (!el.hasAttribute('role')) el.setAttribute('role', isSwitch ? 'switch' : 'button');
    if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '0');
  }
}

function applyInputLabels(root) {
  const scope = root && root.nodeType === 1 ? root : document;
  const nodes = [];
  if (scope.matches && scope.matches(LABELLABLE_SELECTOR)) nodes.push(scope);
  if (scope.querySelectorAll) nodes.push(...scope.querySelectorAll(LABELLABLE_SELECTOR));
  for (const el of nodes) {
    if (el.hasAttribute('aria-label') || el.hasAttribute('aria-labelledby')) continue;
    if (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) continue;
    const label = el.closest('.field-group, .field-row, .input-row')?.querySelector('.field-label, .field-title');
    if (label) {
      if (!label.id) label.id = `lbl-${++_a11yIdSeq}`;
      el.setAttribute('aria-labelledby', label.id);
      continue;
    }
    const fallback = el.getAttribute('placeholder') || el.getAttribute('title');
    if (fallback) el.setAttribute('aria-label', fallback);
  }
}

function setToggleState(el, on) {
  if (!el) return;
  el.classList.toggle('off', !on);
  el.dataset.on = on ? '1' : '';
  el.setAttribute('aria-checked', on ? 'true' : 'false');
}

function toggleSwitchEl(el) {
  if (!el) return false;
  const next = el.classList.contains('off');
  setToggleState(el, next);
  return next;
}

// ---- Modal stack & dialog focus management ----

const _dismissibleModals = [];
const _modalOpeners = new WeakMap();

function labelModal(modal) {
  if (!modal || modal.hasAttribute('role')) return;
  modal.setAttribute('role', 'dialog');
  modal.setAttribute('aria-modal', 'true');
  const title = modal.querySelector('.modal-title');
  if (title) {
    if (!title.id) title.id = `modal-title-${++_a11yIdSeq}`;
    modal.setAttribute('aria-labelledby', title.id);
  }
  if (!modal.hasAttribute('tabindex')) modal.setAttribute('tabindex', '-1');
}

function focusIntoModal(modal) {
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const fields = modal.querySelectorAll(
      'textarea:not([disabled]), input:not([disabled]):not([type=checkbox]):not([type=radio])'
      + ':not([type=file]):not([type=hidden]):not([type=button]):not([type=submit])');
    const field = [...fields].find((el) => el.getClientRects().length > 0);
    const target = field || modal;
    try { target.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
  }));
}

function openModalScrim(scrim) {
  if (!scrim) return;
  const wasOpen = scrim.classList.contains('open');
  const modal = scrim.querySelector('.modal');
  if (modal) labelModal(modal);
  if (!wasOpen) _modalOpeners.set(scrim, document.activeElement);
  scrim.classList.add('open');
  if (modal && !wasOpen) focusIntoModal(modal);
}

function closeModalScrim(scrim) {
  if (!scrim || !scrim.classList.contains('open')) return;
  scrim.classList.remove('open');
  const opener = _modalOpeners.get(scrim);
  _modalOpeners.delete(scrim);
  if (opener && document.contains(opener)) {
    try { opener.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
  }
}

function anyModalOpen() {
  return Boolean(document.querySelector('.modal-scrim.open'));
}

function wireScrimClickOutside(scrimEl, closeFn) {
  if (!scrimEl) return;
  let downOnScrim = false;
  scrimEl.addEventListener('mousedown', (e) => { downOnScrim = e.target === scrimEl; });
  scrimEl.addEventListener('click', (e) => {
    if (downOnScrim && e.target === scrimEl) closeFn();
    downOnScrim = false;
  });
  _dismissibleModals.push({ scrimEl, closeFn });
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (document.querySelector('.menu-pop')) { closeKebabMenu(); return; }
    if (document.querySelector('.select-pop')) { closeAllSelectPops(); return; }
    for (let i = _dismissibleModals.length - 1; i >= 0; i--) {
      const { scrimEl, closeFn } = _dismissibleModals[i];
      if (scrimEl.classList.contains('open')) {
        closeFn();
        e.stopPropagation();
        return;
      }
    }
    return;
  }
  if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
  const el = e.target instanceof Element ? e.target.closest(INTERACTIVE_SELECTOR) : null;
  if (!el || el.tagName === 'BUTTON' || el.tagName === 'A') return;
  if (el.getAttribute('aria-disabled') === 'true') return;
  e.preventDefault();
  el.click();
});

// ---- API client (CSRF, AbortSignal, single GET retry on truncated JSON) ----

function isAbortError(err) {
  return Boolean(err && (err.name === 'AbortError' || err.code === 'aborted'));
}

async function api(path, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  const headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  if (method !== 'GET') headers['X-CSRF-Token'] = store.csrfToken;
  const attempts = method === 'GET' ? 2 : 1;
  const timeoutMs = opts.timeoutMs || 20000;

  for (let attempt = 1; attempt <= attempts; attempt++) {
    const localController = new AbortController();
    const onOuterAbort = () => localController.abort();
    if (opts.signal) {
      if (opts.signal.aborted) {
        const ab = new Error('aborted');
        ab.name = 'AbortError';
        throw ab;
      }
      opts.signal.addEventListener('abort', onOuterAbort, { once: true });
    }
    const timer = setTimeout(() => localController.abort(), timeoutMs);
    let res;
    try {
      res = await fetch(path, {
        method,
        headers,
        body: opts.body,
        cache: 'no-store',
        signal: localController.signal,
      });
    } catch (cause) {
      clearTimeout(timer);
      if (opts.signal) opts.signal.removeEventListener('abort', onOuterAbort);
      throw cause;
    }
    clearTimeout(timer);
    if (opts.signal) opts.signal.removeEventListener('abort', onOuterAbort);

    let body;
    try {
      body = await res.json();
    } catch (cause) {
      if (!(cause instanceof SyntaxError || cause instanceof TypeError)) throw cause;
      console.warn('Dashboard response could not be decoded', {
        endpoint: path.split('?')[0], method, status: res.status,
        attempt, attempts, error: cause.name,
      });
      if (attempt < attempts) {
        await new Promise((resolve) => setTimeout(resolve, 250));
        continue;
      }
      const err = new Error(store.strings['api.invalid_json_response']
        || 'The dashboard received an incomplete or invalid response. Please refresh.');
      err.code = 'invalid_json_response';
      throw err;
    }
    if (!res.ok) {
      if (body.error === 'csrf') {
        if (!store.csrfRecoveryStarted) {
          store.csrfRecoveryStarted = true;
          showToast('info', t('toast.session_refreshing'), t('toast.session_refreshing_sub'));
          setTimeout(() => window.location.reload(), 1200);
        }
        throw new Error(t('toast.session_refreshing'));
      }
      const err = new Error(body.message || body.error || 'request failed');
      err.code = body.error;
      throw err;
    }
    markConnectionOk();
    return body;
  }
}

// ---- Connection health & coordinated resource scheduler ----

function updateConnectionBanner() {
  const banner = $('connectionBanner');
  if (!banner) return;
  if (store.connectionOk && !store.restartExpected) {
    banner.style.display = 'none';
    return;
  }
  banner.style.display = '';
  const text = banner.querySelector('.banner-text');
  const sub = $('connectionBannerSub');
  if (text) setText(text, store.restartExpected ? t('banner.restarting') : t('banner.connection_lost'));
  if (sub) {
    setText(sub, store.restartExpected
      ? t('banner.restarting_sub')
      : `${window.location.host} isn't responding — showing the last known state`);
  }
}

function markConnectionOk() {
  if (!store.connectionOk) {
    store.connectionOk = true;
    store.restartExpected = false;
    updateConnectionBanner();
  }
}

function markConnectionLost() {
  if (store.connectionOk) {
    store.connectionOk = false;
    updateConnectionBanner();
  }
}

function expectRestart(on) {
  store.restartExpected = on;
  updateConnectionBanner();
  scheduler.kick(on ? 500 : 100);
}

async function _healthOk() {
  try {
    return (await fetch('/health', { cache: 'no-store' })).ok;
  } catch (_) {
    return false;
  }
}

async function checkConnection() {
  try {
    const res = await fetch('/health', { cache: 'no-store' });
    if (!res.ok) throw new Error('unhealthy');
    const wasDown = !store.connectionOk || store.restartExpected;
    store.connectionOk = true;
    store.restartExpected = false;
    updateConnectionBanner();
    if (wasDown) {
      await fetchResource('status', { force: true });
      invalidateViewResources(store.view);
      scheduler.kick(100);
    }
    return true;
  } catch (_) {
    markConnectionLost();
    return false;
  }
}

async function reloadWhenRestarted() {
  expectRestart(true);
  const started = Date.now();
  while (Date.now() - started < 20000) {
    await new Promise((r) => setTimeout(r, 200));
    if (!(await _healthOk())) break;
  }
  while (Date.now() - started < 90000) {
    if (await _healthOk()) break;
    await new Promise((r) => setTimeout(r, 300));
  }
  window.location.reload();
}

// Each polled resource tracks its own in-flight promise, AbortController,
// monotonic sequence number, and completion timestamp so requests NEVER stack
// and stale responses NEVER overwrite newer state.
const RESOURCES = {
  status:          { intervalMs: 3000,  timeoutMs: 10000, heavy: false },
  profiles:        { intervalMs: 6000,  timeoutMs: 35000, heavy: true  },
  activityPreview: { intervalMs: 6000,  timeoutMs: 15000, heavy: false },
  activity:        { intervalMs: 6000,  timeoutMs: 20000, heavy: false },
  projects:        { intervalMs: 30000, timeoutMs: 35000, heavy: true  },
  summary:         { intervalMs: 30000, timeoutMs: 45000, heavy: true  },
  stats:           { intervalMs: 30000, timeoutMs: 45000, heavy: true  },
  process:         { intervalMs: 5000,  timeoutMs: 10000, heavy: false },
};

const _resState = Object.fromEntries(
  Object.keys(RESOURCES).map((name) => [name, {
    inFlight: null, controller: null, seq: 0, lastDoneAt: 0,
  }])
);

function abortResource(name) {
  const rs = _resState[name];
  if (!rs) return;
  rs.seq += 1;
  if (rs.controller) {
    try { rs.controller.abort(); } catch (_) { /* ignore */ }
    rs.controller = null;
  }
  rs.inFlight = null;
}

function invalidateResource(name) {
  const rs = _resState[name];
  if (rs) rs.lastDoneAt = 0;
}

function invalidateViewResources(view) {
  invalidateResource('status');
  if (view === 'overview') {
    invalidateResource('profiles');
    invalidateResource('activityPreview');
    invalidateResource('projects');
    invalidateResource('summary');
  } else if (view === 'profiles') {
    invalidateResource('profiles');
  } else if (view === 'stats') {
    invalidateResource('stats');
  } else if (view === 'activity') {
    invalidateResource('activity');
  } else if (view === 'settings') {
    invalidateResource('process');
  }
}

function anyHeavyInFlight(exceptName = null) {
  for (const [name, cfg] of Object.entries(RESOURCES)) {
    if (cfg.heavy && name !== exceptName && _resState[name].inFlight) return true;
  }
  return false;
}

function isResourceDue(name, now) {
  const cfg = RESOURCES[name];
  const rs = _resState[name];
  if (!cfg || !rs || rs.inFlight) return false;
  return !rs.lastDoneAt || (now - rs.lastDoneAt) >= cfg.intervalMs;
}

async function fetchResource(name, { force = false, abortPrevious = false } = {}) {
  const cfg = RESOURCES[name];
  const rs = _resState[name];
  if (!cfg || !rs) return null;

  if (rs.inFlight) {
    if (abortPrevious) {
      abortResource(name);
    } else {
      return rs.inFlight;
    }
  }
  if (!force && rs.lastDoneAt && (Date.now() - rs.lastDoneAt) < cfg.intervalMs) {
    return null;
  }

  const mySeq = ++rs.seq;
  const controller = new AbortController();
  rs.controller = controller;

  const task = (async () => {
    try {
      const result = await _runResourceFetch(name, controller.signal, cfg.timeoutMs);
      if (mySeq !== rs.seq) return null; // superseded by newer request
      rs.lastDoneAt = Date.now();
      _applyResourceResult(name, result);
      return result;
    } catch (err) {
      if (mySeq !== rs.seq || isAbortError(err)) return null;
      rs.lastDoneAt = Date.now(); // back off instead of hot-looping on errors
      _handleResourceError(name, err);
      return null;
    } finally {
      if (rs.controller === controller) rs.controller = null;
      if (rs.inFlight === task) rs.inFlight = null;
    }
  })();

  rs.inFlight = task;
  return task;
}

function _statusRoutingKey(s) {
  if (!s) return '';
  return JSON.stringify([
    s.current_profile_id || null,
    s.serving_now || [],
    s.live_agents || {},
    s.model_lanes || [],
  ]);
}

async function _runResourceFetch(name, signal, timeoutMs) {
  switch (name) {
    case 'status':
      return api('/api/status', { signal, timeoutMs });
    case 'profiles':
      return api('/api/profiles', { signal, timeoutMs });
    case 'activityPreview':
      return api('/api/activity?limit=8', { signal, timeoutMs });
    case 'activity':
      return api(`/api/activity?${activityQueryParams()}`, { signal, timeoutMs });
    case 'projects':
      return api('/api/usage/projects', { signal, timeoutMs });
    case 'summary':
      return api(`/api/usage/summary?range=${encodeURIComponent(store.usageRange)}`, { signal, timeoutMs });
    case 'stats':
      return {
        range: store.statsRange,
        data: await api(`/api/usage/stats?range=${encodeURIComponent(store.statsRange)}`, { signal, timeoutMs }),
      };
    case 'process':
      return api('/api/process', { signal, timeoutMs });
    default:
      return null;
  }
}

function _applyResourceResult(name, data) {
  if (!data) return;
  switch (name) {
    case 'status': {
      const prevKey = _statusRoutingKey(store.status);
      store.status = data;
      if (data.csrf_token) store.csrfToken = data.csrf_token;
      renderTopbarStatus();
      if (store.profilesLoaded) {
        renderStatStrip();
        if (store.view === 'overview') renderOverviewProfiles();
        if (store.view === 'profiles' && !store.dragActive) renderProfilesTable();
      }
      // If active routing changed while viewing Overview/Profiles, refresh profiles promptly.
      if (prevKey && prevKey !== _statusRoutingKey(data)
          && (store.view === 'overview' || store.view === 'profiles')) {
        invalidateResource('profiles');
        scheduler.kick(120);
      }
      break;
    }
    case 'profiles': {
      store.profiles = data.profiles || [];
      store.profilesLoaded = true;
      renderStatStrip();
      renderOverviewProfiles();
      if (!store.dragActive) renderProfilesTable();
      if (store.summary) renderCostRow();
      if (store.openDetailProfileId) renderProfileDetailUsage();
      refreshCodexCreditsVisibility();
      break;
    }
    case 'activityPreview': {
      store.activityPreview = data.events || [];
      store.activityPreviewLoaded = true;
      renderActivityFeed($('activityPreview'), store.activityPreview, { expandable: false });
      break;
    }
    case 'activity': {
      store.activity = data.events || [];
      store.activityLoaded = true;
      renderActivityFeed($('activityList'), store.activity, { expandable: true });
      break;
    }
    case 'projects': {
      store.projects = data.projects || [];
      store.projectsLoaded = true;
      renderProjectUsageList();
      break;
    }
    case 'summary': {
      store.summary = data;
      renderUsageSummary();
      break;
    }
    case 'stats': {
      if (data.range !== store.statsRange) return;
      store.stats = data.data;
      store.statsRangeLoaded = data.range;
      renderStats();
      break;
    }
    case 'process': {
      store.process = data;
      renderProcessStats();
      break;
    }
  }
}

function _handleResourceError(name, err) {
  // Never wipe already-rendered data on a transient background error.
  if (name === 'status') {
    checkConnection();
    return;
  }
  if (name === 'profiles' && !store.profilesLoaded) {
    const msg = `<div class="empty">${esc(t('empty.profiles_load_error_prefix'))} ${esc(err.message)}</div>`;
    patchHtml($('profiles'), msg);
    patchHtml($('profilesTableBody'), `<div class="empty" style="border:none;">${esc(t('empty.profiles_load_error_prefix'))} ${esc(err.message)}</div>`);
  } else if (name === 'activityPreview' && !store.activityPreviewLoaded) {
    patchHtml($('activityPreview'), `<div class="empty">${esc(t('empty.activity_load_error_prefix'))} ${esc(err.message)}</div>`);
  } else if (name === 'activity' && !store.activityLoaded) {
    patchHtml($('activityList'), `<div class="empty">${esc(t('empty.activity_load_error_prefix'))} ${esc(err.message)}</div>`);
  } else if (name === 'projects' && !store.projectsLoaded) {
    patchHtml($('projectUsageList'), `<div class="empty">${esc(err.message)}</div>`);
  }
}

// Single self-scheduling coordinator: NEVER overlaps identical fetches,
// serializes heavy SQLite queries so they don't starve clicks or each other,
// pauses completely when tab is hidden, and resumes smoothly without bursts.
const scheduler = {
  timer: null,
  started: false,

  start() {
    if (this.started) return;
    this.started = true;
    this.schedule(1000);
  },

  stop() {
    if (this.timer) { clearTimeout(this.timer); this.timer = null; }
  },

  schedule(ms) {
    this.stop();
    if (document.hidden) return;
    this.timer = setTimeout(() => this.tick(), ms);
  },

  kick(delayMs = 50) {
    if (document.hidden) return;
    this.schedule(delayMs);
  },

  async tick() {
    this.timer = null;
    if (document.hidden) return;

    // While offline or awaiting planned restart, probe /health cleanly at 1s.
    if (!store.connectionOk || store.restartExpected) {
      await checkConnection();
      this.schedule(store.connectionOk && !store.restartExpected ? 500 : 1000);
      return;
    }

    // Pause background DOM churn while a modal is open or a table drag is active.
    if (anyModalOpen() || store.dragActive) {
      this.schedule(1000);
      return;
    }

    const now = Date.now();
    // Fast heartbeat (/api/status: <1ms) keeps active profile & uptime live.
    if (isResourceDue('status', now)) {
      fetchResource('status');
    }

    // View-specific resources: light ones run directly, heavy SQLite endpoints
    // run at most ONE at a time so browser & daemon stay snappy.
    if (store.view === 'overview') {
      if (isResourceDue('activityPreview', now)) fetchResource('activityPreview');
      if (!anyHeavyInFlight()) {
        if (isResourceDue('profiles', now)) fetchResource('profiles');
        else if (isResourceDue('projects', now)) fetchResource('projects');
        else if (isResourceDue('summary', now)) fetchResource('summary');
      }
    } else if (store.view === 'profiles') {
      if (!anyHeavyInFlight() && isResourceDue('profiles', now)) {
        fetchResource('profiles');
      }
    } else if (store.view === 'stats') {
      if (!anyHeavyInFlight() && isResourceDue('stats', now)) {
        fetchResource('stats');
      }
    } else if (store.view === 'activity') {
      if (isResourceDue('activity', now)) fetchResource('activity');
    } else if (store.view === 'settings' && store.settingsGroup === 'daemon') {
      if (isResourceDue('process', now)) fetchResource('process');
    }

    this.schedule(1000);
  },
};

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    scheduler.stop();
    return;
  }
  notePresence();
  // Smooth staggered resume: let the browser paint first, then refresh due data.
  scheduler.kick(180);
});

// Single mutation helper: refreshes status + profiles ONCE and syncs all views.
async function refreshProfilesAndStatus() {
  const [statusRes, profilesRes] = await Promise.all([
    fetchResource('status', { force: true, abortPrevious: true }),
    fetchResource('profiles', { force: true, abortPrevious: true }),
  ]);
  return { statusRes, profilesRes };
}

// ---- i18n ----

function applyTranslations() {
  document.querySelectorAll('[data-i18n]').forEach((el) => {
    setText(el, t(el.dataset.i18n));
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
    el.placeholder = t(el.dataset.i18nPlaceholder);
  });
  document.querySelectorAll('[data-i18n-title]').forEach((el) => {
    el.title = t(el.dataset.i18nTitle);
  });
  document.querySelectorAll('[data-i18n-tooltip]').forEach((el) => {
    el.dataset.tooltip = t(el.dataset.i18nTooltip);
  });
  document.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
    el.setAttribute('aria-label', t(el.dataset.i18nAriaLabel));
  });
  renderParityBanner();
}

function rerenderTranslatedViews() {
  renderNotifList();
  const updateModeSelect = $('updateModeSelect');
  if (updateModeSelect && updateModeSelect._cuRenderValue) {
    updateModeSelect._cuOptions = UPDATE_MODE_OPTIONS();
    updateModeSelect._cuRenderValue();
  }
  const sortSelect = $('profileSortSelect');
  if (sortSelect && sortSelect._cuRenderValue) {
    sortSelect._cuOptions = PROFILE_SORT_OPTIONS();
    sortSelect._cuRenderValue();
  }
  refreshCodexSelectOptions();
  updateCodexModelHelp('f');
  updateCodexModelHelp('pd');
  if (store.profilesLoaded) {
    renderStatStrip();
    renderOverviewProfiles();
    renderProfilesTable();
  }
  if (store.projectsLoaded) renderProjectUsageList();
  if (store.summary) renderUsageSummary();
  if (store.activityPreviewLoaded) {
    renderActivityFeed($('activityPreview'), store.activityPreview, { expandable: false });
  }
  if (store.activityLoaded) {
    renderActivityFilters();
    renderActivityFeed($('activityList'), store.activity, { expandable: true });
  }
  if (store.stats) renderStats({ forceChart: false });
  if (store.update) renderUpdateState(store.update);
  if (store.context1mPreview) renderContext1mVerdict(store.context1mPreview);
  if (store.process) renderProcessStats();
}

async function loadLocales() {
  const select = $('languageSelect');
  const railSelect = $('railLangSelect');
  try {
    const { available, names, current } = await api('/api/locales');
    if (select) {
      select.dataset.value = current;
      setupSelectInput(select, available.map((code) => ({ value: code, label: names[code] || code })), (code) => setLanguage(code));
    }
    if (railSelect) {
      railSelect.dataset.value = current;
      railSelect.title = 'Language';
      setupSelectInput(railSelect, available.map((code) => ({ value: code, label: code.toUpperCase() })), (code) => setLanguage(code));
    }
    await setLanguage(current, { persist: false });
  } catch (_) {
    // Built-in English HTML fallbacks stay visible.
  }
}

async function setLanguage(code, { persist = true } = {}) {
  const { strings } = await api(`/api/locales/${encodeURIComponent(code)}`);
  store.strings = strings;
  applyTranslations();
  rerenderTranslatedViews();
  [$('languageSelect'), $('railLangSelect')].forEach((el) => {
    if (el && el._cuRenderValue) {
      el.dataset.value = code;
      el._cuRenderValue();
    }
  });
  if (persist) {
    await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ language: code }) });
  }
}

// ---- Theme, layout & chart preferences (local UI state) ----

function applyTheme(theme) {
  const isLight = theme === 'light';
  document.documentElement.classList.toggle('light-theme', isLight);
  $('appRoot')?.classList.toggle('light-theme', isLight);
  document.querySelectorAll('[data-theme-choice]').forEach((el) => {
    el.classList.toggle('on', el.dataset.themeChoice === theme);
  });
  localStorage.setItem('cu-theme', theme);
  // Re-paint canvas chart so axis & grid tokens match the new theme immediately.
  if (store.view === 'stats' && store.stats) renderStats({ forceChart: true });
}

const CHART_TARGETS = {
  tokens: { bars: 'tokensChartBars', round: 'tokensChartRings' },
  model: { bars: 'modelSplitBars', round: 'modelSplitDonut' },
  account: { bars: 'accountUsageBars', round: 'accountUsageRound' },
};

function currentMiniChartStyle(target) {
  return localStorage.getItem(`cu-chart-style-${target}`) || 'bars';
}

function applyMiniChartStyle(target, style) {
  const ids = CHART_TARGETS[target];
  if (!ids) return;
  document.querySelectorAll(`.mini-chart-toggle[data-chart-target="${target}"] .mini-chart-opt`).forEach((el) => {
    el.classList.toggle('on', el.dataset.chartChoice === style);
  });
  const barsEl = $(ids.bars);
  const roundEl = $(ids.round);
  if (barsEl) barsEl.style.display = style === 'bars' ? '' : 'none';
  if (roundEl) roundEl.style.display = style === 'round' ? '' : 'none';
  localStorage.setItem(`cu-chart-style-${target}`, style);
}

function currentProfilesView() {
  return localStorage.getItem('cu-profiles-view') === 'cells' ? 'cells' : 'list';
}

function applyProfilesView(view) {
  localStorage.setItem('cu-profiles-view', view);
  $('profiles')?.classList.toggle('cells-view', view === 'cells');
  document.querySelectorAll('#profilesViewToggle .mini-chart-opt').forEach((el) => {
    el.classList.toggle('on', el.dataset.profilesView === view);
  });
}

function currentMetricMode(target) {
  return localStorage.getItem(`cu-metric-mode-${target}`) || 'percent';
}

function applyMetricMode(target, mode) {
  localStorage.setItem(`cu-metric-mode-${target}`, mode);
  document.querySelectorAll(`.mini-metric-toggle[data-metric-target="${target}"] .mini-metric-opt`).forEach((el) => {
    el.classList.toggle('on', el.dataset.metricChoice === mode);
  });
}

// ---- Hover tooltips ----

let _tooltipEl = null;

function _tooltipTarget(e) {
  return e.target instanceof Element ? e.target.closest('[data-tooltip]') : null;
}

function hideTooltip() {
  if (_tooltipEl) _tooltipEl.classList.remove('on');
}

function _positionTooltip(target) {
  const rect = target.getBoundingClientRect();
  const tip = _tooltipEl.getBoundingClientRect();
  const margin = 8;
  const half = tip.width / 2;
  const x = Math.min(Math.max(rect.left + rect.width / 2, margin + half), window.innerWidth - margin - half);
  _tooltipEl.style.left = `${x}px`;
  const below = rect.top - tip.height - 7 < margin;
  _tooltipEl.style.transform = below ? 'translate(-50%, 7px)' : '';
  _tooltipEl.style.top = `${below ? rect.bottom : rect.top}px`;
}

function wireDataTooltips() {
  _tooltipEl = document.createElement('div');
  _tooltipEl.className = 'js-tooltip';
  document.body.appendChild(_tooltipEl);

  document.addEventListener('mouseover', (e) => {
    const target = _tooltipTarget(e);
    if (!target || !target.dataset.tooltip) return;
    _tooltipEl.textContent = target.dataset.tooltip;
    _tooltipEl.classList.add('on');
    _positionTooltip(target);
  });
  document.addEventListener('mousemove', (e) => {
    if (!_tooltipEl.classList.contains('on')) return;
    const target = _tooltipTarget(e);
    if (target) _positionTooltip(target);
  });
  document.addEventListener('mouseout', (e) => {
    const target = _tooltipTarget(e);
    if (!target) return;
    if (e.relatedTarget && target.contains(e.relatedTarget)) return;
    hideTooltip();
  });
  document.addEventListener('scroll', hideTooltip, true);
}

// ---- Toasts ----

const TOAST_ICONS = {
  info: { icon: '<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 5v6h-6"/>', color: 'var(--accent)', bg: 'var(--accent-soft)' },
  success: { icon: '<path d="M20 6 9 17l-5-5"/>', color: 'var(--good)', bg: 'var(--good-soft)' },
  warn: { icon: '<path d="M12 9v4m0 4h.01M10.3 3.9 2.7 17a2 2 0 0 0 1.7 3h15.2a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/>', color: 'var(--warn)', bg: 'var(--warn-soft)' },
  error: { icon: '<circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/>', color: 'var(--bad)', bg: 'var(--bad-soft)' },
};
const MAX_TOASTS = 4;

function showToast(type, title, sub, { duration = 5000 } = {}) {
  const container = $('toastContainer');
  if (!container) return;
  const spec = TOAST_ICONS[type] || TOAST_ICONS.info;
  container.setAttribute('aria-live', type === 'error' ? 'assertive' : 'polite');

  const el = document.createElement('div');
  el.className = 'toast';
  el.innerHTML = `
    <div class="toast-icon" style="background:${spec.bg};color:${spec.color}">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${spec.icon}</svg>
    </div>
    <div class="toast-body">
      <div class="toast-title">${esc(title)}</div>
      ${sub ? `<div class="toast-sub">${esc(sub)}</div>` : ''}
    </div>
    <button type="button" class="toast-close" aria-label="${esc(t('toast.dismiss'))}">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>
    </button>
  `;

  let timer = null;
  const dismiss = () => {
    if (timer) clearTimeout(timer);
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 220);
  };
  const startTimer = () => { timer = setTimeout(dismiss, duration); };
  el.addEventListener('mouseenter', () => { if (timer) clearTimeout(timer); });
  el.addEventListener('mouseleave', startTimer);
  el.addEventListener('focusin', () => { if (timer) clearTimeout(timer); });
  el.addEventListener('focusout', startTimer);
  el.addEventListener('click', dismiss);

  container.appendChild(el);
  while (container.children.length > MAX_TOASTS) container.firstElementChild.remove();
  startTimer();
}

// ---- Provider marks, badges, bars & limit resets ----

const OAUTH_ICON = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></svg>';
const API_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>';
const CODEX_ICON = '<svg viewBox="0 0 24 24" fill="currentColor" fill-rule="evenodd" clip-rule="evenodd"><path d="M9.205 8.658v-2.26c0-.19.072-.333.238-.428l4.543-2.616c.619-.357 1.356-.523 2.117-.523 2.854 0 4.662 2.212 4.662 4.566 0 .167 0 .357-.024.547l-4.71-2.759a.797.797 0 00-.856 0l-5.97 3.473zm10.609 8.8V12.06c0-.333-.143-.57-.429-.737l-5.97-3.473 1.95-1.118a.433.433 0 01.476 0l4.543 2.617c1.309.76 2.189 2.378 2.189 3.948 0 1.808-1.07 3.473-2.76 4.163zM7.802 12.703l-1.95-1.142c-.167-.095-.239-.238-.239-.428V5.899c0-2.545 1.95-4.472 4.591-4.472 1 0 1.927.333 2.712.928L8.23 5.067c-.285.166-.428.404-.428.737v6.898zM12 15.128l-2.795-1.57v-3.33L12 8.658l2.795 1.57v3.33L12 15.128zm1.796 7.23c-1 0-1.927-.332-2.712-.927l4.686-2.712c.285-.166.428-.404.428-.737v-6.898l1.974 1.142c.167.095.238.238.238.428v5.233c0 2.545-1.974 4.472-4.614 4.472zm-5.637-5.303l-4.544-2.617c-1.308-.761-2.188-2.378-2.188-3.948A4.482 4.482 0 014.21 6.327v5.423c0 .333.143.571.428.738l5.947 3.449-1.95 1.118a.432.432 0 01-.476 0zm-.262 3.9c-2.688 0-4.662-2.021-4.662-4.519 0-.19.024-.38.047-.57l4.686 2.71c.286.167.571.167.856 0l5.97-3.448v2.26c0 .19-.07.333-.237.428l-4.543 2.616c-.619.357-1.356.523-2.117.523zm5.899 2.83a5.947 5.947 0 005.827-4.756C22.287 18.339 24 15.84 24 13.296c0-1.665-.713-3.282-1.998-4.448.119-.5.19-.999.19-1.498 0-3.401-2.759-5.947-5.946-5.947-.642 0-1.26.095-1.88.31A5.962 5.962 0 0010.205 0a5.947 5.947 0 00-5.827 4.757C1.713 5.447 0 7.945 0 10.49c0 1.666.713 3.283 1.998 4.448-.119.5-.19 1-.19 1.499 0 3.401 2.759 5.946 5.946 5.946.642 0 1.26-.095 1.88-.309a5.96 5.96 0 004.162 1.713z"/></svg>';
const SUBAGENT_TAG_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="2"/><path d="M12 7v3M6 21v-3a3 3 0 0 1 3-3h6a3 3 0 0 1 3 3v3"/><circle cx="6" cy="21" r="1"/><circle cx="18" cy="21" r="1"/></svg>';
const FABLE_TAG_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 6l6 6-6 6"/></svg>';
const CHEVRON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>';

function kindIcon(p) {
  if (p.kind === 'oauth') return OAUTH_ICON;
  if (p.kind === 'codex') return CODEX_ICON;
  return API_ICON;
}

const CODEX_PLAN_LABEL_KEYS = {
  free: 'profiles.codex_plan_free',
  go: 'profiles.codex_plan_go',
  plus: 'profiles.codex_plan_plus',
  pro: 'profiles.codex_plan_pro',
  prolite: 'profiles.codex_plan_prolite',
  team: 'profiles.codex_plan_team',
  business: 'profiles.codex_plan_business',
  enterprise: 'profiles.codex_plan_enterprise',
  edu: 'profiles.codex_plan_edu',
};

const STATUS_COLORS = {
  healthy: { color: 'var(--good)', bg: 'var(--good-soft)' },
  'almost exhausted': { color: 'var(--bad)', bg: 'var(--bad-soft)' },
  exhausted: { color: 'var(--bad)', bg: 'var(--bad-soft)' },
  cooldown: { color: 'var(--warn)', bg: 'var(--warn-soft)' },
  'needs re-auth': { color: 'var(--bad)', bg: 'var(--bad-soft)' },
};

const STATUS_LABEL_KEYS = {
  healthy: 'status.healthy',
  'almost exhausted': 'status.almost_exhausted',
  exhausted: 'status.exhausted',
  cooldown: 'status.cooldown',
  'needs re-auth': 'status.needs_reauth',
  disabled: 'status.disabled',
};

const USAGE_WINDOW_LABEL_KEYS = {
  '5h': 'profiles.window_5h',
  daily: 'profiles.window_daily',
  weekly: 'profiles.window_weekly',
  monthly: 'profiles.window_monthly',
  annual: 'profiles.window_annual',
};

const NEAR_THRESHOLD_BAND = 15;
const ALMOST_EXHAUSTED_BAND = 5;

function statusLabel(statusWord) {
  const key = STATUS_LABEL_KEYS[statusWord];
  return key ? t(key) : statusWord;
}

function _isNeutralStatus(statusWord) {
  return statusWord === 'healthy' || statusWord === 'disabled';
}

function barColor(statusWord, percent, threshold) {
  if (_isNeutralStatus(statusWord) && percent !== null && percent !== undefined && threshold !== null && threshold !== undefined) {
    const remaining = threshold - percent;
    if (remaining <= ALMOST_EXHAUSTED_BAND) return 'var(--bad)';
    if (remaining <= NEAR_THRESHOLD_BAND) return 'var(--warn)';
    return 'var(--good)';
  }
  const c = STATUS_COLORS[statusWord];
  return c ? c.color : 'var(--good)';
}

function weeklyBarColor(statusWord, percent) {
  if (_isNeutralStatus(statusWord) && percent !== null && percent !== undefined) {
    if (percent >= 90) return 'var(--bad)';
    if (percent >= 75) return 'var(--warn)';
    return 'var(--good)';
  }
  const c = STATUS_COLORS[statusWord];
  return c ? c.color : 'var(--good)';
}

function checksPrimaryLimit(p) {
  return p.kind !== 'oauth' || p.check_five_hour_limit !== false;
}

function usageWindowLabel(rawLabel, fallbackKey) {
  if (!rawLabel) return t(fallbackKey);
  const key = USAGE_WINDOW_LABEL_KEYS[rawLabel];
  return key ? t(key) : rawLabel;
}

function primaryWindowFallbackKey(p) {
  return p.kind === 'oauth' ? 'profile.session_5h' : 'profiles.window_usage';
}

function secondaryWindowFallbackKey(p) {
  return p.kind === 'oauth' ? 'profile.session_7d' : 'profiles.window_usage';
}

function usageWindowLabelOrBlank(rawLabel) {
  return rawLabel ? usageWindowLabel(rawLabel, '') : '';
}

function oauthKindLabel(p) {
  if (p.kind === 'codex') {
    return p.auth_mode === 'chatgpt_subscription'
      ? t('profiles.kind_codex_chatgpt')
      : `${t('profiles.kind_codex_api')} · ${esc(p.base_url || 'api.openai.com')}`;
  }
  if (p.kind !== 'oauth') return `${t('profiles.kind_api')} · ${esc(p.base_url || 'api.anthropic.com')}`;
  if (p.plan === 'max') return t('profiles.kind_oauth_max');
  if (p.plan === 'pro') return t('profiles.kind_oauth_pro');
  return t('profiles.kind_oauth_unknown');
}

function modelLanesOf(p) {
  const lanes = (store.status && Array.isArray(store.status.model_lanes)) ? store.status.model_lanes : [];
  return lanes.filter((lane) => lane && lane.profile_id === p.id).map((lane) => String(lane.bucket || ''));
}

function routingTags(p) {
  let out = '';
  if (p.forced_for_subagents) {
    out += `<span class="subagent-tag" title="${esc(t('profiles.forced_subagents_tag_title'))}">${SUBAGENT_TAG_ICON}<span>${esc(t('profiles.forced_subagents_tag'))}</span></span>`;
  }
  if (isModelLanesMode()) {
    for (const bucket of modelLanesOf(p)) {
      out += `<span class="live-agents-pill lane-pill" title="${esc(t('profiles.lane_tag_title').replace(/\{model\}/g, bucket))}">${esc(t('profiles.lane_tag').replace('{model}', bucket))}</span>`;
    }
  } else if (p.leave_on_fable_limit && p.kind !== 'api') {
    out += `<span class="subagent-tag" title="${esc(t('profiles.leave_fable_tag_title'))}">${FABLE_TAG_ICON}<span>${esc(t('profiles.leave_fable_tag'))}</span></span>`;
  }
  if (p.live_agents > 0) {
    out += `<span class="live-agents-pill" title="${esc(t('profiles.live_agents_title'))}">${esc(t('profiles.live_agents_tag').replace('{n}', String(p.live_agents)))}</span>`;
  }
  return out;
}

function planBadge(p) {
  if (p.kind === 'codex') {
    let codexLabel;
    if (p.auth_mode === 'api_key') {
      codexLabel = t('profiles.kind_codex_api_key_badge');
    } else {
      const planKey = p.plan && CODEX_PLAN_LABEL_KEYS[p.plan];
      codexLabel = planKey ? t(planKey) : (p.plan || t('profiles.kind_codex_badge'));
    }
    return `<span class="plan-badge codex">${CODEX_ICON}<span>${esc(codexLabel)}</span></span>`;
  }
  if (p.kind !== 'oauth') {
    return `<span class="plan-badge api">${API_ICON}<span>${esc(t('profiles.kind_api_badge'))}</span></span>`;
  }
  if (p.plan === 'max') {
    return `<span class="plan-badge max" title="${esc(t('profiles.kind_oauth_max'))}">${OAUTH_ICON}<span>${esc(t('profiles.plan_badge_max'))}</span></span>`;
  }
  if (p.plan === 'pro') {
    return `<span class="plan-badge pro" title="${esc(t('profiles.kind_oauth_pro'))}">${OAUTH_ICON}<span>${esc(t('profiles.plan_badge_pro'))}</span></span>`;
  }
  return `<span class="plan-badge api" title="${esc(t('profiles.kind_oauth_unknown'))}">${OAUTH_ICON}<span>${esc(t('profiles.plan_badge_unknown'))}</span></span>`;
}

function creditsPill(p) {
  if (!p.spending_on_credits) return '';
  const balance = typeof p.credits_balance === 'number' ? ` · ${formatCredits(p.credits_balance)}` : '';
  return `<span class="credits-pill" title="${esc(t('profile.on_credits_note'))}">${esc(t('profile.on_credits'))}${esc(balance)}</span>`;
}

function creditsDetailLine(p) {
  if (p.credits_has === null || p.credits_has === undefined) return '';
  const amount = typeof p.credits_balance === 'number' ? formatCredits(p.credits_balance) : null;
  let text;
  if (!p.credits_has) text = t('profile.credits_none');
  else if (p.spending_on_credits) text = t('profile.credits_spending').replace('{balance}', amount || '—');
  else if (amount) text = t('profile.credits_available').replace('{balance}', amount);
  else text = t('profile.credits_available_unknown');
  return `<div class="field-sub">${esc(text)}</div>`;
}

// ---- Anthropic `cedar_ember` limit resets ----

const LIMIT_RESET_KIND_KEYS = {
  session: 'profile.limit_reset_kind_session',
  weekly: 'profile.limit_reset_kind_weekly',
  full: 'profile.limit_reset_kind_full',
};

const LIMIT_RESET_WINDOW_NAMES = {
  five_hour: '5h',
  seven_day: 'Weekly',
  seven_day_opus: 'Opus',
  seven_day_sonnet: 'Sonnet',
  seven_day_overage_included: 'Fable / overage',
  seven_day_cowork: 'Cowork',
  seven_day_oauth_apps: 'OAuth apps',
};

function activeLimitResets(p) {
  const now = Date.now();
  return (p.limit_resets || []).filter((g) => {
    if (!g || typeof g.resets_left !== 'number' || g.resets_left <= 0) return false;
    if (g.ends_at) {
      const end = new Date(g.ends_at).getTime();
      if (!Number.isNaN(end) && end <= now) return false;
    }
    return true;
  });
}

function limitResetTitle(g) {
  if (g.label && String(g.label).trim()) return String(g.label).trim();
  const kind = g.kind ? String(g.kind).trim().toLowerCase() : '';
  if (kind && LIMIT_RESET_KIND_KEYS[kind]) return t(LIMIT_RESET_KIND_KEYS[kind]);
  if (kind) {
    const nice = humanizeToken(kind);
    return /reset$/i.test(nice) ? nice : `${nice} reset`;
  }
  return t('profile.limit_reset_generic');
}

// Concise label for dense spots (overview cards / table chips) while keeping
// the full verbatim Anthropic grant label in tooltips, details, and confirm modal.
function limitResetCompactLabel(g) {
  const full = limitResetTitle(g);
  if (full.length <= 28) return full;

  const clears = new Set((g.clears || []).map((c) => String(c || '').trim().toLowerCase()).filter(Boolean));
  const has5h = clears.has('five_hour');
  const has7d = clears.has('seven_day');
  const onlyOverage = clears.size === 1 && clears.has('seven_day_overage_included');

  const parenMatch = full.match(/\(([^)]{1,24})\)\s*$/);
  const shortParen = parenMatch
    ? ` (${parenMatch[1].replace(/\b(January|February|March|April|June|July|August|September|October|November|December)\b/i, (m) => m.slice(0, 3))})`
    : '';

  if (onlyOverage || (/fable/i.test(full) && !has5h && !has7d)) {
    const tenureMatch = full.match(/(\d+)\s*months?['’]?\s*tenure/i);
    if (tenureMatch) return `Fable reset (${tenureMatch[1]}mo tenure)`;
    return `Fable reset${shortParen}`;
  }
  if (has5h && has7d) return `${t('profile.limit_reset_kind_full')}${shortParen}`;
  if (has7d && !has5h) return `${t('profile.limit_reset_kind_weekly')}${shortParen}`;
  if (has5h && !has7d) return `${t('profile.limit_reset_kind_session')}${shortParen}`;
  if (clears.size === 1) {
    const only = Array.from(clears)[0];
    return `${limitResetWindowLabel(only).split('/')[0].trim()} reset${shortParen}`;
  }

  const kind = g.kind ? String(g.kind).trim().toLowerCase() : '';
  if (kind && LIMIT_RESET_KIND_KEYS[kind]) return `${t(LIMIT_RESET_KIND_KEYS[kind])}${shortParen}`;
  const trimmed = full.replace(/^new model launch:\s*/i, '');
  return trimmed.length <= 30 ? trimmed : `${trimmed.slice(0, 28).trim()}…`;
}

function limitResetWindowLabel(raw) {
  const key = String(raw || '').trim().toLowerCase();
  if (!key) return '';
  if (LIMIT_RESET_WINDOW_NAMES[key]) return LIMIT_RESET_WINDOW_NAMES[key];
  const stripped = key.startsWith('seven_day_') ? key.slice('seven_day_'.length) : key;
  return humanizeToken(stripped);
}

function limitResetAvailability(g) {
  if (g.paused) return { text: t('profile.limit_reset_paused'), ready: false };
  if (g.usable_now) return { text: t('profile.limit_reset_ready'), ready: true };
  const reason = g.unavailable_reason ? String(g.unavailable_reason).trim().toLowerCase() : '';
  if (!reason || reason === 'needs_limit') {
    return g.use_requires_limit !== false
      ? { text: t('profile.limit_reset_at_limit'), ready: false }
      : { text: t('profile.limit_reset_ready'), ready: true };
  }
  return { text: humanizeToken(reason), ready: false };
}

function formatResetDeadline(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  return {
    short: d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }),
    exact: d.toLocaleString(undefined, {
      year: 'numeric', month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', timeZoneName: 'short',
    }),
  };
}

function limitResetTooltip(g) {
  const parts = [limitResetTitle(g)];
  const count = (typeof g.resets_total === 'number' && g.resets_total > 0)
    ? `${g.resets_left}/${g.resets_total}`
    : t('profile.limit_reset_left').replace('{left}', g.resets_left);
  parts.push(count);
  const windows = (g.clears || []).map(limitResetWindowLabel).filter(Boolean);
  if (windows.length) parts.push(t('profile.limit_reset_clears').replace('{windows}', windows.join(', ')));
  if (g.gives_back_weekly) parts.push(t('profile.limit_reset_refunds_weekly'));
  const avail = limitResetAvailability(g);
  if (avail.text) parts.push(avail.text);
  const deadline = formatResetDeadline(g.ends_at);
  if (deadline) parts.push(t('profile.limit_reset_until').replace('{date}', deadline.exact));
  parts.push(t('profile.limit_reset_apply_hint'));
  return parts.join(' · ');
}

function limitResetsPill(p) {
  const grants = activeLimitResets(p);
  if (!grants.length) return '';
  let totalLeft = 0;
  let anyUnpaused = false;
  for (const g of grants) {
    totalLeft += g.resets_left;
    if (!g.paused) anyUnpaused = true;
  }
  const badgeKey = totalLeft === 1 ? 'profile.limit_reset_badge_one' : 'profile.limit_reset_badge_many';
  const label = t(badgeKey).replace('{n}', String(totalLeft));
  const tooltip = grants.map(limitResetTooltip).join('\n');
  return `<span class="reset-pill${anyUnpaused ? '' : ' is-paused'}" title="${esc(tooltip)}">↻ ${esc(label)}</span>`;
}

function limitResetsBlock(p, { showHeading = false, fullTitles = false } = {}) {
  const grants = activeLimitResets(p);
  if (!grants.length) return '';
  const heading = showHeading
    ? `<div class="bar-label-row"><span>${esc(t('profile.limit_resets_heading'))}</span></div>`
    : '';
  const rows = grants.map((g) => {
    const title = fullTitles ? limitResetTitle(g) : limitResetCompactLabel(g);
    const count = (typeof g.resets_total === 'number' && g.resets_total > 0)
      ? `${g.resets_left}/${g.resets_total}`
      : t('profile.limit_reset_left').replace('{left}', g.resets_left);
    const windows = (g.clears || []).map(limitResetWindowLabel).filter(Boolean);
    const avail = limitResetAvailability(g);
    const deadline = formatResetDeadline(g.ends_at);
    const meta = [];
    if (windows.length) meta.push(t('profile.limit_reset_clears').replace('{windows}', windows.join(', ')));
    if (g.gives_back_weekly) meta.push(t('profile.limit_reset_refunds_weekly'));
    if (deadline) meta.push(t('profile.limit_reset_until').replace('{date}', deadline.short));
    const canApply = p.kind === 'oauth' && g.id && typeof g.resets_left === 'number' && g.resets_left > 0;
    const applyBtn = canApply
      ? `<button type="button" class="limit-reset-apply-btn${avail.ready ? ' is-ready' : ''}" data-action="apply-limit-reset" data-profile-id="${esc(p.id)}" data-grant-id="${esc(g.id)}"${g.paused ? ' disabled' : ''}>${esc(t('profile.limit_reset_apply_btn'))}</button>`
      : '';
    return `
      <div class="limit-reset-item${g.paused ? ' is-paused' : ''}${fullTitles ? ' is-full' : ''}" title="${esc(limitResetTooltip(g))}">
        <div class="limit-reset-main">
          <div class="limit-reset-top">
            <span class="limit-reset-name">↻ ${esc(title)}</span>
            <span class="limit-reset-count">${esc(count)}</span>
            <span class="limit-reset-tag${avail.ready ? ' is-ready' : ''}">${esc(avail.text)}</span>
          </div>
          ${meta.length ? `<div class="limit-reset-meta">${esc(meta.join(' · '))}</div>` : ''}
        </div>
        ${applyBtn}
      </div>`;
  }).join('');
  return `<div class="limit-resets-block">${heading}${rows}</div>`;
}

function limitResetChips(p) {
  const grants = activeLimitResets(p);
  if (!grants.length) return '';
  const chips = grants.map((g) => {
    const label = limitResetCompactLabel(g);
    const deadline = formatResetDeadline(g.ends_at);
    const suffix = deadline ? ` · ${deadline.short}` : '';
    return `<span class="limit-reset-chip${g.paused ? ' is-paused' : ''}" title="${esc(limitResetTooltip(g))}">↻ ${esc(label)} (${g.resets_left}${esc(suffix)})</span>`;
  }).join('');
  return `<div class="model-usage-line">${chips}</div>`;
}

// ---- Clean, zero-collision usage bars ----

function renderUsageReset(resetAt) {
  const reset = resetAt ? new Date(resetAt) : null;
  if (!reset || !Number.isFinite(reset.getTime())) {
    return `<div class="bar-reset">${esc(t('profiles.no_reset_data'))}</div>`;
  }
  const exact = reset.toLocaleString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric',
    hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
  });
  const label = reset.getTime() <= Date.now()
    ? esc(t('profile.reset_due'))
    : `${esc(t('profile.resets_in'))} <span class="mono-num">${esc(formatFutureRelative(resetAt))}</span>`;
  return `<div class="bar-reset" title="${esc(exact)}">${label}</div>`;
}

function renderUsageBar(label, pct, has, threshold, color, resetAt = null) {
  const hasThreshold = threshold !== null && threshold !== undefined;
  const clamped = has ? Math.max(0, Math.min(100, pct)) : 0;
  const valueHtml = has
    ? `<span class="bar-val mono-num" style="color:${color}">${pct}%</span>${hasThreshold ? `<span class="bar-thresh mono-num"> / ${threshold}%</span>` : ''}`
    : `<span class="bar-val not-observed">${esc(t('profile.not_observed'))}</span>${hasThreshold ? `<span class="bar-thresh mono-num"> · ${threshold}%</span>` : ''}`;
  const thresholdMarker = hasThreshold
    ? `<div class="bar-threshold" style="left:${Math.min(100, threshold)}%"></div>` : '';
  const fill = has
    ? `<div class="bar-fill" style="width:${clamped}%;background:${color}"></div>` : '';
  return `
    <div class="bar-group">
      <div class="bar-label-row">
        <span class="bar-label">${esc(label)}</span>
        <span class="bar-numbers">${valueHtml}</span>
      </div>
      <div class="bar-track">${fill}${thresholdMarker}</div>
      ${renderUsageReset(resetAt)}
    </div>`;
}

function renderTokenBudgetBar(label, tokensUsed, tokenThreshold, color) {
  const hasLimit = typeof tokenThreshold === 'number' && tokenThreshold > 0;
  const pct = hasLimit ? Math.min(100, (tokensUsed / tokenThreshold) * 100) : 0;
  const thresholdHtml = hasLimit ? `<span class="bar-thresh mono-num"> / ${esc(formatTokenCount(tokenThreshold))}</span>` : '';
  return `
    <div class="bar-group">
      <div class="bar-label-row">
        <span class="bar-label">${esc(label)}</span>
        <span class="bar-numbers"><span class="bar-val mono-num" style="color:${color}">${esc(formatTokenCount(tokensUsed))}</span>${thresholdHtml}</span>
      </div>
      <div class="bar-track">
        <div class="bar-fill" style="width:${pct}%;background:${color}"></div>
        ${hasLimit ? '<div class="bar-threshold" style="left:100%"></div>' : ''}
      </div>
    </div>`;
}

function modelUsageBars(p) {
  return (p.model_usage || []).map((w) =>
    renderUsageBar(
      t('profile.model_window').replace('{model}', w.name),
      w.percent,
      true,
      null,
      weeklyBarColor(p.status_word, w.percent),
      w.resets_at
    )).join('');
}

function modelUsageChips(p) {
  const chips = (p.model_usage || []).map((w) =>
    `<span class="model-usage-chip" title="${esc(t('profile.model_window_note'))}" style="color:${weeklyBarColor(p.status_word, w.percent)}">${esc(t('profile.model_window').replace('{model}', w.name))} ${w.percent}%</span>`
  ).join('');
  return chips ? `<div class="model-usage-line">${chips}</div>` : '';
}

// ---- Topbar & Stat Strip ----

function renderTopbarStatus() {
  const s = store.status;
  if (!s) return;
  setText($('versionChip'), `v${s.version}`);
  setText($('uptimeChip'), `up ${formatDuration(s.uptime_seconds)}`);
  setText($('hostChip'), window.location.host || 'claude.unlimited:4317');
}

function renderStatStrip() {
  const el = $('statStrip');
  if (!el) return;
  const profiles = store.profiles;

  const serving = profiles.filter((p) => p.live_agents > 0).sort((a, b) => b.live_agents - a.live_agents);
  const activeName = serving.length
    ? serving.slice(0, 2).map((p) => p.name).join(', ') + (serving.length > 2 ? ` +${serving.length - 2}` : '')
    : (store.status && store.status.current_profile_name) || t('stat.no_active');

  const lanes = (store.status && Array.isArray(store.status.model_lanes)) ? store.status.model_lanes : [];
  const laneSub = lanes.length
    ? lanes.map((l) => {
      const lp = profiles.find((p) => p.id === l.profile_id);
      return `${l.bucket || ''}: ${lp ? lp.name : l.profile_id}`;
    }).join(' · ')
    : '';

  const enabledCount = profiles.filter((p) => p.enabled).length;
  const healthyCount = profiles.filter((p) => p.enabled && p.status_word === 'healthy').length;

  let soonest = null;
  for (const p of profiles) {
    for (const iso of [p.usage_5h_resets_at, p.usage_7d_resets_at]) {
      if (!iso) continue;
      const at = new Date(iso).getTime();
      if (Number.isFinite(at) && (soonest === null || at < soonest.at)) {
        soonest = { at, name: p.name, iso };
      }
    }
  }

  let totalResets = 0;
  let readyResets = 0;
  let accountsWithResets = 0;
  const resetAccountLines = [];
  for (const p of profiles) {
    const grants = activeLimitResets(p).filter((g) => !g.paused);
    if (!grants.length) continue;
    accountsWithResets += 1;
    const perAccount = [];
    for (const g of grants) {
      totalResets += g.resets_left;
      if (limitResetAvailability(g).ready) readyResets += g.resets_left;
      perAccount.push(`${g.resets_left} ${limitResetTitle(g)}`);
    }
    resetAccountLines.push(`${p.name}: ${perAccount.join(', ')}`);
  }

  const resetsSubKey = accountsWithResets === 1 ? 'stat.limit_resets_accounts_one' : 'stat.limit_resets_accounts_many';
  const resetsBadgeKey = totalResets === 1 ? 'profile.limit_reset_badge_one' : 'profile.limit_reset_badge_many';
  const resetsPrimary = readyResets > 0
    ? t('stat.limit_resets_ready').replace('{n}', String(readyResets))
    : t(resetsBadgeKey).replace('{n}', String(totalResets));
  const resetsSub = readyResets > 0 && readyResets !== totalResets
    ? `${t(resetsBadgeKey).replace('{n}', String(totalResets))} · ${t(resetsSubKey).replace('{n}', String(accountsWithResets))}`
    : t(resetsSubKey).replace('{n}', String(accountsWithResets));

  const resetsStatChip = totalResets > 0 ? `
    <div class="stat-chip" title="${esc(resetAccountLines.join('\n'))}">
      <div class="stat-chip-label">${esc(t('stat.limit_resets'))}</div>
      <div class="stat-chip-value good">${esc(resetsPrimary)}</div>
      <div class="stat-chip-sub">${esc(resetsSub)}</div>
    </div>` : '';

  patchHtml(el, `
    <div class="stat-chip is-primary" title="${esc(activeName)}${laneSub ? '\n' + esc(laneSub) : ''}">
      <div class="stat-chip-label">${esc(t('stat.active_profile'))}</div>
      <div class="stat-chip-value accent">${esc(activeName)}</div>
      ${laneSub ? `<div class="stat-chip-sub">${esc(laneSub)}</div>` : ''}
    </div>
    <div class="stat-chip">
      <div class="stat-chip-label">${esc(t('stat.enabled'))}</div>
      <div class="stat-chip-value mono-num">${enabledCount} / ${profiles.length}</div>
      <div class="stat-chip-sub">${healthyCount} ${esc(statusLabel('healthy'))}</div>
    </div>
    <div class="stat-chip" title="${soonest ? esc(`${soonest.name} · ${formatFutureRelative(soonest.iso)}`) : ''}">
      <div class="stat-chip-label">${esc(t('stat.next_reset'))}</div>
      <div class="stat-chip-value mono-num">${soonest ? esc(formatFutureRelative(soonest.iso)) : esc(t('stat.none'))}</div>
      ${soonest ? `<div class="stat-chip-sub">${esc(soonest.name)}</div>` : ''}
    </div>
    ${resetsStatChip}
  `);
}

// ---- Overview profile cards ----

function isProfileActive(p) {
  return Boolean((store.status && store.status.current_profile_id === p.id)
    || p.live_agents > 0
    || modelLanesOf(p).length > 0);
}

function renderProfileCard(p) {
  const isActive = isProfileActive(p);
  const statusColors = STATUS_COLORS[p.status_word] || { color: 'var(--good)', bg: 'var(--good-soft)' };
  const kindMeta = p.kind === 'oauth' ? ''
    : p.kind === 'codex' ? (p.auth_mode === 'api_key' ? esc(p.base_url || 'api.openai.com') : '')
    : esc(p.base_url || 'api.anthropic.com');

  const has5h = p.usage_5h_percent !== null && p.usage_5h_percent !== undefined;
  const has7d = p.usage_7d_percent !== null && p.usage_7d_percent !== undefined;
  const fillColor5h = barColor(p.status_word, p.usage_5h_percent, p.switch_threshold);
  const fillColor7d = barColor(p.status_word, p.usage_7d_percent, p.weekly_switch_threshold);

  const bar5h = !checksPrimaryLimit(p) ? '' : renderUsageBar(
    usageWindowLabel(p.usage_window_label, primaryWindowFallbackKey(p)),
    p.usage_5h_percent, has5h, p.switch_threshold, fillColor5h, p.usage_5h_resets_at
  );
  const bar7d = has7d ? renderUsageBar(
    usageWindowLabel(p.usage_window_label_7d, secondaryWindowFallbackKey(p)),
    p.usage_7d_percent, has7d, p.weekly_switch_threshold, fillColor7d, p.usage_7d_resets_at
  ) : '';

  const tokensRow = p.token_threshold
    ? renderTokenBudgetBar(
      t('profile.tokens_used'), p.tokens_total, p.token_threshold,
      barColor(p.status_word, Math.min(100, (p.tokens_total / p.token_threshold) * 100), 100)
    )
    : `<div class="bar-group"><div class="bar-label-row"><span class="bar-label">${esc(t('profile.tokens_used'))}</span><span class="bar-val mono-num">${esc(formatTokenCount(p.tokens_total))}</span></div></div>`;

  const usageBlock = p.kind !== 'api'
    ? `${bar5h}${bar7d}${modelUsageBars(p)}`
    : `${tokensRow}<div class="bar-group"><div class="bar-label-row"><span class="bar-label">${esc(t('profile.cost_estimated'))}</span><span class="bar-val mono-num">${p.cost_usd_total !== null ? '$' + p.cost_usd_total.toFixed(2) : '—'}</span></div></div>`;

  const resetsHtml = p.kind !== 'api' ? limitResetsBlock(p, { showHeading: false, fullTitles: false }) : '';
  const tagStyle = p.tag_color ? ` style="--tag-color:${esc(p.tag_color)}"` : '';
  const tagClass = p.tag_color ? ' has-tag' : '';

  return `
    <div class="p-card ${isActive ? 'active-card' : ''}${p.enabled ? '' : ' is-disabled'}${tagClass}" data-id="${esc(p.id)}"${tagStyle}>
      <div class="p-top">
        <div class="p-identity">
          <div class="p-icon${tagClass}${p.kind === 'codex' ? ' kind-codex' : ''}">${kindIcon(p)}</div>
          <span class="p-name" title="${esc(p.name)}">${esc(p.name)}</span>
          ${planBadge(p)}${routingTags(p)}
          ${p.in_use_now ? `<span class="used-now-pill"><span class="used-now-dot"></span>${esc(t('profiles.used_now_tag'))}</span>` : ''}
          ${creditsPill(p)}${limitResetsPill(p)}
          ${kindMeta ? `<span class="p-kind">${kindMeta}</span>` : ''}
        </div>
        <div class="p-top-right">
          <span class="p-priority" title="${esc(t('profiles.priority_tooltip'))}">
            <svg class="p-priority-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M6 20V14M12 20V8M18 20V4"/></svg>
            <span class="mono-num">${p.priority}</span>
          </span>
          ${p.enabled
            ? `<span class="p-status-word" style="color:${statusColors.color};background:${statusColors.bg}">${esc(statusLabel(p.status_word))}</span>`
            : `<span class="p-disabled-badge">${esc(t('profile.disabled'))}</span>`}
        </div>
      </div>
      <div class="p-bars">${usageBlock}</div>
      ${resetsHtml}
      <div class="p-foot">
        <span class="p-foot-mode">${p.automatic ? esc(t('profile.auto_rotation_on')) : esc(t('profile.manual_only'))}</span>
        <div class="p-foot-spacer"></div>
        <div class="toggle ${p.enabled ? '' : 'off'} toggle-enabled"><div class="toggle-knob"></div></div>
        <div class="kebab-btn" data-action="kebab">
          <svg viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="12" cy="19" r="1.6"/></svg>
        </div>
      </div>
    </div>`;
}

function renderOverviewProfiles() {
  const el = $('profiles');
  if (!el || !store.profilesLoaded) return;
  if (!store.profiles.length) {
    patchHtml(el, `<div class="empty">${esc(t('empty.no_profiles_hint'))}</div>`);
    return;
  }
  const ordered = store.profiles.slice().sort((a, b) => a.priority - b.priority);
  patchHtml(el, ordered.map(renderProfileCard).join(''));
}

// ---- Profiles page table ----

const PROFILE_SORT_OPTIONS = () => [
  { value: 'priority', label: t('profiles.sort_priority') },
  { value: 'name', label: t('profiles.sort_name') },
  { value: 'usage', label: t('profiles.sort_usage') },
];

function filteredSortedProfiles(profiles) {
  const q = store.profileSearch.trim().toLowerCase();
  const list = profiles.filter((p) => {
    if (store.profileStatusFilter === 'enabled' && !p.enabled) return false;
    if (store.profileStatusFilter === 'disabled' && p.enabled) return false;
    if (q && !p.name.toLowerCase().includes(q)) return false;
    return true;
  });
  const sorters = {
    priority: (a, b) => a.priority - b.priority,
    name: (a, b) => a.name.localeCompare(b.name),
    usage: (a, b) => ((b.usage_5h_percent ?? b.usage_7d_percent ?? -1) - (a.usage_5h_percent ?? a.usage_7d_percent ?? -1)),
  };
  return list.slice().sort(sorters[store.profileSort] || sorters.priority);
}

function renderProfileTableRow(p) {
  const isActive = isProfileActive(p);
  const kindMeta = oauthKindLabel(p);
  const has5h = p.usage_5h_percent !== null && p.usage_5h_percent !== undefined;
  const has7d = p.usage_7d_percent !== null && p.usage_7d_percent !== undefined;

  const barCell = (rawLabel, pct, has, isWeekly, resetAt) => {
    const threshold = isWeekly ? p.weekly_switch_threshold : p.switch_threshold;
    const fillColor = barColor(p.status_word, pct, threshold);
    const marker = `<div class="bar-threshold" style="left:${Math.min(100, threshold)}%"></div>`;
    const labelSpan = rawLabel ? `<span class="bar-cell-label">${esc(rawLabel)}</span>` : '<span></span>';
    return has
      ? `<div class="bar-cell"><div class="bar-label-row">${labelSpan}<span class="mono-num bar-val" style="color:${fillColor}">${pct}%</span></div>
          <div class="bar-track"><div class="bar-fill" style="width:${Math.min(100, pct)}%;background:${fillColor}"></div>${marker}</div>${renderUsageReset(resetAt)}</div>`
      : `<div class="bar-cell"><div class="bar-label-row">${labelSpan}<span class="bar-val not-observed">${esc(t('profile.not_observed'))}</span></div>
          <div class="bar-track">${marker}</div>${renderUsageReset(resetAt)}</div>`;
  };

  const usageCell = (label, value) =>
    `<div class="bar-cell"><div class="bar-cell-label">${esc(label)}</div><div class="mono-num bar-cell-val">${esc(value)}</div></div>`;

  const usageCells = p.kind !== 'api'
    ? `${checksPrimaryLimit(p) ? barCell(usageWindowLabelOrBlank(p.usage_window_label), p.usage_5h_percent, has5h, false, p.usage_5h_resets_at) : usageCell(t('modal.detail.five_hour_check_off'), '—')}${has7d ? barCell(usageWindowLabelOrBlank(p.usage_window_label_7d), p.usage_7d_percent, has7d, true, p.usage_7d_resets_at) : '<div class="bar-cell"></div>'}`
    : `${usageCell(t('profile.tokens_used'), formatTokenCount(p.tokens_total))}${usageCell(t('profile.cost_estimated'), p.cost_usd_total !== null ? '$' + p.cost_usd_total.toFixed(2) : '—')}`;

  let thresholdDisplay;
  let thresholdAction = 'threshold';
  let thresholdTitle;
  if (p.kind === 'api') {
    thresholdDisplay = p.token_threshold ? esc(formatTokenCount(p.token_threshold)) : esc(t('modal.detail.token_threshold_placeholder'));
    thresholdTitle = t('profiles.edit_threshold');
  } else if (checksPrimaryLimit(p)) {
    thresholdDisplay = `${p.switch_threshold}%`;
    thresholdTitle = t('profiles.edit_primary_threshold');
  } else {
    thresholdDisplay = `<span class="thresh-prefix">7d</span> ${p.weekly_switch_threshold}%`;
    thresholdAction = 'weekly-threshold';
    thresholdTitle = t('profiles.edit_weekly_threshold');
  }

  const tagStyle = p.tag_color ? ` style="--tag-color:${esc(p.tag_color)}"` : '';
  const tagClass = p.tag_color ? ' has-tag' : '';

  return `
    <div class="row ${isActive ? 'active-row' : ''} ${p.enabled ? '' : 'dim'}${tagClass}" data-id="${esc(p.id)}" draggable="true"${tagStyle}>
      <div class="drag-handle" title="${esc(t('profiles.drag_hint'))}">
        <svg viewBox="0 0 24 24" fill="currentColor"><circle cx="9" cy="6" r="1.4"/><circle cx="9" cy="12" r="1.4"/><circle cx="9" cy="18" r="1.4"/><circle cx="15" cy="6" r="1.4"/><circle cx="15" cy="12" r="1.4"/><circle cx="15" cy="18" r="1.4"/></svg>
      </div>
      <div class="row-name-cell">
        <div class="p-icon${tagClass}${p.kind === 'codex' ? ' kind-codex' : ''}">${kindIcon(p)}</div>
        <div class="row-name-text">
          <div class="p-name-line">
            <span class="p-name" title="${esc(p.name)}">${esc(p.name)}</span>
            ${planBadge(p)}${routingTags(p)}${p.in_use_now ? `<span class="used-now-pill"><span class="used-now-dot"></span>${esc(t('profiles.used_now_tag'))}</span>` : ''}${creditsPill(p)}
          </div>
          <div class="p-kind">${kindMeta}</div>${modelUsageChips(p)}${limitResetChips(p)}
        </div>
      </div>
      ${usageCells}
      <div class="threshold-chip" data-action="${thresholdAction}" title="${esc(thresholdTitle)}">
        <span class="mono-num">${thresholdDisplay}</span>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20l4.2-.7L19 8.5a2 2 0 0 0 0-2.8l-.7-.7a2 2 0 0 0-2.8 0L4.7 15.8 4 20Z"/></svg>
      </div>
      <div class="priority-cell"><div class="priority-num mono-num">${p.priority}</div></div>
      <div class="row-actions">
        <div class="toggle ${p.enabled ? '' : 'off'} toggle-enabled"><div class="toggle-knob"></div></div>
        <div class="kebab-btn" data-action="kebab">
          <svg viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="12" cy="19" r="1.6"/></svg>
        </div>
      </div>
    </div>`;
}

function renderProfilesTable() {
  if (store.dragActive || !store.profilesLoaded) return;
  const el = $('profilesTableBody');
  const sub = $('profilesSub');
  const profiles = store.profiles;
  if (sub) {
    const enabledCount = profiles.filter((p) => p.enabled).length;
    const activeName = (store.status && store.status.current_profile_name) || null;
    setText(
      sub,
      `${profiles.length} ${t('profiles.configured')} · ${enabledCount} ${t('stat.enabled').toLowerCase()}`
      + (activeName ? ` · ${activeName} ${t('profiles.is_active')}` : '')
    );
  }
  if (!el) return;
  if (!profiles.length) {
    patchHtml(el, `<div class="empty" style="border:none;">${esc(t('empty.no_profiles'))}</div>`);
    return;
  }
  const visible = filteredSortedProfiles(profiles);
  if (!visible.length) {
    patchHtml(el, `<div class="empty" style="border:none;">${esc(t('profiles.no_matches'))}</div>`);
    return;
  }
  patchHtml(el, visible.map(renderProfileTableRow).join(''));
}

// ---- Kebab context menu ----

function closeKebabMenu() {
  document.querySelectorAll('.menu-pop').forEach((m) => m.remove());
  document.querySelectorAll('.kebab-btn.open').forEach((b) => b.classList.remove('open'));
}

function openProfileKebabMenu(anchorBtn, profileId) {
  const already = anchorBtn.classList.contains('open');
  closeKebabMenu();
  if (already) return;
  anchorBtn.classList.add('open');

  const profile = store.profiles.find((p) => p.id === profileId);
  if (!profile) return;

  const items = [
    { icon: '<path d="M4 20l4.2-.7L19 8.5a2 2 0 0 0 0-2.8l-.7-.7a2 2 0 0 0-2.8 0L4.7 15.8 4 20Z"/>', label: t('profiles.menu_edit'), action: 'edit' },
    { icon: '<path d="M3 12h4l2.5-7L13 19l2-7h6"/>', label: t('profiles.menu_view_activity'), action: 'activity' },
    { icon: '<path d="M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16Z"/><path d="M9 12l2 2 4-4"/>', label: t('profiles.menu_test_connection'), action: 'test' },
    { icon: '<path d="M21 12a9 9 0 1 1-2.6-6.4"/><path d="M21 3v6h-6"/>', label: t('profiles.menu_fetch_info'), action: 'fetch_info' },
    { divider: true },
    { icon: '<path d="M13 2 3 14h9l-1 8 10-12h-9l1-8Z"/>', label: t('profiles.menu_take_over'), action: 'take_over', title: t('profiles.take_over_tooltip') },
  ];
  if (isModelLanesMode()) {
    items.push({
      icon: '<path d="M12 3l2.4 5.6L20 11l-5.6 2.4L12 19l-2.4-5.6L4 11l5.6-2.4L12 3Z"/>',
      label: t('profiles.menu_take_over_fable'),
      action: 'take_over_fable',
      title: t('profiles.take_over_fable_tooltip'),
    });
  }
  items.push(
    {
      icon: '<circle cx="12" cy="5" r="2"/><path d="M12 7v3M6 21v-3a3 3 0 0 1 3-3h6a3 3 0 0 1 3 3v3"/><circle cx="6" cy="21" r="1"/><circle cx="18" cy="21" r="1"/>',
      label: profile.forced_for_subagents ? t('profiles.menu_unforce_subagents') : t('profiles.menu_force_subagents'),
      action: 'forced_subagents',
      title: t('profiles.forced_subagents_tag_title'),
    },
    { divider: true },
    { icon: '<path d="M4.9 4.9l14.2 14.2"/><circle cx="12" cy="12" r="9"/>', label: profile.enabled ? t('profiles.menu_disable') : t('profiles.menu_enable'), action: 'toggle' },
    { icon: '<path d="M4 7h16M9 7V5a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2m-9 0 1 13a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-13"/>', label: t('profile.remove'), action: 'remove', danger: true },
  );

  const pop = document.createElement('div');
  pop.className = 'menu-pop';
  pop.innerHTML = items.map((it) => it.divider
    ? '<div class="menu-divider"></div>'
    : `<div class="menu-item ${it.danger ? 'danger' : ''}" role="menuitem" tabindex="0" data-menu-action="${it.action}" ${it.title ? `title="${esc(it.title)}"` : ''}>
         <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${it.icon}</svg>
         <span>${esc(it.label)}</span>
       </div>`
  ).join('');

  document.body.appendChild(pop);
  const rect = anchorBtn.getBoundingClientRect();
  const popRect = pop.getBoundingClientRect();
  const left = Math.max(8, Math.min(rect.right - popRect.width, window.innerWidth - popRect.width - 12));
  const fitsBelow = rect.bottom + 6 + popRect.height <= window.innerHeight - 8;
  pop.style.position = 'fixed';
  pop.style.left = `${left}px`;
  pop.style.top = `${fitsBelow ? rect.bottom + 6 : Math.max(8, rect.top - popRect.height - 6)}px`;

  pop.addEventListener('click', async (e) => {
    const item = e.target.closest('[data-menu-action]');
    if (!item) return;
    e.stopPropagation();
    const action = item.dataset.menuAction;
    closeKebabMenu();
    await handleProfileMenuAction(action, profile);
  });
}

async function handleProfileMenuAction(action, profile) {
  const profileId = profile.id;
  if (action === 'edit') {
    openProfileDetailModal(profileId);
    return;
  }
  if (action === 'activity') {
    switchView('activity');
    return;
  }
  if (action === 'toggle') {
    try {
      await api(`/api/profiles/${profileId}`, { method: 'PATCH', body: JSON.stringify({ enabled: !profile.enabled }) });
      showToast('success', profile.enabled ? t('toast.profile_disabled') : t('toast.profile_enabled'), profile.name);
      await refreshProfilesAndStatus();
    } catch (err) {
      showToast('error', t('toast.profile_save_failed'), err.message);
    }
    return;
  }
  if (action === 'take_over') {
    try {
      await api(`/api/profiles/${profileId}/take-over`, { method: 'POST' });
      showToast('success', t('toast.take_over_ok'), profile.name);
      await refreshProfilesAndStatus();
    } catch (err) {
      showToast('error', t('toast.take_over_failed'), err.message);
    }
    return;
  }
  if (action === 'take_over_fable') {
    try {
      await api(`/api/profiles/${profileId}/take-over-fable`, { method: 'POST' });
      showToast('success', t('toast.take_over_fable_ok'), profile.name);
      await refreshProfilesAndStatus();
    } catch (err) {
      showToast('error', t('toast.take_over_failed'), err.message);
    }
    return;
  }
  if (action === 'forced_subagents') {
    const turningOn = !profile.forced_for_subagents;
    try {
      await api(`/api/profiles/${profileId}`, { method: 'PATCH', body: JSON.stringify({ forced_for_subagents: turningOn }) });
      showToast(
        'success',
        turningOn ? t('toast.forced_subagents_on') : t('toast.forced_subagents_off'),
        turningOn ? t('modal.add_profile.forced_subagents_sub') : profile.name,
        turningOn ? { duration: 6000 } : undefined
      );
      await refreshProfilesAndStatus();
    } catch (err) {
      showToast('error', t('toast.forced_subagents_failed'), err.message);
    }
    return;
  }
  if (action === 'test') {
    showToast('info', t('toast.test_connection_running'), profile.name, { duration: 4000 });
    try {
      const result = await api(`/api/profiles/${profileId}/test`, { method: 'POST' });
      if (result.ok) {
        showToast('success', t('toast.test_connection_ok'), `${profile.name} · ${result.elapsed_ms}ms`);
      } else {
        showToast('error', t('toast.test_connection_failed'), result.message || `HTTP ${result.status}`);
      }
    } catch (err) {
      showToast('error', t('toast.test_connection_failed'), err.message);
    }
    invalidateResource('activityPreview');
    invalidateResource('activity');
    if (store.view === 'activity') fetchResource('activity', { force: true });
    else if (store.view === 'overview') fetchResource('activityPreview', { force: true });
    return;
  }
  if (action === 'fetch_info') {
    showToast('info', t('toast.fetch_info_running'), profile.name, { duration: 4000 });
    try {
      const res = await api(`/api/profiles/${profileId}/refresh`, { method: 'POST', body: '{}' });
      if (res.ok) {
        showToast('success', t('toast.fetch_info_ok'), profile.name);
      } else {
        showToast('error', t('toast.fetch_info_failed'), res.status === 401 ? t('toast.fetch_info_auth') : `HTTP ${res.status}`);
      }
    } catch (err) {
      showToast('error', t('toast.fetch_info_failed'), err.message);
    }
    await refreshProfilesAndStatus();
    return;
  }
  if (action === 'remove') {
    openConfirmModal({
      title: `${t('modal.confirm.remove_title_prefix')} "${profile.name}"?`,
      body: t('modal.confirm.remove_body'),
      confirmText: profile.name,
      actionLabel: t('profile.remove'),
      onConfirm: async () => {
        await api(`/api/profiles/${profileId}`, { method: 'DELETE' });
        showToast('success', t('toast.profile_removed'), profile.name);
        await refreshProfilesAndStatus();
      },
    });
  }
}

document.addEventListener('click', (e) => {
  if (!e.target.closest('.menu-pop') && !e.target.closest('[data-action="kebab"]')) closeKebabMenu();
});
document.addEventListener('scroll', (e) => {
  const target = e.target;
  if (target instanceof Element && target.closest('.select-pop, .menu-pop')) return;
  closeAllSelectPops();
  closeKebabMenu();
}, true);
window.addEventListener('resize', () => { closeAllSelectPops(); closeKebabMenu(); });

// ---- Overview charts & usage widgets ----

function renderProjectUsageList() {
  const el = $('projectUsageList');
  if (!el || !store.projectsLoaded) return;
  const projects = store.projects;
  if (!projects.length) {
    patchHtml(el, `<div class="empty">${esc(t('empty.no_project_usage'))}</div>`);
    return;
  }
  const mode = currentMetricMode('project');
  patchHtml(el, projects.map((p, i) => {
    const color = SERIES_COLORS[i % SERIES_COLORS.length];
    const valueText = mode === 'tokens' ? formatTokenCount(p.tokens) : `${p.percent}%`;
    return `
      <div class="model-row">
        <span class="model-dot" style="background:${color}"></span>
        <span class="model-name" title="${esc(p.project_id)}">${esc(p.display_name)}</span>
        <div class="model-bar-track"><div class="model-bar-fill" style="width:${p.percent}%;background:${color}"></div></div>
        <span class="model-pct mono-num">${esc(valueText)}</span>
      </div>`;
  }).join(''));
}

const CHART_BUCKET_LABEL_OPTS = {
  day: { weekday: 'short' },
  week: { month: 'short', day: 'numeric' },
  month: { month: 'short' },
};

function chartBucketLabel(dateStr, granularity, bucketHours) {
  if (granularity === 'hour') {
    const start = new Date(dateStr);
    const span = bucketHours || 1;
    if (span <= 1) return start.toLocaleTimeString(undefined, { hour: 'numeric' });
    const pad = (n) => String(n % 24).padStart(2, '0');
    return `${pad(start.getHours())}-${pad(start.getHours() + span)}`;
  }
  const opts = CHART_BUCKET_LABEL_OPTS[granularity] || CHART_BUCKET_LABEL_OPTS.day;
  return new Date(`${dateStr}T00:00:00`).toLocaleDateString(undefined, opts);
}

function renderTokensChart(dailyTotals, granularity, bucketHours) {
  const max = Math.max(1, ...dailyTotals.map((d) => d.tokens));
  const barsRow = $('tokensBarsRow');
  if (barsRow) {
    patchHtml(barsRow, dailyTotals.map((d) => {
      const pct = Math.round((d.tokens / max) * 100);
      const label = chartBucketLabel(d.date, granularity, bucketHours);
      return `<div class="bars-col">
        <div class="bars-col-track"><div class="bars-col-fill" data-tooltip="${esc(label)}: ${esc(formatTokenCount(d.tokens))}" style="height:${pct}%"></div></div>
        <div class="bars-col-label">${esc(label)}</div>
      </div>`;
    }).join(''));
  }
  const ringsRow = $('tokensRingsRow');
  if (ringsRow) {
    const circ = 2 * Math.PI * 19;
    patchHtml(ringsRow, dailyTotals.map((d) => {
      const frac = d.tokens / max;
      const label = chartBucketLabel(d.date, granularity, bucketHours);
      return `<div class="ring-item" data-tooltip="${esc(label)}: ${esc(formatTokenCount(d.tokens))}">
        <svg width="48" height="48" viewBox="0 0 48 48">
          <circle cx="24" cy="24" r="19" fill="none" stroke="var(--track)" stroke-width="5"/>
          <circle cx="24" cy="24" r="19" fill="none" stroke="var(--accent)" stroke-width="5" stroke-linecap="round"
                  stroke-dasharray="${(frac * circ).toFixed(1)} ${circ.toFixed(1)}" transform="rotate(-90 24 24)"/>
        </svg>
        <div class="ring-item-label">${esc(label)}</div>
      </div>`;
    }).join(''));
  }
  const total = dailyTotals.reduce((sum, d) => sum + d.tokens, 0);
  setText($('tokensTotalChip'), formatTokenCount(total));
}

function renderModelSplit(modelSplit) {
  const mode = currentMetricMode('model');
  const valueText = (m) => (mode === 'tokens' ? formatTokenCount(m.tokens) : `${m.percent}%`);
  const list = $('modelSplitList');
  if (list) {
    if (!modelSplit.length) {
      patchHtml(list, `<div class="empty" style="border:none;padding:8px 0;">${esc(t('empty.no_usage_yet'))}</div>`);
    } else {
      patchHtml(list, modelSplit.map((m, i) => {
        const color = SERIES_COLORS[i % SERIES_COLORS.length];
        const tip = `${esc(m.model)}: ${esc(formatTokenCount(m.tokens))} (${m.percent}%)`;
        return `<div class="model-row">
          <span class="model-dot" style="background:${color}"></span>
          <span class="model-name" title="${esc(m.model)}">${esc(m.model)}</span>
          <div class="model-bar-track"><div class="model-bar-fill" data-tooltip="${tip}" style="width:${m.percent}%;background:${color}"></div></div>
          <span class="model-pct mono-num">${esc(valueText(m))}</span>
        </div>`;
      }).join(''));
    }
  }
  const donutWrap = $('modelSplitDonutWrap');
  if (donutWrap) {
    if (!modelSplit.length) {
      patchHtml(donutWrap, `<div class="empty" style="border:none;padding:8px 0;">${esc(t('empty.no_usage_yet'))}</div>`);
    } else {
      const r = 36, circ = 2 * Math.PI * r;
      let cum = 0;
      const circles = modelSplit.map((m, i) => {
        const color = SERIES_COLORS[i % SERIES_COLORS.length];
        const len = (m.percent / 100) * circ;
        const rotate = -90 + (cum / 100) * 360;
        cum += m.percent;
        return `<circle cx="43" cy="43" r="${r}" fill="none" stroke="${color}" stroke-width="9"
                  stroke-dasharray="${len.toFixed(1)} ${circ.toFixed(1)}" transform="rotate(${rotate.toFixed(1)} 43 43)">
                  <title>${esc(m.model)}: ${esc(formatTokenCount(m.tokens))} (${m.percent}%)</title></circle>`;
      }).join('');
      const legend = modelSplit.map((m, i) =>
        `<div class="donut-legend-row"><span class="model-dot" style="background:${SERIES_COLORS[i % SERIES_COLORS.length]}"></span>${esc(m.model)} · <span class="mono-num">${esc(valueText(m))}</span></div>`
      ).join('');
      patchHtml(donutWrap, `
        <svg width="86" height="86" viewBox="0 0 86 86">
          <circle cx="43" cy="43" r="${r}" fill="none" stroke="var(--track)" stroke-width="9"/>
          ${circles}
        </svg>
        <div class="donut-legend">${legend}</div>`);
    }
  }
}

function renderHeatmap(hourly) {
  const el = $('heatGrid');
  if (!el) return;
  const max = Math.max(1, ...hourly);
  patchHtml(el, hourly.map((v, i) => {
    const alpha = (0.08 + (v / max) * 0.75).toFixed(2);
    return `<div class="heat-cell" style="background:rgba(67,198,255,${alpha})" data-tooltip="${i}:00 · ${formatInt(v)}"></div>`;
  }).join(''));
}

function renderCostRow() {
  const el = $('costRow');
  if (!el || !store.profilesLoaded) return;
  const profiles = store.profiles;
  const costByProfile = (store.summary && store.summary.cost_by_profile) || {};
  if (!profiles.length) {
    patchHtml(el, `<div class="empty" style="border:none;">${esc(t('empty.no_profiles'))}</div>`);
    return;
  }
  patchHtml(el, profiles.map((p) => {
    const isFlatFee = p.kind === 'oauth' || (p.kind === 'codex' && p.auth_mode === 'chatgpt_subscription');
    if (isFlatFee) {
      const percent = checksPrimaryLimit(p) ? p.usage_5h_percent : p.usage_7d_percent;
      const threshold = checksPrimaryLimit(p) ? p.switch_threshold : p.weekly_switch_threshold;
      const hasPct = percent !== null && percent !== undefined;
      const pct = hasPct ? `${percent}%` : '—';
      const pctColor = hasPct ? barColor(p.status_word, percent, threshold) : 'inherit';
      return `<div class="cost-card">
        <div class="cost-label-row"><span class="cost-label" title="${esc(p.name)}">${esc(p.name)}</span><span class="cost-tag">${esc(t('panel.cost.flat_fee'))}</span></div>
        <div class="cost-value mono-num" style="color:${pctColor}">${pct} ${esc(t('panel.cost.used'))}</div>
        <div class="cost-sub">${esc(t('panel.cost.subscription_plan'))}</div>
      </div>`;
    }
    const cost = costByProfile[p.id];
    return `<div class="cost-card">
      <div class="cost-label-row"><span class="cost-label" title="${esc(p.name)}">${esc(p.name)}</span><span class="cost-tag metered">${esc(t('panel.cost.metered'))}</span></div>
      <div class="cost-value mono-num">${cost !== undefined ? statsMoney(cost) : '—'}</div>
      <div class="cost-sub">${esc(t('panel.cost.estimated'))}</div>
    </div>`;
  }).join(''));
}

function accountColorFor(profileId, profileColors, orderedIds) {
  if (profileColors[profileId]) return profileColors[profileId];
  const idx = orderedIds.indexOf(profileId);
  return TAG_COLORS[(idx < 0 ? 0 : idx) % TAG_COLORS.length];
}

function renderAccountUsageChart(dailyTotals, profileColors, profileNames) {
  const barsRow = $('accountUsageBarsRow');
  const ringsRow = $('accountUsageRingsRow');
  const legendEl = $('accountUsageLegend');
  if (!barsRow || !legendEl) return;

  const mode = currentMetricMode('account');
  const orderedIds = Object.keys(profileNames).sort();
  const max = Math.max(1, ...dailyTotals.map((d) => Object.values(d.profiles).reduce((a, b) => a + b, 0)));
  const grandTotals = {};

  patchHtml(barsRow, dailyTotals.map((d) => {
    const dayTotal = Object.values(d.profiles).reduce((a, b) => a + b, 0);
    const pct = Math.round((dayTotal / max) * 100);
    const segs = Object.entries(d.profiles)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([pid, tokens]) => {
        grandTotals[pid] = (grandTotals[pid] || 0) + tokens;
        const share = dayTotal ? (tokens / dayTotal) * 100 : 0;
        const color = accountColorFor(pid, profileColors, orderedIds);
        const name = esc(profileNames[pid] || pid);
        const valueText = mode === 'tokens' ? formatTokenCount(tokens) : `${Math.round(share)}%`;
        return `<div class="stack-bar-seg" style="height:${share}%;background:${color}" data-tooltip="${name}: ${valueText}"></div>`;
      }).join('');
    const label = new Date(`${d.date}T00:00:00`).toLocaleDateString(undefined, { weekday: 'short' });
    return `<div class="stack-bars-col">
      <div class="stack-bars-track" style="height:${pct}%">${segs}</div>
      <div class="stack-bars-col-label">${esc(label)}</div>
    </div>`;
  }).join(''));

  if (ringsRow) {
    const r = 19, circ = 2 * Math.PI * r;
    patchHtml(ringsRow, dailyTotals.map((d) => {
      const dayTotal = Object.values(d.profiles).reduce((a, b) => a + b, 0);
      const label = new Date(`${d.date}T00:00:00`).toLocaleDateString(undefined, { weekday: 'short' });
      let cum = 0;
      const arcs = dayTotal ? Object.entries(d.profiles).sort(([a], [b]) => a.localeCompare(b)).map(([pid, tokens]) => {
        const color = accountColorFor(pid, profileColors, orderedIds);
        const name = esc(profileNames[pid] || pid);
        const sharePct = (tokens / dayTotal) * 100;
        const len = (sharePct / 100) * circ;
        const rotate = -90 + (cum / 100) * 360;
        cum += sharePct;
        const valueText = mode === 'tokens' ? esc(formatTokenCount(tokens)) : `${Math.round(sharePct)}%`;
        return `<circle cx="24" cy="24" r="${r}" fill="none" stroke="${color}" stroke-width="5"
                  stroke-dasharray="${len.toFixed(1)} ${circ.toFixed(1)}" transform="rotate(${rotate.toFixed(1)} 24 24)">
                  <title>${name}: ${valueText}</title></circle>`;
      }).join('') : '';
      return `<div class="ring-item" ${dayTotal ? `data-tooltip="${esc(label)}: ${esc(formatTokenCount(dayTotal))}"` : ''}>
        <svg width="48" height="48" viewBox="0 0 48 48">
          <circle cx="24" cy="24" r="${r}" fill="none" stroke="var(--track)" stroke-width="5"/>
          ${arcs}
        </svg>
        <div class="ring-item-label">${esc(label)}</div>
      </div>`;
    }).join(''));
  }

  const legendIds = Object.keys(grandTotals).sort((a, b) => grandTotals[b] - grandTotals[a]);
  if (!legendIds.length) {
    patchHtml(legendEl, `<div class="empty" style="border:none;padding:8px 0;">${esc(t('empty.no_usage_yet'))}</div>`);
    return;
  }
  const totalAll = legendIds.reduce((sum, pid) => sum + grandTotals[pid], 0) || 1;
  patchHtml(legendEl, legendIds.map((pid) => {
    const color = accountColorFor(pid, profileColors, orderedIds);
    const name = esc(profileNames[pid] || pid);
    const valueText = mode === 'tokens'
      ? formatTokenCount(grandTotals[pid])
      : `${Math.round((grandTotals[pid] / totalAll) * 100)}%`;
    return `<div class="stack-legend-row" title="${name} · ${esc(valueText)}"><span class="stack-legend-dot" style="background:${color}"></span><span class="stack-legend-name">${name}</span><span class="mono-num stack-legend-val">${esc(valueText)}</span></div>`;
  }).join(''));
}

const RANGE_CAPTION_KEYS = {
  '1h': 'panel.usage.range_caption_1h',
  '1d': 'panel.usage.range_caption_1d',
  '1w': 'panel.usage.range_caption_1w',
  '1m': 'panel.usage.range_caption_1m',
  '1y': 'panel.usage.range_caption_1y',
};

function renderUsageSummary() {
  const summary = store.summary;
  if (!summary) return;
  renderTokensChart(summary.daily_totals || [], summary.granularity, summary.bucket_hours);
  renderAccountUsageChart(summary.daily_totals_by_profile || [], summary.profile_colors || {}, summary.profile_names || {});
  renderModelSplit(summary.model_split || []);
  renderHeatmap(summary.hourly_histogram || []);
  renderCostRow();
  setText($('tokensSubCaption'), t(RANGE_CAPTION_KEYS[summary.range] || RANGE_CAPTION_KEYS['1w']));
}

// ---- Statistics view & uPlot chart ----

let _statsPlot = null;
let _statsPlotTeardown = null;
let _statsChartFingerprint = null;

function statsCssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888';
}

function statsKindColor(kind) {
  const map = { codex: '--codex', oauth: '--accent', api: '--text-dim' };
  return statsCssVar(map[kind] || '--warn');
}

function statsAxisLabel(iso, granularity) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  if (granularity === 'hour') return `${String(d.getHours()).padStart(2, '0')}:00`;
  if (granularity === 'month') return d.toLocaleDateString(undefined, { month: 'short' });
  return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
}

function statsDestroyPlot() {
  if (_statsPlotTeardown) { _statsPlotTeardown(); _statsPlotTeardown = null; }
  if (_statsPlot) { _statsPlot.destroy(); _statsPlot = null; }
  _statsChartFingerprint = null;
}

function mountStatsChart(host, buckets, series, granularity) {
  if (!host || !window.uPlot || !buckets || !buckets.length) return;
  host.replaceChildren();

  const labels = buckets.map((b) => statsAxisLabel(b.date || b.label, granularity));
  const xs = buckets.map((_, i) => i);
  const lines = (series && series.length)
    ? series
    : [{ kind: 'total', points: buckets.map((b) => b.cost_usd || 0) }];

  const data = [xs, ...lines.map((s) => s.points.map((v) => v || 0))];
  const tip = document.createElement('div');
  tip.className = 'stats-tip';
  host.appendChild(tip);

  const opts = {
    width: Math.max(240, host.clientWidth || 600),
    height: 185,
    padding: [12, 8, 0, 8],
    legend: { show: false },
    cursor: { y: false, points: { size: 7 } },
    scales: { x: { time: false } },
    axes: [
      {
        stroke: statsCssVar('--text-faint'),
        grid: { show: false },
        ticks: { show: false },
        values: (u, splits) => splits.map((i) => labels[i] || ''),
        size: 26,
        space: 72,
        incrs: [1, 2, 3, 6, 12, 24, 48],
      },
      {
        stroke: statsCssVar('--text-faint'),
        grid: { stroke: statsCssVar('--border-soft'), width: 1 },
        ticks: { show: false },
        size: 56,
        values: (u, splits) => splits.map((v) => statsAxisMoney(v)),
      },
    ],
    series: [
      {},
      ...lines.map((s) => ({
        label: s.kind,
        stroke: statsKindColor(s.kind),
        width: 2,
        fill: lines.length === 1 ? statsCssVar('--accent-soft') : undefined,
        points: { show: false },
      })),
    ],
    hooks: {
      setCursor: [(u) => {
        const i = u.cursor.idx;
        if (i === null || i === undefined) { tip.classList.remove('on'); return; }
        const rows = lines.map((s, n) => {
          const v = u.data[n + 1][i];
          return `<div class="row"><i style="background:${statsKindColor(s.kind)}"></i>${esc(kindLabel(s.kind))} <b>${esc(statsMoney(v || 0))}</b></div>`;
        }).join('');
        const total = lines.reduce((sum, _, n) => sum + (u.data[n + 1][i] || 0), 0);
        tip.innerHTML = `<div><b>${esc(labels[i] || '')}</b></div>${rows}`
          + (lines.length > 1 ? `<div class="row" style="opacity:.78">total <b>${esc(statsMoney(total))}</b></div>` : '');
        const yTop = u.valToPos(u.data[1][i] || 0, 'y');
        tip.style.left = `${u.valToPos(i, 'x')}px`;
        tip.style.top = `${Number.isFinite(yTop) ? yTop : 0}px`;
        tip.classList.add('on');
      }],
    },
  };

  _statsPlot = new uPlot(opts, data, host);

  const legend = document.createElement('div');
  legend.className = 'stats-legend';
  legend.innerHTML = lines.map((s) =>
    `<b><i style="background:${statsKindColor(s.kind)}"></i>${esc(kindLabel(s.kind))}</b>`
  ).join('');
  host.appendChild(legend);

  const onLeave = () => tip.classList.remove('on');
  _statsPlot.over.addEventListener('mouseleave', onLeave);

  const onResize = () => {
    if (_statsPlot && host.clientWidth > 0) _statsPlot.setSize({ width: host.clientWidth, height: 185 });
  };
  window.addEventListener('resize', onResize);
  _statsPlotTeardown = () => {
    window.removeEventListener('resize', onResize);
    if (_statsPlot) _statsPlot.over.removeEventListener('mouseleave', onLeave);
  };
}

function renderStatsRank(rows, { valueOf, metaOf } = {}) {
  if (!rows || !rows.length) return `<div class="stats-empty">${esc(t('stats.no_data'))}</div>`;
  const max = Math.max(...rows.map((r) => r.cost_usd || 0), 0.0001);
  return `<div class="stats-rank">${rows.map((r, i) => {
    const label = r.other ? t('stats.other') : (r.label || r.key || t('stats.unattributed'));
    const meta = metaOf ? metaOf(r) : '';
    return `<div class="stats-r">
      <div class="top"><b title="${esc(label)}">${esc(label)}</b><span>${esc(valueOf(r))}</span></div>
      <div class="track"><i style="width:${Math.max((r.cost_usd || 0) / max * 100, 1.5)}%;background:${STATS_SERIES[Math.min(i, STATS_SERIES.length - 1)]}"></i></div>
      ${meta ? `<div class="top stats-r-meta"><span>${esc(meta)}</span></div>` : ''}
    </div>`;
  }).join('')}</div>`;
}

function renderActivityHeatmap(days) {
  if (!days || !days.length) return '';
  const max = Math.max(...days.map((d) => d.requests || 0), 0);
  if (!max) return '';
  const first = new Date(`${days[0].date}T00:00:00`);
  const lead = (first.getDay() + 6) % 7;
  const cells = Array(lead).fill(null).concat(days);
  const weeks = Math.ceil(cells.length / 7);
  const rows = [];
  for (let dow = 0; dow < 7; dow++) {
    const label = dow % 2 === 0
      ? new Date(2024, 0, 1 + dow).toLocaleDateString(undefined, { weekday: 'short' })
      : '';
    let row = `<div class="heat-lab">${esc(label)}</div>`;
    for (let w = 0; w < weeks; w++) {
      const cell = cells[w * 7 + dow];
      if (!cell) { row += '<i class="l0"></i>'; continue; }
      const n = cell.requests || 0;
      const level = n === 0 ? 0 : Math.min(4, Math.ceil((n / max) * 4));
      const when = new Date(`${cell.date}T00:00:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
      row += `<i class="l${level}" data-tooltip="${esc(when)} · ${formatInt(n)}"></i>`;
    }
    rows.push(row);
  }
  return `<div class="panel">
    <div class="panel-title">${esc(t('stats.activity.title'))}<em>${esc(t('stats.activity.sub'))}</em></div>
    <div class="heat-cal" style="grid-template-columns:28px repeat(${weeks}, minmax(6px, 18px))">${rows.join('')}</div>
    <div class="heat-scale"><span>${esc(t('stats.activity.less'))}</span>
      <i class="l0"></i><i class="l1"></i><i class="l2"></i><i class="l3"></i><i class="l4"></i>
      <span>${esc(t('stats.activity.more'))}</span></div>
  </div>`;
}

function renderEcoPanel(eco) {
  if (!eco) return '';
  const title = esc(t('stats.eco.title'));
  if (!eco.requests) {
    const off = !eco.modes || !Object.keys(eco.modes).length;
    return `<div class="panel">
      <div class="panel-title">${title}</div>
      <div class="stats-empty">
        <b>${esc(t(off ? 'stats.eco.never' : 'stats.eco.none'))}</b><br>
        ${esc(t(off ? 'stats.eco.never_sub' : 'stats.eco.none_sub'))}
      </div></div>`;
  }
  const cost = eco.cost_usd === null || eco.cost_usd === undefined
    ? `<span class="stats-eco-note">${esc(t('stats.eco.unpriced'))}</span>`
    : `<div class="stats-money">≈${esc(statsMoney(eco.cost_usd))}</div>`;
  return `<div class="panel">
    <div class="panel-title">${title}<em>${esc(t('stats.eco.approx'))}</em></div>
    <div class="stats-eco">
      <div>${cost}
        <div class="stats-money-sub">≈${esc(formatTokenCount(eco.tokens || 0))} ${esc(t('stats.eco.tokens'))}</div>
      </div>
      <div class="stats-eco-side">
        <div><b>${esc(formatBytes(eco.bytes || 0))}</b></div>
        <div>${formatInt(eco.requests)} ${esc(t('stats.eco.requests'))}</div>
        <div>${Object.keys(eco.modes || {}).map(esc).join(' · ')}</div>
      </div>
    </div></div>`;
}

function renderSpeechPanel(speech) {
  if (!speech) return '';
  const title = esc(t('stats.speech.title'));
  const levels = Object.entries(speech.levels || {});
  if (!levels.length) {
    return `<div class="panel">
      <div class="panel-title">${title}</div>
      <div class="stats-empty"><b>${esc(t('stats.speech.never'))}</b><br>${esc(t('stats.speech.never_sub'))}</div></div>`;
  }
  const row = (label, s) => `<div class="stats-speech-row"><span>${esc(label)}</span>
    <span class="mono-num">${esc(formatTokenCount(s.avg_output_tokens))}</span>
    <span class="stats-eco-note">${esc(t('stats.speech.replies').replace('{n}', formatInt(s.requests)))}</span></div>`;
  return `<div class="panel">
    <div class="panel-title">${title}<em>${esc(t('stats.speech.sub'))}</em></div>
    <div class="stats-speech">
      ${levels.map(([level, s]) => row(t(`settings.speech.${level}`), s)).join('')}
      ${row(t('stats.speech.without'), speech.without || { requests: 0, avg_output_tokens: 0 })}
      <div class="stats-eco-note">${esc(t('stats.speech.rough'))}</div>
    </div></div>`;
}

function renderStats({ forceChart = false } = {}) {
  const el = $('statsBody');
  const data = store.stats;
  if (!el || !data) return;

  const chartFp = JSON.stringify([
    store.statsRangeLoaded,
    data.granularity,
    (data.buckets || []).map((b) => [b.date || b.label, b.cost_usd]),
    (data.series || []).map((s) => [s.kind, s.points]),
    document.documentElement.classList.contains('light-theme'),
  ]);
  const chartChanged = forceChart || chartFp !== _statsChartFingerprint || !_statsPlot;

  const tt = data.totals || {};
  const cacheHit = tt.cache_hit_percent === null || tt.cache_hit_percent === undefined
    ? '—' : `${tt.cache_hit_percent}%`;
  const peak = Math.max(...(data.buckets || []).map((b) => b.cost_usd || 0), 0);
  const began = data.history_begins ? new Date(data.history_begins).toLocaleDateString() : null;

  // Keep the chart host untouched when only summary panels or language changed,
  // avoiding uPlot canvas teardown under the user's pointer.
  if (!$('statsChartHost')) {
    el.innerHTML = `
      <div class="stats-hero">
        <div class="panel" id="statsHeroSummary"></div>
        <div class="panel">
          <div class="panel-title" id="statsChartTitle"></div>
          <div class="stats-line" id="statsChartHost"></div>
        </div>
      </div>
      <div id="statsRest"></div>`;
  }

  patchHtml($('statsHeroSummary'), `
    <div class="panel-title">${esc(t('stats.total'))}</div>
    <div class="stats-money">${esc(statsMoney(tt.cost_usd))}</div>
    <div class="stats-money-sub">${esc(formatTokenCount(tt.tokens || 0))} ${esc(t('stats.tokens_word'))} · ${esc(formatInt(tt.requests || 0))} ${esc(t('stats.requests_word'))}</div>
    <div class="stats-kvs">
      <div class="stats-kv"><span>${esc(t('stats.tokens_in'))}</span><b>${esc(formatTokenCount(tt.tokens_in || 0))}</b></div>
      <div class="stats-kv"><span>${esc(t('stats.tokens_out'))}</span><b>${esc(formatTokenCount(tt.tokens_out || 0))}</b></div>
      <div class="stats-kv"><span>${esc(t('stats.cache_read'))}</span><b>${esc(formatTokenCount(tt.cache_read || 0))}</b></div>
      <div class="stats-kv"><span>${esc(t('stats.cache_hit'))}</span><b>${esc(cacheHit)}</b></div>
      ${tt.uncosted_events ? `<div class="stats-kv"><span>${esc(t('stats.unpriced'))}</span><b>${esc(formatInt(tt.uncosted_events))}</b></div>` : ''}
    </div>
    <div class="stats-note">${esc(t('stats.list_rates'))}</div>`);

  patchHtml($('statsChartTitle'),
    `${esc(t('stats.daily_cost'))}<em>${peak ? `${esc(t('stats.peak'))} ${esc(statsMoney(peak))}` : ''}</em>`);

  patchHtml($('statsRest'), `
    <div class="stats-cols" style="margin-top:12px">
      <div class="panel">
        <div class="panel-title">${esc(t('stats.by_model'))}</div>
        ${renderStatsRank(data.by_model, {
          valueOf: (r) => `${statsMoney(r.cost_usd)} · ${r.share}%`,
          metaOf: (r) => `${formatTokenCount(r.tokens)} · ${formatInt(r.requests)}`,
        })}
      </div>
      <div class="panel">
        <div class="panel-title">${esc(t('stats.by_project'))}</div>
        ${renderStatsRank(data.by_project, {
          valueOf: (r) => `${statsMoney(r.cost_usd)} · ${r.share}%`,
          metaOf: (r) => `${formatInt(r.requests)} ${t('stats.requests_word')}`,
        })}
      </div>
      <div class="panel">
        <div class="panel-title">${esc(t('stats.by_account'))}</div>
        ${renderStatsRank(data.by_profile, {
          valueOf: (r) => `${statsMoney(r.cost_usd)} · ${r.share}%`,
          metaOf: (r) => (r.kind ? kindLabel(r.kind) : ''),
        })}
      </div>
    </div>
    <div class="panel" style="margin-top:12px">
      <div class="panel-title">${esc(t('stats.asked_for'))}</div>
      ${renderStatsRank(data.by_requested_model, {
        valueOf: (r) => `${statsMoney(r.cost_usd)} · ${formatInt(r.requests)}`,
      })}
    </div>
    <div class="stats-cols stats-trio">
      ${renderActivityHeatmap(data.days)}
      ${renderEcoPanel(data.eco)}
      ${renderSpeechPanel(data.speech)}
    </div>
    ${began ? `<div class="stats-empty" style="padding:14px 0 0">${esc(t('stats.history_begins'))} ${esc(began)}</div>` : ''}`);

  if (chartChanged) {
    statsDestroyPlot();
    _statsChartFingerprint = chartFp;
    mountStatsChart($('statsChartHost'), data.buckets, data.series, data.granularity);
  }
}

// ---- Activity log (with clean JSON meta parsing & expandable rows) ----

const CATEGORY_COLORS = {
  rotation: '#FFB020', session: '#43C6FF', config: '#35D07F', error: '#FF5C5C',
};
const CATEGORY_ICONS = {
  rotation: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 5v6h-6"/></svg>',
  session: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="3.2"/><path d="M5 20c0-3.6 3.1-6 7-6s7 2.4 7 6"/></svg>',
  config: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
  error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 9v4m0 4h.01M10.3 3.9 2.7 17a2 2 0 0 0 1.7 3h15.2a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/></svg>',
};

function formatActivityMeta(rawMeta) {
  if (!rawMeta) return { summary: '', detail: '' };
  const trimmed = String(rawMeta).trim();
  if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
    try {
      const obj = JSON.parse(trimmed);
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
        const parts = [];
        if (obj.model) parts.push(String(obj.model));
        if (obj.status) parts.push(`HTTP ${obj.status}`);
        if (typeof obj.elapsed_s === 'number') parts.push(`${obj.elapsed_s}s`);
        if (obj.attempts && obj.max_attempts) parts.push(`try ${obj.attempts}/${obj.max_attempts}`);
        if (obj.reason && obj.reason !== 'http_error') parts.push(humanizeToken(obj.reason));
        if (obj.rid) parts.push(`rid:${obj.rid}`);
        const detail = Object.entries(obj)
          .filter(([, v]) => v !== null && v !== undefined && v !== '')
          .map(([k, v]) => `${k}: ${typeof v === 'object' ? JSON.stringify(v) : v}`)
          .join('\n');
        return { summary: parts.join(' · ') || trimmed, detail };
      }
    } catch (_) { /* not JSON */ }
  }
  return { summary: trimmed, detail: trimmed };
}

function renderActivityRow(ev, { expandable }) {
  const color = CATEGORY_COLORS[ev.category] || '#6E6E76';
  const icon = CATEGORY_ICONS[ev.category] || '';
  const fullTimestamp = new Date(ev.timestamp).toLocaleString();
  const relativeTime = formatPastRelative(ev.timestamp);
  const key = String(ev.timestamp || '');
  const meta = formatActivityMeta(ev.meta);
  const hasDetail = expandable && Boolean(meta.detail);
  const expanded = hasDetail && store.expandedActivityKeys.has(key);
  const hoverTitle = meta.detail ? `${ev.text}\n${meta.detail}` : ev.text;

  return `
    <div class="activity-row${hasDetail ? ' is-expandable' : ''}${expanded ? ' is-expanded' : ''}" data-id="${esc(key)}">
      <div class="activity-row-main">
        <span class="activity-icon" style="background:${color}22;color:${color}">${icon}</span>
        <span class="activity-time" title="${esc(fullTimestamp)}">${esc(relativeTime)}</span>
        <div class="activity-body" title="${esc(hoverTitle)}">
          <span class="activity-text">${esc(ev.text)}</span>
          ${expandable && meta.summary ? `<span class="activity-meta">${esc(meta.summary)}</span>` : ''}
        </div>
        ${hasDetail ? `<span class="activity-chevron" aria-hidden="true">${CHEVRON_SVG}</span>` : ''}
      </div>
      ${expanded ? `<pre class="activity-detail mono">${esc(meta.detail)}</pre>` : ''}
    </div>`;
}

function renderActivityFeed(el, events, { expandable }) {
  if (!el) return;
  if (!events.length) {
    patchHtml(el, `<div class="empty">${esc(t('empty.no_activity'))}</div>`);
    return;
  }
  patchHtml(el, events.map((ev) => renderActivityRow(ev, { expandable })).join(''));
}

function renderActivityFilters() {
  const el = $('activityFilters');
  if (!el) return;
  const cats = [
    { key: null, label: t('activity.filter_all'), color: null },
    { key: 'rotation', label: t('activity.category.rotation'), color: CATEGORY_COLORS.rotation },
    { key: 'session', label: t('activity.category.session'), color: CATEGORY_COLORS.session },
    { key: 'config', label: t('activity.category.config'), color: CATEGORY_COLORS.config },
    { key: 'error', label: t('activity.category.error'), color: CATEGORY_COLORS.error },
  ];
  patchHtml(el, cats.map((c) => `
    <div class="filter-chip ${store.activityFilter === c.key ? 'on' : ''}" data-filter="${c.key ?? ''}">
      ${c.color ? `<span class="dot" style="background:${c.color}"></span>` : ''}${esc(c.label)}
    </div>`).join(''));
}

function activityQueryParams() {
  const params = new URLSearchParams({ limit: '200' });
  if (store.activityFilter) params.set('category', store.activityFilter);
  const since = $('activitySince');
  const until = $('activityUntil');
  if (since && since.value) params.set('since', new Date(since.value).toISOString());
  if (until && until.value) params.set('until', new Date(until.value).toISOString());
  return params;
}

function exportActivityLog() {
  const params = activityQueryParams();
  params.delete('limit');
  window.location.href = `/api/activity/export?${params}`;
  showToast('success', t('toast.activity_exported'), '');
}

function clearActivityDateRange() {
  if ($('activitySince')) $('activitySince').value = '';
  if ($('activityUntil')) $('activityUntil').value = '';
  fetchResource('activity', { force: true, abortPrevious: true });
}

// ---- Generic custom <select> ----

function closeAllSelectPops() {
  document.querySelectorAll('.select-pop').forEach((p) => p.remove());
  document.querySelectorAll('[data-cu-select].open').forEach((s) => s.classList.remove('open'));
}

function setupSelectInput(el, options, onChange) {
  if (!el) return;
  el.dataset.cuSelect = '1';
  el._cuOptions = options;
  el._cuOnChange = onChange;
  el._cuRenderValue = () => {
    const current = el._cuOptions.find((o) => o.value === el.dataset.value) || el._cuOptions[0];
    const span = el.querySelector('.select-value');
    if (span && current) setText(span, current.label);
  };
  el._cuRenderValue();

  if (el._cuWired) return;
  el._cuWired = true;
  el.addEventListener('click', (e) => {
    e.stopPropagation();
    const isOpen = el.classList.contains('open');
    closeAllSelectPops();
    if (isOpen) return;
    el.classList.add('open');

    const pop = document.createElement('div');
    pop.className = 'select-pop';
    pop.innerHTML = el._cuOptions.map((o) =>
      `<div class="select-pop-item ${o.value === el.dataset.value ? 'sel' : ''}" data-value="${esc(o.value)}">${esc(o.label)}</div>`
    ).join('');
    pop.style.position = 'fixed';
    pop.style.right = 'auto';
    pop.style.zIndex = '1000';
    const rect = el.getBoundingClientRect();
    pop.style.minWidth = `${rect.width}px`;
    document.body.appendChild(pop);

    const popRect = pop.getBoundingClientRect();
    const left = Math.min(rect.left, window.innerWidth - popRect.width - 8);
    pop.style.left = `${Math.max(8, left)}px`;
    const fitsBelow = rect.bottom + 6 + popRect.height <= window.innerHeight - 8;
    pop.style.top = `${fitsBelow ? rect.bottom + 6 : Math.max(8, rect.top - popRect.height - 6)}px`;

    pop.addEventListener('click', (ev) => {
      const item = ev.target.closest('.select-pop-item');
      if (!item) return;
      ev.stopPropagation();
      el.dataset.value = item.dataset.value;
      el._cuRenderValue();
      closeAllSelectPops();
      el._cuOnChange(item.dataset.value);
    });
  });
}

document.addEventListener('click', () => closeAllSelectPops());

// ---- Modals: Confirm, Limit Reset, Profile Detail, Add Profile, Update, Export, Import ----

function openConfirmModal({ title, body, confirmText, actionLabel, onConfirm, hint }) {
  setText($('confirm_title'), title);
  setText($('confirm_body'), body);
  const input = $('confirm_input');
  input.value = '';
  input.style.borderColor = '';
  input.placeholder = confirmText;
  input.dataset.expected = confirmText;
  setText(document.querySelector('.confirm-hint'), hint || `${t('modal.confirm.hint_prefix')} "${confirmText}" ${t('modal.confirm.hint_suffix')}`);
  setText($('confirmActionBtn'), actionLabel);
  store.confirmCallback = onConfirm;
  openModalScrim($('confirmScrim'));
}

function closeConfirmModal() {
  closeModalScrim($('confirmScrim'));
  store.confirmCallback = null;
}

async function submitConfirmModal() {
  const input = $('confirm_input');
  if (input.value !== input.dataset.expected) {
    input.style.borderColor = 'var(--bad)';
    return;
  }
  const cb = store.confirmCallback;
  closeConfirmModal();
  if (cb) await cb();
}

// Manual usage reset confirmation modal (cedar_ember)
function openLimitResetConfirmModal(profileId, grantId) {
  const p = store.profiles.find((x) => x.id === profileId);
  if (!p) return;
  const g = (p.limit_resets || []).find((x) => x && x.id === grantId);
  if (!g || g.paused) return;

  const title = limitResetTitle(g);
  const count = (typeof g.resets_total === 'number' && g.resets_total > 0)
    ? `${g.resets_left}/${g.resets_total}`
    : t('profile.limit_reset_left').replace('{left}', g.resets_left);
  const windows = (g.clears || []).map(limitResetWindowLabel).filter(Boolean);
  if (g.gives_back_weekly) windows.push(t('profile.limit_reset_refunds_weekly'));
  const avail = limitResetAvailability(g);
  const deadline = formatResetDeadline(g.ends_at);

  const summaryRows = [
    [t('modal.limit_reset.account'), p.name],
    [t('modal.limit_reset.grant'), `${title} (${count})`],
  ];
  if (windows.length) summaryRows.push([t('modal.limit_reset.clears'), windows.join(', ')]);
  if (deadline) summaryRows.push([t('modal.limit_reset.expires'), deadline.exact]);
  summaryRows.push([t('modal.limit_reset.grant_id'), g.id]);

  $('lr_confirm_summary').innerHTML = summaryRows.map(([k, v], idx) => `
    <div class="limit-reset-summary-row">
      <span class="limit-reset-summary-k">${esc(k)}</span>
      <span class="limit-reset-summary-v${idx === summaryRows.length - 1 ? ' mono' : ''}">${esc(v)}</span>
    </div>`).join('');

  const warnEl = $('lr_confirm_warn');
  if (!avail.ready) {
    warnEl.textContent = t('modal.limit_reset.not_ready_warn').replace('{status}', avail.text);
    warnEl.hidden = false;
  } else {
    warnEl.textContent = '';
    warnEl.hidden = true;
  }

  const applyBtn = $('lrConfirmApplyBtn');
  const cancelBtn = $('lrConfirmCancelBtn');
  applyBtn.disabled = false;
  cancelBtn.disabled = false;
  applyBtn.textContent = t('modal.limit_reset.confirm_btn');

  store.pendingLimitReset = { profileId: p.id, profileName: p.name, grantId: g.id, grantTitle: title };
  store.limitResetInFlight = false;
  openModalScrim($('limitResetConfirmScrim'));
}

function closeLimitResetConfirmModal() {
  if (store.limitResetInFlight) return;
  closeModalScrim($('limitResetConfirmScrim'));
  store.pendingLimitReset = null;
}

async function submitLimitResetConfirmModal() {
  if (!store.pendingLimitReset || store.limitResetInFlight) return;
  const { profileId, profileName, grantId, grantTitle } = store.pendingLimitReset;
  const applyBtn = $('lrConfirmApplyBtn');
  const cancelBtn = $('lrConfirmCancelBtn');
  store.limitResetInFlight = true;
  applyBtn.disabled = true;
  cancelBtn.disabled = true;
  applyBtn.textContent = t('modal.limit_reset.applying');

  try {
    const res = await api(`/api/profiles/${encodeURIComponent(profileId)}/limit-reset`, {
      method: 'POST',
      body: JSON.stringify({ grant_id: grantId, confirmed: true }),
    });
    store.limitResetInFlight = false;
    closeLimitResetConfirmModal();

    if (res.ok || res.result === 'reset') {
      const cleared = (res.cleared || []).map(limitResetWindowLabel).filter(Boolean);
      const subParts = [profileName, grantTitle];
      if (cleared.length) subParts.push(t('profile.limit_reset_clears').replace('{windows}', cleared.join(', ')));
      showToast('success', t('toast.limit_reset.applied'), subParts.join(' · '));
    } else if (res.result === 'not_limited') {
      showToast('warn', t('toast.limit_reset.not_limited'), t('toast.limit_reset.not_limited_sub').replace('{name}', profileName));
    } else if (res.result === 'already_used') {
      showToast('warn', t('toast.limit_reset.already_used'), `${profileName} · ${grantTitle}`);
    } else if (res.result === 'cooldown') {
      const until = res.cooldown_until ? formatResetDeadline(res.cooldown_until)?.exact : null;
      showToast('warn', t('toast.limit_reset.cooldown'), until ? `${profileName} · ${until}` : profileName);
    } else {
      const detail = [res.result, res.reason, res.message].filter(Boolean).join(' · ');
      showToast('error', t('toast.limit_reset.failed'), detail || profileName);
    }
    await refreshProfilesAndStatus();
  } catch (err) {
    store.limitResetInFlight = false;
    closeLimitResetConfirmModal();
    showToast('error', t('toast.limit_reset.failed'), err.message || profileName);
  }
}

// Profile Detail modal
function renderProfileDetailUsage(p = store.profiles.find((x) => x.id === store.openDetailProfileId)) {
  if (!p || p.kind === 'api') return;
  const has5h = p.usage_5h_percent !== null && p.usage_5h_percent !== undefined;
  const has7d = p.usage_7d_percent !== null && p.usage_7d_percent !== undefined;
  const barGroup = (label, pct, has, threshold, resetAt) =>
    renderUsageBar(label, pct, has, threshold, barColor(p.status_word, pct, threshold), resetAt);
  patchHtml(
    $('pd_bars'),
    (checksPrimaryLimit(p) ? barGroup(usageWindowLabel(p.usage_window_label, primaryWindowFallbackKey(p)), p.usage_5h_percent, has5h, p.switch_threshold, p.usage_5h_resets_at) : '')
    + (has7d ? barGroup(usageWindowLabel(p.usage_window_label_7d, secondaryWindowFallbackKey(p)), p.usage_7d_percent, has7d, p.weekly_switch_threshold, p.usage_7d_resets_at) : '')
    + modelUsageBars(p)
    + ((p.model_usage || []).length ? `<div class="field-sub">${esc(t('profile.model_window_note'))}</div>` : '')
    + limitResetsBlock(p, { showHeading: true, fullTitles: true })
    + creditsDetailLine(p)
  );
}

function setForcedSubagentsToggle(prefix, on) {
  const toggle = $(`${prefix}_forced_subagents_toggle`);
  const warning = $(`${prefix}_forced_subagents_warning`);
  if (!toggle) return;
  setToggleState(toggle, on);
  if (warning) warning.hidden = !on;
}

function renderTagRow(elId, selected, onSelect) {
  const el = $(elId);
  if (!el) return;
  el.innerHTML = TAG_COLORS.map((c) =>
    `<button type="button" class="tag-dot ${c === selected ? 'sel' : ''}" style="background:${c}" data-color="${c}" aria-label="${c}"></button>`
  ).join('');
  el._cuOnTagSelect = onSelect;
  if (el._cuTagWired) return;
  el._cuTagWired = true;
  el.addEventListener('click', (e) => {
    const dot = e.target.closest('.tag-dot');
    if (!dot || !el._cuOnTagSelect) return;
    el._cuOnTagSelect(dot.dataset.color);
  });
}

function renderAddProfileTagRow() {
  renderTagRow('f_tag_row', store.addTagColor, (color) => {
    store.addTagColor = store.addTagColor === color ? null : color;
    renderAddProfileTagRow();
  });
}

function renderDetailTagRow() {
  renderTagRow('pd_tag_row', store.detailTagColor, (color) => {
    store.detailTagColor = store.detailTagColor === color ? null : color;
    renderDetailTagRow();
  });
}

function openProfileDetailModal(profileId) {
  const p = store.profiles.find((x) => x.id === profileId);
  if (!p) return;
  store.openDetailProfileId = profileId;

  const pdIcon = $('pd_icon');
  pdIcon.innerHTML = kindIcon(p);
  pdIcon.classList.toggle('has-tag', Boolean(p.tag_color));
  pdIcon.classList.toggle('kind-codex', p.kind === 'codex');
  pdIcon.style.setProperty('--tag-color', p.tag_color || '');
  $('pd_name').firstChild.textContent = `${p.name} `;
  $('pd_name_input').value = p.name;

  const statusTag = $('pd_status_tag');
  if (p.enabled && p.status_word !== 'healthy') {
    statusTag.textContent = statusLabel(p.status_word);
    statusTag.style.display = '';
  } else {
    statusTag.style.display = 'none';
  }
  setText($('pd_sub'), `${oauthKindLabel(p)} · ${t('profile.priority')} ${p.priority}`);

  const isApi = p.kind === 'api';
  const isCodex = p.kind === 'codex';
  const codexIsApiKey = isCodex && p.auth_mode === 'api_key';

  $('pd_api_fields').style.display = isApi ? '' : 'none';
  $('pd_base_url_input').value = p.base_url || '';
  $('pd_force_model_input').value = p.force_model || '';
  $('pd_default_model_input').value = p.default_model || '';
  $('pd_credential_input').value = '';
  $('pd_budget_input').value = p.monthly_budget_cap != null ? p.monthly_budget_cap.toFixed(2) : '';

  $('pd_codex_fields').style.display = isCodex ? '' : 'none';
  if (isCodex) loadCodexMapping();
  $('pd_codex_base_url_wrap').style.display = codexIsApiKey ? '' : 'none';
  $('pd_codex_credential_wrap').style.display = codexIsApiKey ? '' : 'none';
  $('pd_codex_home_row').style.display = (isCodex && p.auth_mode === 'chatgpt_subscription') ? '' : 'none';
  if (isCodex) {
    $('pd_codex_base_url_input').value = p.base_url || '';
    $('pd_codex_credential_input').value = '';
    setText($('pd_codex_home_display'), p.codex_home || '—');
    $('pd_codex_home_display').title = p.codex_home || '';
    const modelSelect = $('pd_codex_model');
    modelSelect.dataset.value = p.codex_model || '';
    modelSelect._cuRenderValue();
    updateCodexModelHelp('pd');
    const reasoningSelect = $('pd_codex_reasoning');
    reasoningSelect.dataset.value = p.codex_reasoning_effort || '';
    reasoningSelect._cuRenderValue();
  }

  $('pd_bars').style.display = isApi ? 'none' : '';
  $('pd_api_usage').style.display = isApi ? '' : 'none';
  $('pd_threshold_row_oauth').style.display = isApi || !checksPrimaryLimit(p) ? 'none' : '';
  $('pd_five_hour_check_row').style.display = p.kind === 'oauth' ? '' : 'none';
  setToggleState($('pd_five_hour_check_toggle'), checksPrimaryLimit(p));
  $('pd_weekly_threshold_row').style.display = isApi ? 'none' : '';
  $('pd_threshold_row_api').style.display = isApi ? '' : 'none';

  if (isApi) {
    const tokensRow = p.token_threshold
      ? renderTokenBudgetBar(
        t('profile.tokens_used'), p.tokens_total, p.token_threshold,
        barColor(p.status_word, Math.min(100, (p.tokens_total / p.token_threshold) * 100), 100)
      )
      : `<div class="field-row" style="padding:0;border:none;">
          <div class="field-text"><div class="field-title">${esc(t('profile.tokens_used'))}</div></div>
          <div class="mono-num">${esc(formatTokenCount(p.tokens_total))}</div>
        </div>`;
    patchHtml($('pd_api_usage'), `
      ${tokensRow}
      <div class="field-row" style="padding:0;border:none;">
        <div class="field-text"><div class="field-title">${esc(t('profile.cost_estimated'))}</div></div>
        <div class="mono-num">${p.cost_usd_total !== null ? statsMoney(p.cost_usd_total) : '—'}</div>
      </div>`);
    $('pd_token_threshold_input').value = p.token_threshold != null ? p.token_threshold : '';
  } else {
    renderProfileDetailUsage(p);
    setText($('pd_threshold_val'), String(p.switch_threshold));
    setText($('pd_weekly_threshold_val'), String(p.weekly_switch_threshold));
  }

  setText($('pd_priority_val'), String(p.priority));
  setToggleState($('pd_automatic_toggle'), Boolean(p.automatic));
  setForcedSubagentsToggle('pd', Boolean(p.forced_for_subagents));
  const leaveFableRow = $('pd_leave_fable_row');
  if (leaveFableRow) {
    leaveFableRow.style.display = isApi ? 'none' : '';
    setToggleState($('pd_leave_fable_toggle'), Boolean(p.leave_on_fable_limit));
  }
  setText($('pd_automatic_sub'), p.automatic ? t('profiles.automatic_on_sub') : t('profiles.automatic_off_sub'));
  store.detailTagColor = p.tag_color || null;
  renderDetailTagRow();
  openModalScrim($('profileDetailScrim'));
}

function closeProfileDetailModal() {
  closeModalScrim($('profileDetailScrim'));
  store.openDetailProfileId = null;
}

async function saveProfileDetail() {
  if (!store.openDetailProfileId) return;
  const p = store.profiles.find((x) => x.id === store.openDetailProfileId);
  if (!p) return;
  const name = $('pd_name_input').value.trim();
  if (!name) {
    showToast('error', t('toast.profile_name_required'), '');
    return;
  }
  const isApi = p.kind === 'api';
  const isCodex = p.kind === 'codex';
  const codexIsApiKey = isCodex && p.auth_mode === 'api_key';
  const payload = {
    name,
    priority: Number($('pd_priority_val').textContent),
    automatic: !$('pd_automatic_toggle').classList.contains('off'),
    forced_for_subagents: !$('pd_forced_subagents_toggle').classList.contains('off'),
    tag_color: store.detailTagColor,
  };
  const leaveFableToggle = $('pd_leave_fable_toggle');
  if (leaveFableToggle && !isModelLanesMode()) {
    payload.leave_on_fable_limit = !leaveFableToggle.classList.contains('off');
  }
  if (isApi) {
    const rawThreshold = $('pd_token_threshold_input').value.trim();
    payload.token_threshold = rawThreshold === '' ? null : Number(rawThreshold);
    payload.base_url = $('pd_base_url_input').value.trim() || null;
    payload.force_model = $('pd_force_model_input').value.trim() || null;
    payload.default_model = $('pd_default_model_input').value.trim() || null;
    const rawBudget = $('pd_budget_input').value.replace(/[^0-9.]/g, '');
    payload.monthly_budget_cap = rawBudget === '' ? null : Number(rawBudget);
  } else {
    payload.switch_threshold = Number($('pd_threshold_val').textContent);
    payload.weekly_switch_threshold = Number($('pd_weekly_threshold_val').textContent);
  }
  if (p.kind === 'oauth') {
    payload.check_five_hour_limit = !$('pd_five_hour_check_toggle').classList.contains('off');
  }
  if (isCodex) {
    payload.codex_model = $('pd_codex_model').dataset.value || null;
    payload.codex_reasoning_effort = $('pd_codex_reasoning').dataset.value || null;
    if (codexIsApiKey) payload.base_url = $('pd_codex_base_url_input').value.trim() || null;
  }

  try {
    await api(`/api/profiles/${store.openDetailProfileId}`, { method: 'PATCH', body: JSON.stringify(payload) });
  } catch (e) {
    showToast('error', t('toast.profile_save_failed'), e.message);
    return;
  }

  const newCredential = isApi ? $('pd_credential_input').value.trim()
    : codexIsApiKey ? $('pd_codex_credential_input').value.trim() : '';
  if (newCredential) {
    try {
      await api(`/api/profiles/${store.openDetailProfileId}/credential`, {
        method: 'POST',
        body: JSON.stringify({ credential: newCredential }),
      });
    } catch (e) {
      showToast('error', t('toast.credential_update_failed'), e.message);
      return;
    }
  }

  showToast('success', t('toast.profile_saved'), '');
  closeProfileDetailModal();
  await refreshProfilesAndStatus();
}

function removeProfileFromDetail() {
  const p = store.profiles.find((x) => x.id === store.openDetailProfileId);
  if (!p) return;
  closeProfileDetailModal();
  openConfirmModal({
    title: `${t('modal.confirm.remove_title_prefix')} "${p.name}"?`,
    body: t('modal.confirm.remove_body'),
    confirmText: p.name,
    actionLabel: t('profile.remove'),
    onConfirm: async () => {
      await api(`/api/profiles/${p.id}`, { method: 'DELETE' });
      showToast('success', t('toast.profile_removed'), p.name);
      await refreshProfilesAndStatus();
    },
  });
}

// Add Profile modal
function selectAddType(type) {
  store.addType = type;
  document.querySelectorAll('.type-card').forEach((card) => card.classList.toggle('sel', card.dataset.typeCard === type));
  $('importPane').style.display = type === 'import' ? '' : 'none';
  $('oauthAddAccountPane').style.display = type === 'oauth' ? '' : 'none';
  $('f_codex_authmode_wrap').style.display = type === 'codex' ? '' : 'none';

  const codexChatgpt = type === 'codex' && store.addCodexAuthMode === 'chatgpt_subscription';
  const codexApiKey = type === 'codex' && store.addCodexAuthMode === 'api_key';
  $('codexAddAccountPane').style.display = codexChatgpt ? '' : 'none';
  $('manualPane').style.display = (type === 'api' || codexApiKey) ? '' : 'none';
  $('f_base_url_wrap').style.display = type === 'api' ? '' : 'none';
  $('f_codex_base_url_wrap').style.display = codexApiKey ? '' : 'none';
  $('f_authmode_wrap').style.display = type === 'api' ? '' : 'none';
  $('f_credential_wrap').style.display = type === 'api' ? '' : 'none';
  $('f_codex_credential_wrap').style.display = codexApiKey ? '' : 'none';
  $('f_default_model_wrap').style.display = type === 'api' ? '' : 'none';
  $('f_force_model_wrap').style.display = type === 'api' ? '' : 'none';
  $('f_budget_wrap').style.display = type === 'api' ? '' : 'none';
  $('f_codex_model_wrap').style.display = type === 'codex' ? '' : 'none';
  $('f_codex_mapping_wrap').style.display = type === 'codex' ? '' : 'none';
  if (type === 'codex') loadCodexMapping();
  $('f_threshold_wrap').style.display = type === 'api' ? 'none' : '';
  $('f_weekly_threshold_wrap').style.display = type === 'api' ? 'none' : '';
  $('f_token_threshold_wrap').style.display = type === 'api' ? '' : 'none';
  const leaveFableWrap = $('f_leave_fable_wrap');
  if (leaveFableWrap) leaveFableWrap.style.display = type === 'api' ? 'none' : '';
  $('saveBtn').style.display = (type === 'import' || type === 'oauth' || codexChatgpt) ? 'none' : '';
}

function openAddModal() {
  openModalScrim($('scrim'));
  selectAddType('oauth');
  ['f_name', 'f_base_url', 'f_credential', 'f_codex_base_url', 'f_codex_credential',
    'f_default_model', 'f_force_model', 'f_budget', 'f_token_threshold'].forEach((id) => {
    const el = $(id);
    if (el) el.value = '';
  });
  setText($('f_threshold_val'), '98');
  setText($('f_weekly_threshold_val'), '98');
  $('f_codex_model').dataset.value = '';
  $('f_codex_model')._cuRenderValue();
  updateCodexModelHelp('f');
  $('f_codex_reasoning').dataset.value = '';
  $('f_codex_reasoning')._cuRenderValue();
  store.addCodexAuthMode = 'chatgpt_subscription';
  document.querySelectorAll('.seg-btn[data-codex-auth-mode]').forEach((b) => {
    b.classList.toggle('on', b.dataset.codexAuthMode === 'chatgpt_subscription');
  });
  const nextPriority = store.profiles.length ? Math.max(...store.profiles.map((p) => p.priority)) + 1 : 1;
  setText($('f_priority_val'), String(nextPriority));
  store.addAuthMode = 'api_key';
  document.querySelectorAll('.seg-btn[data-auth-mode]').forEach((b) => {
    b.classList.toggle('on', b.dataset.authMode === 'api_key');
  });
  store.addTagColor = null;
  renderAddProfileTagRow();
  setToggleState($('f_automatic_toggle'), true);
  setForcedSubagentsToggle('f', false);
  if ($('f_leave_fable_toggle')) setToggleState($('f_leave_fable_toggle'), false);
  $('advancedBody').classList.add('open');
  $('advancedToggle').classList.add('open');
  $('importStatus').style.display = 'none';
}

function closeAddModal() {
  closeModalScrim($('scrim'));
  $('f_error').style.display = 'none';
}

async function submitProfile() {
  if (store.addType === 'import') {
    await importCurrentLogin();
    return;
  }
  const kind = store.addType === 'api' ? 'api' : store.addType === 'codex' ? 'codex' : 'oauth';
  const payload = {
    name: $('f_name').value,
    kind,
    credential: kind === 'codex' ? $('f_codex_credential').value : $('f_credential').value,
    switch_threshold: Number($('f_threshold_val').textContent),
    weekly_switch_threshold: Number($('f_weekly_threshold_val').textContent),
    priority: Number($('f_priority_val').textContent),
    automatic: !$('f_automatic_toggle').classList.contains('off'),
    forced_for_subagents: !$('f_forced_subagents_toggle').classList.contains('off'),
  };
  const leaveFableToggle = $('f_leave_fable_toggle');
  if (leaveFableToggle && !isModelLanesMode()) {
    payload.leave_on_fable_limit = !leaveFableToggle.classList.contains('off');
  }
  if (store.addTagColor) payload.tag_color = store.addTagColor;
  if (kind === 'api') {
    const bu = $('f_base_url').value;
    if (bu) payload.base_url = bu;
    payload.auth_mode = store.addAuthMode;
    const model = $('f_default_model').value.trim();
    if (model) payload.default_model = model;
    const forced = $('f_force_model').value.trim();
    if (forced) payload.force_model = forced;
    const budgetRaw = $('f_budget').value.replace(/[^0-9.]/g, '');
    if (budgetRaw) payload.monthly_budget_cap = Number(budgetRaw);
    const tokenThresholdRaw = $('f_token_threshold').value.trim();
    if (tokenThresholdRaw) payload.token_threshold = Math.round(Number(tokenThresholdRaw));
  }
  if (kind === 'codex') {
    payload.auth_mode = 'api_key';
    const bu = $('f_codex_base_url').value;
    if (bu) payload.base_url = bu;
    const model = $('f_codex_model').dataset.value;
    if (model) payload.codex_model = model;
    const effort = $('f_codex_reasoning').dataset.value;
    if (effort) payload.codex_reasoning_effort = effort;
  }

  const errEl = $('f_error');
  try {
    await api('/api/profiles', { method: 'POST', body: JSON.stringify(payload) });
    closeAddModal();
    await refreshProfilesAndStatus();
  } catch (e) {
    errEl.textContent = e.message;
    errEl.style.display = '';
  }
}

async function importCurrentLogin() {
  const statusEl = $('importStatus');
  statusEl.style.display = '';
  statusEl.className = 'import-status';
  statusEl.textContent = 'Looking for a Claude Code login on this machine…';
  try {
    const result = await api('/api/import-claude-code', { method: 'POST', body: '{}' });
    statusEl.className = 'import-status ok';
    statusEl.textContent = `Imported ${result.account.email || result.profile.name}${result.account.org_name ? ' · ' + result.account.org_name : ''}.`;
    await refreshProfilesAndStatus();
    setTimeout(closeAddModal, 900);
  } catch (e) {
    statusEl.className = 'import-status err';
    statusEl.textContent = e.message;
  }
}

// ---- Settings, updates, parity, export & import ----

const UPDATE_MODE_OPTIONS = () => [
  { value: 'auto_install', label: t('settings.updates.mode_auto_install') },
  { value: 'auto_download', label: t('settings.updates.mode_auto_download') },
  { value: 'manual', label: t('settings.updates.mode_manual') },
];

function renderUpdateState(state) {
  store.update = state;
  const installed = $('updateInstalledVersion');
  const latest = $('updateLatestVersion');
  const sub = $('updateLatestSub');
  if (!installed || !latest || !sub) return;

  if (state.current_version) setText(installed, state.current_version);
  const available = state.available;
  if (available) setText(latest, available.version);
  else if (state.checked_at && state.current_version && state.action !== 'no_releases') {
    setText(latest, state.current_version);
  }

  let key = 'settings.updates.never_checked';
  if (state.error) key = null;
  else if (available && state.action === 'downloaded') key = 'settings.updates.downloaded';
  else if (available) key = 'settings.updates.available';
  else if (state.action === 'no_releases') key = 'settings.updates.no_releases';
  else if (state.checked_at) key = 'settings.updates.up_to_date';
  setText(sub, key ? t(key) : state.error);
  sub.style.color = state.error ? 'var(--bad)' : '';
  latest.style.color = available ? 'var(--warn)' : '';

  const installBtn = $('updateInstallBtn');
  if (installBtn) {
    const knownUpToDate = Boolean(state.checked_at) && !available && !state.error;
    installBtn.classList.toggle('btn-disabled', knownUpToDate);
  }
}

async function refreshUpdateState() {
  try {
    renderUpdateState(await api('/api/update'));
  } catch (_) { /* keep existing display */ }
}

function closeUpdateModal() {
  closeModalScrim($('updateScrim'));
}

function _updateModalPhase(phase, { title, sub } = {}) {
  $('updateModalLoading').style.display = phase === 'loading' ? '' : 'none';
  $('updateModalResult').style.display = phase === 'loading' ? 'none' : '';
  if (title) setText(document.querySelector('#updateScrim .modal-title'), title);
  if (sub !== undefined) setText($('updateModalSub'), sub);
}

async function runUpdateCheckModal() {
  openModalScrim($('updateScrim'));
  $('updateModalError').style.display = 'none';
  $('updateModalInstallBtn').style.display = 'none';
  $('updateModalNotesWrap').style.display = 'none';
  _updateModalPhase('loading', { title: t('modal.update.title'), sub: t('modal.update.checking') });

  let state;
  try {
    state = await api('/api/update/check', { method: 'POST' });
  } catch (e) {
    _updateModalPhase('result', { title: t('modal.update.failed'), sub: '' });
    $('updateModalError').textContent = String(e.message || e);
    $('updateModalError').style.display = '';
    return;
  }

  renderUpdateState(state);
  setText($('updateModalInstalled'), state.current_version || '—');

  if (state.error) {
    _updateModalPhase('result', { title: t('modal.update.failed'), sub: '' });
    $('updateModalLatestRow').style.display = 'none';
    $('updateModalError').textContent = state.error;
    $('updateModalError').style.display = '';
    return;
  }

  const available = state.available;
  $('updateModalLatestRow').style.display = available ? '' : 'none';
  if (!available) {
    const nothingPublished = state.action === 'no_releases';
    _updateModalPhase('result', {
      title: t(nothingPublished ? 'modal.update.no_releases' : 'modal.update.up_to_date'),
      sub: nothingPublished ? '' : t('modal.update.up_to_date_sub'),
    });
    return;
  }

  setText($('updateModalLatest'), available.version);
  if (available.notes) {
    setText($('updateModalNotes'), available.notes);
    $('updateModalNotesWrap').style.display = '';
  }
  $('updateModalInstallBtn').style.display = '';
  _updateModalPhase('result', { title: t('modal.update.available'), sub: '' });
}

async function runUpdateInstall() {
  openModalScrim($('updateScrim'));
  $('updateModalError').style.display = 'none';
  $('updateModalInstallBtn').style.display = 'none';
  _updateModalPhase('loading', { title: t('modal.update.installing'), sub: t('modal.update.installing_sub') });
  try {
    const res = await api('/api/update/install', { method: 'POST', body: JSON.stringify({ force: true }) });
    if (res.installed) {
      _updateModalPhase('result', { title: t('modal.update.installed'), sub: t('modal.update.installed_sub') });
      showToast('success', t('toast.update_installed'), t('toast.update_installed_sub'));
      reloadWhenRestarted();
      return;
    }
    _updateModalPhase('result', { title: t('modal.update.up_to_date'), sub: t('modal.update.up_to_date_sub') });
  } catch (e) {
    _updateModalPhase('result', { title: t('modal.update.failed'), sub: '' });
    $('updateModalError').textContent = String(e.message || e);
    $('updateModalError').style.display = '';
  }
  await refreshUpdateState();
}

function setSettingsLoadFailed(error) {
  const banner = $('settingsLoadError');
  const body = $('view-settings');
  if (banner) {
    banner.style.display = error ? '' : 'none';
    const detail = banner.querySelector('.settings-error-detail');
    if (detail) setText(detail, error ? (error.message || String(error)) : '');
  }
  if (body) body.classList.toggle('settings-unreadable', Boolean(error));
}

const NOTIF_ROWS = [
  { field: 'notify_update_available', key: 'settings.notifications.update_available', icon: '<path d="M12 15V3m0 12-4-4m4 4 4-4"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>' },
  { field: 'notify_approaching_threshold', key: 'settings.notifications.approaching_threshold', icon: '<path d="M12 9v4m0 4h.01M10.3 3.9 2.7 17a2 2 0 0 0 1.7 3h15.2a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/>' },
  { field: 'notify_rotated', key: 'settings.notifications.rotated', icon: '<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 5v6h-6"/>' },
  { field: 'notify_quota_reset', key: 'settings.notifications.quota_reset', icon: '<path d="M12 8v4m0 4h.01"/><circle cx="12" cy="12" r="9"/>' },
  { field: 'notify_needs_attention', key: 'settings.notifications.needs_attention', icon: '<circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/>' },
];

function renderNotifList(settings = store.settings) {
  if (settings) store.settings = settings;
  const el = $('notifList');
  if (!el || !store.settings) return;
  patchHtml(el, NOTIF_ROWS.map((row) => `
    <div class="notif-row" data-id="${row.field}">
      <div class="notif-text">
        <div class="notif-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${row.icon}</svg></div>
        <span class="field-title">${esc(t(row.key))}</span>
        ${row.field === 'notify_needs_attention' ? `<span class="field-sub" style="margin-left:2px;">${esc(t('settings.notifications.needs_attention_sub'))}</span>` : ''}
      </div>
      <div class="toggle ${store.settings[row.field] ? '' : 'off'} notif-toggle" data-field="${row.field}"><div class="toggle-knob"></div></div>
    </div>`).join(''));
}

async function patchSettingToggle(el, field, next) {
  try {
    await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ [field]: next }) });
    setToggleState(el, next);
    if (store.settings) store.settings[field] = next;
    return true;
  } catch (err) {
    showToast('error', t('toast.settings_save_failed'), err.message);
    return false;
  }
}

async function refreshCodexCreditsVisibility() {
  const section = $('codexCreditsSection');
  if (!section) return;
  if (!store.profilesLoaded) {
    await fetchResource('profiles', { force: true });
  }
  section.style.display = store.profiles.some((p) => p.kind === 'codex') ? '' : 'none';
}

function renderContext1mVerdict(preview) {
  store.context1mPreview = preview;
  const el = $('context1mVerdict');
  if (!el) return;
  if (!preview) { el.style.display = 'none'; return; }
  const key = `settings.context1m.verdict.${preview.reason}`;
  const text = t(key);
  el.style.display = '';
  el.classList.toggle('is-on', preview.enabled === true);
  el.classList.toggle('is-off', preview.enabled === false);
  const lines = [text === key ? t('settings.context1m.verdict.unknown') : text];
  const guardProfiles = (preview.guard && Array.isArray(preview.guard.profiles)) ? preview.guard.profiles : [];
  for (const g of guardProfiles) {
    const models = (g.models || []).join('/');
    const budgetK = Math.floor((g.budget || 0) / 1000);
    lines.push(t('settings.context1m.guard_line')
      .replace('{name}', g.name || g.id || '')
      .replace('{budget}', String(budgetK))
      .replace('{models}', models));
    if (g.assumed) {
      lines.push(t('settings.context1m.guard_assumed')
        .replace('{name}', g.name || g.id || '')
        .replace('{models}', models));
    }
  }
  patchHtml(el, lines.map((line) => `<div>${esc(line)}</div>`).join(''));
}

function renderProcessStats() {
  const p = store.process;
  if (!p) return;
  setText($('processPidValue'), String(p.pid));
  setText($('processMemoryValue'), `${p.memory_mb.toFixed(1)} MB`);
  setText($('processUptimeValue'), formatDuration(p.uptime_seconds));
  const restartBtn = $('restartProcessBtn');
  const restartSub = $('processRestartSub');
  if (restartBtn) {
    restartBtn.classList.toggle('btn-disabled', !p.installed_as_service);
    if (restartSub) {
      setText(restartSub, p.installed_as_service
        ? t('settings.process.restart_sub')
        : t('settings.process.restart_unavailable_sub'));
    }
  }
}

async function loadDaemonServiceStatus() {
  const toggle = $('autostartToggle');
  const sub = $('daemonStatusSub');
  try {
    const s = await api('/api/service');
    store.service = s;
    setToggleState(toggle, Boolean(s.installed));
    const uptime = store.status ? formatDuration(store.status.uptime_seconds) : '';
    const host = window.location.host || 'claude.unlimited:4317';
    let statusText = `up ${uptime} · listening on ${host}`;
    if (s.installed) statusText += s.running ? ' · installed (auto-start on login)' : ' · installed (not running via service)';
    if (sub) setText(sub, statusText);
  } catch (_) {
    if (sub) setText(sub, '');
  }
}

async function loadPlaceholderToken() {
  try {
    const { token } = await api('/api/placeholder-token');
    store.placeholderToken = token;
    setText($('placeholderTokenLine'), token);
  } catch (_) { /* leave placeholder */ }
}

async function loadSettings() {
  try {
    const payload = await api('/api/settings');
    const settings = payload.settings;
    store.settings = settings;
    const updateSelect = $('updateModeSelect');
    if (updateSelect) {
      updateSelect.dataset.value = settings.update_mode;
      updateSelect._cuOptions = UPDATE_MODE_OPTIONS();
      updateSelect._cuRenderValue();
    }
    setToggleState($('notifMasterToggle'), settings.notifications_enabled);
    setToggleState($('distributeDefaultToggle'), settings.distribute_sessions_default);
    setToggleState($('usageFreshToggle'), settings.keep_usage_fresh);
    setToggleState($('codexSpendCreditsToggle'), settings.codex_spend_credits);
    setToggleState($('returnPreferredToggle'), settings.return_to_preferred);
    if ($('fableLimitAllToggle')) setToggleState($('fableLimitAllToggle'), settings.fable_limit_all_profiles);
    refreshCodexCreditsVisibility();
    renderNotifList(settings);

    const context1m = settings.context_1m || 'force_1m';
    document.querySelectorAll('#context1mRow .seg-btn').forEach((b) => b.classList.toggle('on', b.dataset.context1m === context1m));
    renderContext1mVerdict(payload.context_1m_preview);

    const ecoTier = settings.eco_tier || 'off';
    document.querySelectorAll('#ecoTierRow .seg-btn').forEach((b) => b.classList.toggle('on', b.dataset.eco === ecoTier));

    const speechLevel = settings.speech_level || 'off';
    document.querySelectorAll('#speechLevelRow .seg-btn').forEach((b) => b.classList.toggle('on', b.dataset.speech === speechLevel));

    refreshUpdateState();
    setSettingsLoadFailed(null);
  } catch (e) {
    setSettingsLoadFailed(e);
  }

  await Promise.all([
    loadDaemonServiceStatus(),
    fetchResource('process', { force: true }),
    loadPlaceholderToken(),
  ]);
  setText($('hostsLine'), '127.0.0.1  claude.unlimited');
  const shellLine = $('shellLine');
  if (shellLine) {
    const token = store.placeholderToken || $('placeholderTokenLine')?.textContent || '';
    setText(
      shellLine,
      `export ANTHROPIC_BASE_URL="http://${window.location.host || '127.0.0.1:4317'}"\nexport ANTHROPIC_AUTH_TOKEN="${token}"`
    );
  }
}

// ---- Models parity & Codex mapping (zero hardcoded model ids) ----

function codexEffortLabel(effort) {
  return effort === 'none' ? t('settings.parity.effort_none') : effort;
}

const CODEX_MODEL_OPTIONS = () => [
  { value: '', label: t('modal.add_profile.automatic_option') },
  ...store.selectableModels.map((m) => ({ value: m, label: m })),
];

const CODEX_REASONING_OPTIONS = () => [
  { value: '', label: t('modal.add_profile.automatic_option') },
  ...store.reasoningEfforts.map((e) => ({ value: e, label: codexEffortLabel(e) })),
];

function refreshCodexSelectOptions() {
  ['f_codex_model', 'pd_codex_model'].forEach((id) => {
    const el = $(id);
    if (el && el._cuRenderValue) { el._cuOptions = CODEX_MODEL_OPTIONS(); el._cuRenderValue(); }
  });
  ['f_codex_reasoning', 'pd_codex_reasoning'].forEach((id) => {
    const el = $(id);
    if (el && el._cuRenderValue) { el._cuOptions = CODEX_REASONING_OPTIONS(); el._cuRenderValue(); }
  });
}

function updateCodexModelHelp(prefix) {
  const help = $(`${prefix}_codex_model_help`);
  const select = $(`${prefix}_codex_model`);
  if (!help || !select) return;
  const model = select.dataset.value;
  help.innerHTML = model
    ? `${esc(t('modal.add_profile.codex_model_help_manual_prefix'))} <code class="mono">${esc(model)}</code> ${esc(t('modal.add_profile.codex_model_help_manual_suffix'))}`
    : esc(t('modal.add_profile.codex_model_help_auto'));
}

function _claudeModelOptionsFor(current) {
  const opts = store.parityMeta.claude_selectable.map((m) => ({ value: m.id, label: m.label }));
  if (current && !opts.some((o) => o.value === current)) opts.unshift({ value: current, label: current });
  return opts;
}

function _codexModelOptionsFor(current) {
  const opts = store.selectableModels.map((m) => ({ value: m, label: m }));
  if (current && !opts.some((o) => o.value === current)) opts.unshift({ value: current, label: current });
  return opts;
}

function _codexEffortOptions() {
  return store.reasoningEfforts.map((e) => ({ value: e, label: codexEffortLabel(e) }));
}

function _claudeEffortOptions() {
  return [
    { value: '', label: t('modal.add_profile.automatic_option') },
    ...store.parityMeta.claude_efforts.map((e) => ({ value: e, label: e })),
  ];
}

function collectParity() {
  return store.parityRows
    .filter((r) => r.claude_model)
    .map((r) => {
      const entry = { claude_model: r.claude_model, model: r.model, effort: r.effort };
      if (r.claude_effort) entry.claude_effort = r.claude_effort;
      return entry;
    });
}

function _baseId(id) {
  return (id || '').replace(/-(\d{8}|\d{4}-\d{2}-\d{2})$/, '');
}

function renderParityBanner() {
  const banner = $('parityNewBanner');
  const sub = $('parityNewBannerSub');
  if (!banner || !sub) return;
  const n = store.parityUnmapped.length;
  banner.style.display = n ? '' : 'none';
  if (!n) return;
  const names = store.parityUnmapped.map((m) => m.claude_label || m.claude_model).join(', ');
  setText(sub, t(n === 1 ? 'settings.parity.new_sub_one' : 'settings.parity.new_sub_many')
    .replace('{n}', String(n)).replace('{names}', names));
}

function renderParityRows() {
  const body = $('parityRows');
  if (!body) return;
  const sel = (id, val) => `<div class="select-input" id="${id}" data-value="${esc(val || '')}"><span class="select-value"></span>${CHEVRON_SVG}</div>`;
  body.innerHTML = store.parityRows.map((r, i) => `
    <tr>
      <td>${sel(`parity_claude_${i}`, r.claude_model)}</td>
      <td>${sel(`parity_ceffort_${i}`, r.claude_effort || '')}</td>
      <td>${sel(`parity_model_${i}`, r.model)}</td>
      <td>${sel(`parity_effort_${i}`, r.effort)}</td>
      <td><button type="button" class="parity-del" data-row="${i}" title="${esc(t('settings.parity.delete_row'))}" aria-label="${esc(t('settings.parity.delete_row'))}">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2m3 0v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M10 11v6M14 11v6"/></svg>
      </button></td>
    </tr>`).join('');
  store.parityRows.forEach((r, i) => {
    setupSelectInput($(`parity_claude_${i}`), _claudeModelOptionsFor(r.claude_model), (v) => { store.parityRows[i].claude_model = v; });
    setupSelectInput($(`parity_ceffort_${i}`), _claudeEffortOptions(), (v) => { store.parityRows[i].claude_effort = v || null; });
    setupSelectInput($(`parity_model_${i}`), _codexModelOptionsFor(r.model), (v) => { store.parityRows[i].model = v; });
    setupSelectInput($(`parity_effort_${i}`), _codexEffortOptions(), (v) => { store.parityRows[i].effort = v; });
  });
  applyA11ySemantics(body);
}

async function loadModelParity() {
  const section = $('modelParitySection');
  const body = $('parityRows');
  if (!section || !body) return;
  let data;
  try {
    data = await api('/api/codex/model-map');
  } catch (_) {
    section.style.display = 'none';
    return;
  }
  store.modelMap = data;
  store.selectableModels = data.selectable_models || store.selectableModels;
  store.reasoningEfforts = data.reasoning_efforts || store.reasoningEfforts;
  store.parityMeta = {
    defaults: data.defaults || [],
    claude_selectable: data.claude_selectable_models || [],
    claude_efforts: data.claude_efforts || [],
  };
  store.parityRows = (data.mapping || []).map((r) => ({
    claude_model: r.claude_model,
    model: r.openai_model,
    effort: r.reasoning_effort,
    claude_effort: r.claude_effort || null,
  }));
  store.parityUnmapped = data.unmapped || [];
  store.codexMappingHtml = (data.mapping || []).map((m) =>
    `<tr><td>${esc(m.claude_label)}</td><td class="mono">${esc(m.openai_model)}</td><td class="mono">${esc(m.reasoning_effort)}</td></tr>`
  ).join('');
  refreshCodexSelectOptions();
  section.style.display = '';
  renderParityRows();
  renderParityBanner();
}

async function loadCodexMapping() {
  if (!store.codexMappingHtml) await loadModelParity();
  for (const id of ['f_codex_mapping_rows', 'pd_codex_mapping_rows']) {
    const el = $(id);
    if (el && store.codexMappingHtml) patchHtml(el, store.codexMappingHtml);
  }
}

// Export & Import modals
function setCheckbox(boxEl, on) {
  if (!boxEl) return;
  boxEl.classList.toggle('on', on);
  boxEl.dataset.on = on ? '1' : '';
}

function isChecked(boxEl) {
  return Boolean(boxEl && boxEl.classList.contains('on'));
}

function onExportProfilesChange() {
  $('exp_passphrase_wrap').style.display = isChecked($('exp_profiles_box')) ? '' : 'none';
}

function openExportModal() {
  openModalScrim($('exportScrim'));
  const box = $('exp_profiles_box');
  setCheckbox(box, false);
  box.classList.remove('warn-on');
  onExportProfilesChange();
}

function closeExportModal() {
  closeModalScrim($('exportScrim'));
  $('exp_error').style.display = 'none';
}

async function submitExport() {
  const errEl = $('exp_error');
  const payload = {
    include_profiles: isChecked($('exp_profiles_box')),
    include_settings: isChecked($('exp_settings_box')),
    include_activity: isChecked($('exp_activity_box')),
  };
  const passphrase = $('exp_passphrase').value;
  if (passphrase) payload.passphrase = passphrase;
  try {
    const res = await fetch('/api/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': store.csrfToken },
      body: JSON.stringify(payload),
    });
    const text = await res.text();
    if (!res.ok) {
      const body = JSON.parse(text);
      throw new Error(body.message || body.error || 'export failed');
    }
    const blob = new Blob([text], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `claude-unlimited-export-${new Date().toISOString().replace(/[:.]/g, '-')}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    closeExportModal();
  } catch (e) {
    errEl.textContent = e.message;
    errEl.style.display = '';
  }
}

function openImportModal() {
  openModalScrim($('importScrim'));
}

function closeImportModal() {
  closeModalScrim($('importScrim'));
  $('imp_error').style.display = 'none';
  $('imp_preview').style.display = 'none';
  $('imp_file').value = '';
  $('imp_passphrase').value = '';
  $('imp_passphrase_wrap').style.display = 'none';
  $('importPreviewBtn').style.display = '';
  $('importApplyBtn').style.display = 'none';
  $('imp_dropzone').style.display = '';
  $('imp_file_row').style.display = 'none';
  store.importBundleText = null;
}

function selectImportFile(file) {
  if (!file) return;
  const dt = new DataTransfer();
  dt.items.add(file);
  $('imp_file').files = dt.files;
  $('imp_dropzone').style.display = 'none';
  $('imp_file_row').style.display = '';
  setText($('imp_file_name'), file.name);
  setText($('imp_file_meta'), `${(file.size / 1024).toFixed(1)} KB`);
}

function readImportFile() {
  return new Promise((resolve, reject) => {
    const input = $('imp_file');
    if (!input.files.length) { reject(new Error('Choose a bundle file first.')); return; }
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('Could not read the file.'));
    reader.readAsText(input.files[0]);
  });
}

async function previewImport() {
  const errEl = $('imp_error');
  errEl.style.display = 'none';
  try {
    store.importBundleText = await readImportFile();
    const passphrase = $('imp_passphrase').value;
    const body = { bundle: store.importBundleText };
    if (passphrase) body.passphrase = passphrase;
    let result;
    try {
      result = await api('/api/import/preview', { method: 'POST', body: JSON.stringify(body) });
    } catch (e) {
      if (e.message === 'This bundle is encrypted — a passphrase is required.') {
        $('imp_passphrase_wrap').style.display = '';
      }
      throw e;
    }
    const lines = [];
    if (result.profiles.length) {
      lines.push(`<div><strong>${result.profiles.length}</strong> profile(s): ${result.profiles.map((p) => esc(p.name)).join(', ')}</div>`);
    } else {
      lines.push('<div>No profiles in this bundle.</div>');
    }
    lines.push(`<div>${result.settings_included ? 'Includes settings.' : 'No settings in this bundle.'}</div>`);
    if (result.activity_count) {
      lines.push(`<div>${result.activity_count} activity event(s) (not importable — a machine's own history is its own).</div>`);
    }
    $('imp_preview_body').innerHTML = lines.join('');
    $('imp_profiles_wrap').style.display = result.profiles.length ? '' : 'none';
    $('imp_conflict_wrap').style.display = result.profiles.length ? '' : 'none';
    setCheckbox($('imp_apply_profiles_box'), result.profiles.length > 0);
    $('imp_settings_wrap').style.display = result.settings_included ? '' : 'none';
    setCheckbox($('imp_apply_settings_box'), result.settings_included);
    $('imp_preview').style.display = '';
    $('importPreviewBtn').style.display = 'none';
    $('importApplyBtn').style.display = '';
  } catch (e) {
    errEl.textContent = e.message;
    errEl.style.display = '';
  }
}

async function applyImport() {
  const errEl = $('imp_error');
  errEl.style.display = 'none';
  try {
    const passphrase = $('imp_passphrase').value;
    const body = {
      bundle: store.importBundleText,
      import_profiles: isChecked($('imp_apply_profiles_box')),
      import_settings: isChecked($('imp_apply_settings_box')),
      conflict_strategy: document.querySelector('#imp_conflict .seg-btn.on').dataset.conflictValue,
    };
    if (passphrase) body.passphrase = passphrase;
    await api('/api/import/apply', { method: 'POST', body: JSON.stringify(body) });
    closeImportModal();
    await Promise.all([refreshProfilesAndStatus(), loadSettings()]);
  } catch (e) {
    errEl.textContent = e.message;
    errEl.style.display = '';
  }
}

// ---- Routing & view switching ----

const VIEW_ROUTES = {
  overview: '/',
  profiles: '/profiles',
  stats: '/stats',
  activity: '/activity',
  settings: '/settings',
  help: '/help',
};
const ROUTE_VIEWS = Object.fromEntries(
  Object.entries(VIEW_ROUTES).map(([view, path]) => [path, view])
);

const SETTINGS_GROUPS = ['general', 'routing', 'daemon', 'data', 'eco', 'danger'];
const _viewState = {};

function registerViewState(view, { toQuery, fromQuery }) {
  _viewState[view] = { toQuery, fromQuery };
}

function viewFromLocation() {
  const path = window.location.pathname.replace(/\/+$/, '') || '/';
  return ROUTE_VIEWS[path] || 'overview';
}

function urlForView(view) {
  const path = VIEW_ROUTES[view] || '/';
  const state = _viewState[view];
  if (!state) return path;
  const params = new URLSearchParams();
  const q = state.toQuery() || {};
  for (const [k, v] of Object.entries(q)) {
    if (v !== undefined && v !== null && v !== '') params.set(k, String(v));
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

function syncUrl({ replace = true } = {}) {
  const url = urlForView(store.view);
  if (url !== window.location.pathname + window.location.search) {
    window.history[replace ? 'replaceState' : 'pushState']({ view: store.view }, '', url);
  }
}

function setSettingsGroup(group, { sync = true } = {}) {
  if (!SETTINGS_GROUPS.includes(group)) group = 'general';
  store.settingsGroup = group;
  document.querySelectorAll('[data-sgroup-nav]').forEach((el) => {
    el.classList.toggle('active', el.dataset.sgroupNav === group);
  });
  document.querySelectorAll('[data-sgroup]').forEach((el) => {
    el.classList.toggle('sgroup-off', el.dataset.sgroup !== group);
  });
  if (sync) syncUrl();
  if (store.view === 'settings' && group === 'daemon') {
    fetchResource('process', { force: true });
  }
}

registerViewState('settings', {
  toQuery: () => ({ s: store.settingsGroup === 'general' ? '' : store.settingsGroup }),
  fromQuery: (q) => setSettingsGroup(q.s || 'general', { sync: false }),
});

function switchView(view, { history = 'push' } = {}) {
  closeKebabMenu();
  closeAllSelectPops();
  hideTooltip();

  const prevView = store.view;
  store.view = view;

  // Abort slow background queries belonging strictly to the view we left.
  if (prevView !== view) {
    if (prevView === 'overview') { abortResource('projects'); abortResource('summary'); }
    if (prevView === 'stats') abortResource('stats');
  }

  document.querySelectorAll('.rail-item').forEach((el) => {
    el.classList.toggle('active', el.dataset.view === view);
  });
  document.querySelectorAll('[data-view-panel]').forEach((el) => {
    el.style.display = el.dataset.viewPanel === view ? '' : 'none';
  });

  // Paint immediately from cached state (instant navigation!), then trigger
  // coordinated background refresh for anything due.
  if (view === 'overview') {
    if (store.profilesLoaded) { renderStatStrip(); renderOverviewProfiles(); }
    if (store.projectsLoaded) renderProjectUsageList();
    if (store.summary) renderUsageSummary();
    if (store.activityPreviewLoaded) {
      renderActivityFeed($('activityPreview'), store.activityPreview, { expandable: false });
    }
    scheduler.kick(20);
  } else if (view === 'profiles') {
    if (store.profilesLoaded) renderProfilesTable();
    scheduler.kick(20);
  } else if (view === 'stats') {
    if (store.stats && store.statsRangeLoaded === store.statsRange) {
      renderStats({ forceChart: !_statsPlot });
    } else if (!$('statsChartHost')) {
      patchHtml($('statsBody'), `<div class="empty">${esc(t('empty.loading'))}</div>`);
    }
    fetchResource('stats', { force: !store.stats || store.statsRangeLoaded !== store.statsRange });
  } else if (view === 'activity') {
    renderActivityFilters();
    if (store.activityLoaded) renderActivityFeed($('activityList'), store.activity, { expandable: true });
    fetchResource('activity', { force: !store.activityLoaded });
  } else if (view === 'settings') {
    setSettingsGroup(store.settingsGroup, { sync: false });
    loadSettings();
    loadModelParity();
  }

  if (history !== 'none') syncUrl({ replace: history === 'replace' });
}

window.addEventListener('popstate', () => {
  const view = viewFromLocation();
  const state = _viewState[view];
  if (state) state.fromQuery(Object.fromEntries(new URLSearchParams(window.location.search)));
  switchView(view, { history: 'none' });
});

// ---- Presence & HUD ----

function notePresence() {
  if (document.hidden) return;
  const now = Date.now();
  if (now - store.lastPresencePing < 60000) return;
  store.lastPresencePing = now;
  api('/api/presence', { method: 'POST' }).catch(() => {});
}

async function initWidgetButton() {
  const btn = $('railWidgetBtn');
  if (!btn) return;
  try {
    const state = await api('/api/widget');
    btn.style.display = (state.supported && state.installed) ? '' : 'none';
  } catch (_) {
    btn.style.display = 'none';
  }
}

async function reopenWidget() {
  try {
    await api('/api/widget/launch', { method: 'POST' });
    showToast('success', t('widget.ok'), t('widget.ok_sub'));
  } catch (e) {
    const key = e.code === 'not_installed' ? 'widget.missing'
      : e.code === 'unsupported' ? 'widget.unsupported' : null;
    showToast('error', key ? t(key) : e.message, key === 'widget.missing' ? t('widget.missing_sub') : '');
  }
}

// ---- Event wiring (all delegated or bound once) ----

function wireSegmentedSetting(rowId, datasetKey, settingField, titleKey, { afterSave } = {}) {
  const row = $(rowId);
  if (!row) return;
  row.addEventListener('click', async (e) => {
    const btn = e.target.closest('.seg-btn');
    if (!btn) return;
    const previous = row.querySelector('.seg-btn.on');
    if (btn === previous) return;
    row.querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('on', b === btn));
    try {
      await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ [settingField]: btn.dataset[datasetKey] }) });
      showToast('success', t(titleKey), btn.textContent.trim());
      if (afterSave) await afterSave();
    } catch (err) {
      if (previous) row.querySelectorAll('.seg-btn').forEach((b) => b.classList.toggle('on', b === previous));
      showToast('error', t('toast.settings_failed') || 'Could not save', err.message);
    }
  });
}

function wireEvents() {
  // Navigation rail
  document.querySelectorAll('.rail-item').forEach((el) => {
    el.addEventListener('click', () => switchView(el.dataset.view));
  });
  $('railWidgetBtn')?.addEventListener('click', reopenWidget);

  // Presence
  ['pointerdown', 'keydown', 'wheel'].forEach((type) => document.addEventListener(type, notePresence, { passive: true }));

  // Theme & chart/metric toggles
  document.querySelectorAll('[data-theme-choice]').forEach((el) => {
    el.addEventListener('click', () => applyTheme(el.dataset.themeChoice));
  });
  $('profilesViewToggle')?.addEventListener('click', (e) => {
    const opt = e.target.closest('.mini-chart-opt');
    if (opt) applyProfilesView(opt.dataset.profilesView);
  });
  document.querySelectorAll('.mini-chart-opt[data-chart-choice]').forEach((el) => {
    el.addEventListener('click', () => {
      const target = el.closest('.mini-chart-toggle')?.dataset.chartTarget;
      if (target) applyMiniChartStyle(target, el.dataset.chartChoice);
    });
  });
  document.querySelectorAll('.mini-metric-opt').forEach((el) => {
    el.addEventListener('click', () => {
      const target = el.closest('.mini-metric-toggle')?.dataset.metricTarget;
      if (!target) return;
      applyMetricMode(target, el.dataset.metricChoice);
      if (target === 'model' && store.summary) renderModelSplit(store.summary.model_split || []);
      else if (target === 'project' && store.projectsLoaded) renderProjectUsageList();
      else if (target === 'account' && store.summary) {
        renderAccountUsageChart(
          store.summary.daily_totals_by_profile || [],
          store.summary.profile_colors || {},
          store.summary.profile_names || {}
        );
      }
    });
  });

  // Usage range select
  const rangeEl = $('usageRangeSelect');
  if (rangeEl) {
    rangeEl.dataset.value = store.usageRange;
    setupSelectInput(rangeEl, [
      { value: '1h', label: '1h' },
      { value: '1d', label: '1d' },
      { value: '1w', label: '1w' },
      { value: '1m', label: '1m' },
      { value: '1y', label: '1y' },
    ], (value) => {
      store.usageRange = value;
      localStorage.setItem('cu-usage-range', value);
      fetchResource('summary', { force: true, abortPrevious: true });
    });
  }

  // Manual refresh button (runs serialized without flooding)
  $('refreshBtn')?.addEventListener('click', async () => {
    const btn = $('refreshBtn');
    btn.classList.add('spinning');
    try {
      await fetchResource('status', { force: true });
      await fetchResource('profiles', { force: true });
      await fetchResource('activityPreview', { force: true });
      await fetchResource('projects', { force: true });
      await fetchResource('summary', { force: true });
      showToast('success', t('toast.refreshed'), '');
    } finally {
      setTimeout(() => btn.classList.remove('spinning'), 300);
    }
  });
  $('connectionBannerRetry')?.addEventListener('click', checkConnection);

  // Overview profile cards delegated actions
  $('profiles')?.addEventListener('click', async (e) => {
    const resetBtn = e.target.closest('[data-action="apply-limit-reset"]');
    if (resetBtn) {
      e.stopPropagation();
      if (!resetBtn.disabled) openLimitResetConfirmModal(resetBtn.dataset.profileId, resetBtn.dataset.grantId);
      return;
    }
    const kebabBtn = e.target.closest('[data-action="kebab"]');
    if (kebabBtn) {
      e.stopPropagation();
      openProfileKebabMenu(kebabBtn, kebabBtn.closest('.p-card').dataset.id);
      return;
    }
    const toggle = e.target.closest('.toggle-enabled');
    if (toggle) {
      const id = toggle.closest('.p-card').dataset.id;
      const enabled = toggle.classList.contains('off');
      try {
        await api(`/api/profiles/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) });
        await refreshProfilesAndStatus();
      } catch (err) {
        showToast('error', t('toast.profile_save_failed'), err.message);
      }
    }
  });

  // Profiles page search / filter / sort (100% instant client-side over store.profiles!)
  $('profileSearchInput')?.addEventListener('input', (e) => {
    store.profileSearch = e.target.value;
    renderProfilesTable();
  });
  $('profileStatusFilters')?.addEventListener('click', (e) => {
    const chip = e.target.closest('.filter-chip');
    if (!chip) return;
    store.profileStatusFilter = chip.dataset.statusFilter;
    document.querySelectorAll('#profileStatusFilters .filter-chip').forEach((c) => c.classList.toggle('on', c === chip));
    renderProfilesTable();
  });
  setupSelectInput($('profileSortSelect'), PROFILE_SORT_OPTIONS(), (value) => {
    store.profileSort = value;
    renderProfilesTable();
  });

  // Profiles table delegated actions & drag-reorder
  const tableBody = $('profilesTableBody');
  let dragRowId = null;
  if (tableBody) {
    tableBody.addEventListener('click', async (e) => {
      const toggle = e.target.closest('.toggle-enabled');
      if (toggle) {
        const row = toggle.closest('.row');
        const id = row.dataset.id;
        const enabled = toggle.classList.contains('off');
        const name = row.querySelector('.p-name')?.textContent || '';
        try {
          await api(`/api/profiles/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) });
          showToast('success', enabled ? t('toast.profile_enabled') : t('toast.profile_disabled'), name);
          await refreshProfilesAndStatus();
        } catch (err) {
          showToast('error', t('toast.profile_save_failed'), err.message);
        }
        return;
      }
      const chip = e.target.closest('[data-action="threshold"], [data-action="weekly-threshold"]');
      if (chip) {
        const row = chip.closest('.row');
        const id = row.dataset.id;
        const current = store.profiles.find((p) => p.id === id);
        if (!current) return;
        if (current.kind === 'api') {
          const next = window.prompt(t('profiles.prompt_token_threshold'), current.token_threshold != null ? String(current.token_threshold) : '');
          if (next === null) return;
          const trimmed = next.trim();
          const body = trimmed === '' ? { token_threshold: null }
            : (Number.isFinite(Number(trimmed)) && Number(trimmed) >= 0 ? { token_threshold: Math.round(Number(trimmed)) } : null);
          if (!body) return;
          await api(`/api/profiles/${id}`, { method: 'PATCH', body: JSON.stringify(body) });
          await refreshProfilesAndStatus();
          return;
        }
        const isWeekly = chip.dataset.action === 'weekly-threshold';
        const promptKey = isWeekly ? 'profiles.prompt_weekly_threshold' : 'profiles.prompt_threshold';
        const curVal = isWeekly ? current.weekly_switch_threshold : current.switch_threshold;
        const next = window.prompt(t(promptKey), String(curVal ?? 98));
        if (next === null) return;
        const num = Number(next);
        if (!Number.isFinite(num) || num < 0 || num > 100) return;
        const field = isWeekly ? 'weekly_switch_threshold' : 'switch_threshold';
        await api(`/api/profiles/${id}`, { method: 'PATCH', body: JSON.stringify({ [field]: num }) });
        await refreshProfilesAndStatus();
        return;
      }
      const kebabBtn = e.target.closest('[data-action="kebab"]');
      if (kebabBtn) {
        e.stopPropagation();
        openProfileKebabMenu(kebabBtn, kebabBtn.closest('.row').dataset.id);
      }
    });

    tableBody.addEventListener('dragstart', (e) => {
      const row = e.target.closest('.row');
      if (!row) return;
      dragRowId = row.dataset.id;
      row.classList.add('dragging');
      e.dataTransfer.effectAllowed = 'move';
      store.dragActive = true;
    });
    tableBody.addEventListener('dragend', (e) => {
      const row = e.target.closest('.row');
      if (row) row.classList.remove('dragging');
      store.dragActive = false;
    });
    tableBody.addEventListener('dragover', (e) => {
      const row = e.target.closest('.row');
      if (!row) return;
      e.preventDefault();
      if (row.dataset.id !== dragRowId) row.classList.add('drag-over');
    });
    tableBody.addEventListener('dragleave', (e) => {
      const row = e.target.closest('.row');
      if (row) row.classList.remove('drag-over');
    });
    tableBody.addEventListener('drop', async (e) => {
      const row = e.target.closest('.row');
      if (!row) return;
      e.preventDefault();
      row.classList.remove('drag-over');
      const targetId = row.dataset.id;
      if (!dragRowId || dragRowId === targetId) return;

      const ordered = store.profiles.slice().sort((a, b) => a.priority - b.priority).map((p) => p.id);
      const fromIdx = ordered.indexOf(dragRowId);
      const toIdx = ordered.indexOf(targetId);
      if (fromIdx === -1 || toIdx === -1) return;
      ordered.splice(toIdx, 0, ordered.splice(fromIdx, 1)[0]);

      const byId = new Map(store.profiles.map((p) => [p.id, p]));
      const updates = ordered
        .map((id, i) => ({ id, priority: i + 1 }))
        .filter(({ id, priority }) => byId.get(id)?.priority !== priority);
      await Promise.all(updates.map(({ id, priority }) =>
        api(`/api/profiles/${id}`, { method: 'PATCH', body: JSON.stringify({ priority }) })));
      store.dragActive = false;
      await refreshProfilesAndStatus();
    });
  }

  // Statistics range selector
  $('statsRangeRow')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.seg-btn');
    if (!btn || btn.dataset.range === store.statsRange) return;
    store.statsRange = btn.dataset.range;
    document.querySelectorAll('#statsRangeRow .seg-btn').forEach((b) => b.classList.toggle('on', b === btn));
    fetchResource('stats', { force: true, abortPrevious: true });
  });

  // Activity filters, date range, export & expandable rows
  $('activityFilters')?.addEventListener('click', (e) => {
    const chip = e.target.closest('.filter-chip');
    if (!chip) return;
    store.activityFilter = chip.dataset.filter || null;
    renderActivityFilters();
    fetchResource('activity', { force: true, abortPrevious: true });
  });
  $('activityList')?.addEventListener('click', (e) => {
    const row = e.target.closest('.activity-row.is-expandable');
    if (!row) return;
    const key = row.dataset.id;
    if (store.expandedActivityKeys.has(key)) store.expandedActivityKeys.delete(key);
    else store.expandedActivityKeys.add(key);
    renderActivityFeed($('activityList'), store.activity, { expandable: true });
  });
  $('activityExportBtn')?.addEventListener('click', exportActivityLog);
  $('activitySince')?.addEventListener('change', () => fetchResource('activity', { force: true, abortPrevious: true }));
  $('activityUntil')?.addEventListener('change', () => fetchResource('activity', { force: true, abortPrevious: true }));
  $('activityDateClearBtn')?.addEventListener('click', clearActivityDateRange);

  // Settings navigation & controls
  document.querySelectorAll('[data-sgroup-nav]').forEach((el) => {
    el.addEventListener('click', () => setSettingsGroup(el.dataset.sgroupNav));
  });
  setupSelectInput($('updateModeSelect'), UPDATE_MODE_OPTIONS(), async (value) => {
    await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ update_mode: value }) });
    showToast('success', t('toast.settings_saved'), '');
  });

  // Update check / install buttons
  const withProgress = (btn, labelKey, work) => async () => {
    if (btn.classList.contains('btn-disabled')) return;
    const label = btn.querySelector('span');
    const original = label ? label.textContent : '';
    if (label) label.textContent = t(labelKey);
    btn.classList.add('btn-disabled');
    try { await work(); } finally {
      btn.classList.remove('btn-disabled');
      if (label) label.textContent = original;
    }
  };
  const checkBtn = $('updateCheckBtn');
  const installBtn = $('updateInstallBtn');
  if (checkBtn) checkBtn.addEventListener('click', withProgress(checkBtn, 'settings.updates.checking', runUpdateCheckModal));
  if (installBtn) installBtn.addEventListener('click', withProgress(installBtn, 'settings.updates.installing', runUpdateInstall));
  $('updateModalClose')?.addEventListener('click', closeUpdateModal);
  $('updateModalCloseBtn')?.addEventListener('click', closeUpdateModal);
  $('updateModalInstallBtn')?.addEventListener('click', runUpdateInstall);
  wireScrimClickOutside($('updateScrim'), closeUpdateModal);

  // Settings toggles & segmented controls
  $('settingsRetryBtn')?.addEventListener('click', () => loadSettings());
  $('notifMasterToggle')?.addEventListener('click', () => {
    const el = $('notifMasterToggle');
    patchSettingToggle(el, 'notifications_enabled', el.classList.contains('off'));
  });
  $('notifList')?.addEventListener('click', async (e) => {
    const toggle = e.target.closest('.notif-toggle');
    if (!toggle) return;
    await patchSettingToggle(toggle, toggle.dataset.field, toggle.classList.contains('off'));
  });
  $('distributeDefaultToggle')?.addEventListener('click', async () => {
    const el = $('distributeDefaultToggle');
    const next = el.classList.contains('off');
    if (await patchSettingToggle(el, 'distribute_sessions_default', next)) {
      showToast('success', next ? t('toast.distribute_default_on') : t('toast.distribute_default_off'), t('toast.distribute_default_detail'), { duration: 6000 });
    }
  });
  $('usageFreshToggle')?.addEventListener('click', () => {
    const el = $('usageFreshToggle');
    patchSettingToggle(el, 'keep_usage_fresh', el.classList.contains('off'));
  });
  $('returnPreferredToggle')?.addEventListener('click', () => {
    const el = $('returnPreferredToggle');
    patchSettingToggle(el, 'return_to_preferred', el.classList.contains('off'));
  });
  $('fableLimitAllToggle')?.addEventListener('click', () => {
    const el = $('fableLimitAllToggle');
    patchSettingToggle(el, 'fable_limit_all_profiles', el.classList.contains('off'));
  });
  $('codexSpendCreditsToggle')?.addEventListener('click', async () => {
    const el = $('codexSpendCreditsToggle');
    if (await patchSettingToggle(el, 'codex_spend_credits', el.classList.contains('off'))) {
      fetchResource('profiles', { force: true });
    }
  });
  $('autostartToggle')?.addEventListener('click', async () => {
    const toggle = $('autostartToggle');
    const installing = toggle.classList.contains('off');
    try {
      if (installing) {
        const port = Number(window.location.port) || 4317;
        await api('/api/service/install', { method: 'POST', body: JSON.stringify({ port }) });
      } else {
        await api('/api/service/uninstall', { method: 'POST', body: '{}' });
      }
    } catch (e) {
      showToast('error', t('toast.autostart_failed'), e.message);
    }
    await loadDaemonServiceStatus();
  });

  wireSegmentedSetting('ecoTierRow', 'eco', 'eco_tier', 'settings.eco.title');
  wireSegmentedSetting('speechLevelRow', 'speech', 'speech_level', 'settings.speech.title');
  wireSegmentedSetting('context1mRow', 'context1m', 'context_1m', 'settings.context1m.title', {
    afterSave: async () => {
      try {
        const fresh = await api('/api/settings');
        renderContext1mVerdict(fresh.context_1m_preview);
      } catch (_) { /* ignore */ }
    },
  });

  $('testNotificationBtn')?.addEventListener('click', async () => {
    try {
      await api('/api/notifications/test', { method: 'POST', body: '{}' });
      showToast('success', t('toast.test_notification_sent'), t('toast.test_notification_sub'));
    } catch (e) {
      showToast('error', t('toast.test_notification_failed'), e.message);
    }
  });

  $('regenTokenBtn')?.addEventListener('click', () => {
    openConfirmModal({
      title: t('toast.regenerate_title'),
      body: t('toast.regenerate_body'),
      confirmText: 'REGENERATE',
      actionLabel: t('settings.network.regenerate'),
      hint: t('modal.confirm.type_regenerate'),
      onConfirm: async () => {
        const { token } = await api('/api/placeholder-token/regenerate', { method: 'POST', body: '{}' });
        store.placeholderToken = token;
        setText($('placeholderTokenLine'), token);
        showToast('success', t('toast.token_regenerated'), '');
      },
    });
  });

  $('restartProcessBtn')?.addEventListener('click', () => {
    const btn = $('restartProcessBtn');
    if (btn && btn.classList.contains('btn-disabled')) return;
    openConfirmModal({
      title: t('toast.restart_title'),
      body: t('toast.restart_body'),
      confirmText: 'RESTART',
      actionLabel: t('settings.process.restart_btn'),
      hint: t('modal.confirm.type_restart'),
      onConfirm: async () => {
        try {
          await api('/api/process/restart', { method: 'POST', body: '{}' });
          showToast('success', t('toast.restart_done'), t('toast.restart_sub'));
          expectRestart(true);
        } catch (e) {
          showToast('error', t('toast.restart_failed'), e.message);
        }
      },
    });
  });

  $('killProcessBtn')?.addEventListener('click', () => {
    openConfirmModal({
      title: t('toast.kill_title'),
      body: t('toast.kill_body'),
      confirmText: 'KILL',
      actionLabel: t('settings.process.kill_btn'),
      hint: t('modal.confirm.type_kill'),
      onConfirm: async () => {
        const res = await api('/api/process/kill', { method: 'POST', body: '{}' });
        if (res.was_service) {
          showToast('success', t('toast.kill_service_done'), t('toast.kill_service_sub'));
          setTimeout(() => fetchResource('process', { force: true }), 3000);
        } else {
          showToast('success', t('toast.kill_done'), t('toast.kill_sub'));
        }
      },
    });
  });

  $('resetBtn')?.addEventListener('click', () => {
    openConfirmModal({
      title: t('toast.reset_title'),
      body: t('toast.reset_body'),
      confirmText: 'RESET',
      actionLabel: t('settings.danger.reset_btn'),
      hint: t('modal.confirm.type_reset'),
      onConfirm: async () => {
        const { removed } = await api('/api/reset', { method: 'POST', body: '{}' });
        await refreshProfilesAndStatus();
        showToast('success', t('toast.reset_done'), `${removed} ${t('toast.profiles_removed_count')}`);
      },
    });
  });

  // Models parity controls
  $('parityRows')?.addEventListener('click', (e) => {
    const btn = e.target.closest('.parity-del');
    if (!btn) return;
    if (store.parityRows.length <= 1) { showToast('error', t('settings.parity.last_row'), ''); return; }
    store.parityRows.splice(Number(btn.dataset.row), 1);
    renderParityRows();
  });
  $('parityAddBtn')?.addEventListener('click', () => {
    const used = new Set(store.parityRows.map((r) => _baseId(r.claude_model)));
    let seed = (store.parityMeta.defaults || []).find((d) => !used.has(_baseId(d.claude_model)));
    if (!seed) {
      const claude = store.parityMeta.claude_selectable.find((m) => !used.has(_baseId(m.id)));
      seed = {
        claude_model: claude ? claude.id : '',
        model: store.selectableModels[0] || '',
        effort: store.reasoningEfforts[0] || 'medium',
        claude_effort: null,
      };
    }
    store.parityRows.push({
      claude_model: seed.claude_model,
      model: seed.model,
      effort: seed.effort,
      claude_effort: seed.claude_effort || null,
    });
    renderParityRows();
  });
  $('parityAddMissingBtn')?.addEventListener('click', () => {
    const used = new Set(store.parityRows.map((r) => _baseId(r.claude_model)));
    for (const m of store.parityUnmapped) {
      if (used.has(_baseId(m.claude_model))) continue;
      store.parityRows.push({
        claude_model: m.claude_model,
        model: m.would_map_to,
        effort: m.would_use_effort,
        claude_effort: null,
      });
    }
    store.parityUnmapped = [];
    renderParityBanner();
    renderParityRows();
  });
  $('paritySaveBtn')?.addEventListener('click', async () => {
    try {
      await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ model_parity: collectParity() }) });
      showToast('success', t('toast.parity_saved'), t('toast.parity_saved_sub'));
      await loadModelParity();
    } catch (e) {
      showToast('error', t('toast.parity_failed'), e.message);
    }
  });
  $('parityResetBtn')?.addEventListener('click', async () => {
    try {
      await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ model_parity: [] }) });
      showToast('success', t('toast.parity_reset'), '');
      await loadModelParity();
    } catch (e) {
      showToast('error', t('toast.parity_failed'), e.message);
    }
  });

  // Profile Detail modal
  $('profileDetailCloseBtn')?.addEventListener('click', closeProfileDetailModal);
  $('profileDetailCancelBtn')?.addEventListener('click', closeProfileDetailModal);
  $('pd_save_btn')?.addEventListener('click', saveProfileDetail);
  $('pd_remove_btn')?.addEventListener('click', removeProfileFromDetail);
  $('pd_five_hour_check_toggle')?.addEventListener('click', (e) => {
    const next = toggleSwitchEl(e.currentTarget);
    $('pd_threshold_row_oauth').style.display = next ? '' : 'none';
  });
  $('pd_automatic_toggle')?.addEventListener('click', (e) => toggleSwitchEl(e.currentTarget));
  ['f', 'pd'].forEach((prefix) => {
    const ft = $(`${prefix}_forced_subagents_toggle`);
    if (ft) ft.addEventListener('click', () => setForcedSubagentsToggle(prefix, ft.classList.contains('off')));
    const lf = $(`${prefix}_leave_fable_toggle`);
    if (lf) lf.addEventListener('click', () => toggleSwitchEl(lf));
  });
  document.querySelectorAll('[data-pd-step]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const field = btn.dataset.pdStep;
      const valEl = $(`pd_${field}_val`);
      const min = field === 'priority' ? 1 : 0;
      const max = field === 'priority' ? 99 : 100;
      setText(valEl, String(Math.max(min, Math.min(max, Number(valEl.textContent) + Number(btn.dataset.delta)))));
    });
  });
  $('pd_bars')?.addEventListener('click', (e) => {
    const resetBtn = e.target.closest('[data-action="apply-limit-reset"]');
    if (!resetBtn || resetBtn.disabled) return;
    e.stopPropagation();
    openLimitResetConfirmModal(resetBtn.dataset.profileId, resetBtn.dataset.grantId);
  });
  $('pdCodexMappingToggle')?.addEventListener('click', () => {
    $('pdCodexMappingToggle').classList.toggle('open');
    $('pdCodexMappingBody').classList.toggle('open');
  });
  wireScrimClickOutside($('profileDetailScrim'), closeProfileDetailModal);

  // Confirm & Limit Reset modals
  $('confirmCancelBtn')?.addEventListener('click', closeConfirmModal);
  $('confirmActionBtn')?.addEventListener('click', submitConfirmModal);
  wireScrimClickOutside($('confirmScrim'), closeConfirmModal);

  $('lrConfirmCancelBtn')?.addEventListener('click', closeLimitResetConfirmModal);
  $('lrConfirmApplyBtn')?.addEventListener('click', submitLimitResetConfirmModal);
  wireScrimClickOutside($('limitResetConfirmScrim'), closeLimitResetConfirmModal);

  // Add Profile modal
  document.querySelectorAll('.add-profile-btn').forEach((btn) => btn.addEventListener('click', openAddModal));
  $('cancelBtn')?.addEventListener('click', closeAddModal);
  $('cancelBtn2')?.addEventListener('click', closeAddModal);
  $('saveBtn')?.addEventListener('click', submitProfile);
  $('importBtn')?.addEventListener('click', importCurrentLogin);
  $('credentialEyeBtn')?.addEventListener('click', () => {
    const input = $('f_credential');
    input.type = input.type === 'password' ? 'text' : 'password';
  });
  $('codexCredentialEyeBtn')?.addEventListener('click', () => {
    const input = $('f_codex_credential');
    input.type = input.type === 'password' ? 'text' : 'password';
  });
  document.querySelectorAll('.type-card').forEach((card) => {
    card.addEventListener('click', () => selectAddType(card.dataset.typeCard));
  });
  document.querySelectorAll('.seg-btn[data-auth-mode]').forEach((btn) => {
    btn.addEventListener('click', () => {
      store.addAuthMode = btn.dataset.authMode;
      document.querySelectorAll('.seg-btn[data-auth-mode]').forEach((b) => b.classList.toggle('on', b === btn));
    });
  });
  document.querySelectorAll('.seg-btn[data-codex-auth-mode]').forEach((btn) => {
    btn.addEventListener('click', () => {
      store.addCodexAuthMode = btn.dataset.codexAuthMode;
      document.querySelectorAll('.seg-btn[data-codex-auth-mode]').forEach((b) => b.classList.toggle('on', b === btn));
      selectAddType('codex');
    });
  });
  setupSelectInput($('f_codex_model'), CODEX_MODEL_OPTIONS(), () => updateCodexModelHelp('f'));
  setupSelectInput($('f_codex_reasoning'), CODEX_REASONING_OPTIONS(), () => {});
  setupSelectInput($('pd_codex_model'), CODEX_MODEL_OPTIONS(), () => updateCodexModelHelp('pd'));
  setupSelectInput($('pd_codex_reasoning'), CODEX_REASONING_OPTIONS(), () => {});
  updateCodexModelHelp('f');
  updateCodexModelHelp('pd');

  document.querySelectorAll('.stepper-btn[data-step]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetId = btn.dataset.step;
      const valEl = $(`${targetId}_val`);
      const min = targetId === 'f_priority' ? 1 : 0;
      const max = targetId === 'f_priority' ? 99 : 100;
      setText(valEl, String(Math.max(min, Math.min(max, Number(valEl.textContent) + Number(btn.dataset.delta)))));
    });
  });
  $('f_automatic_toggle')?.addEventListener('click', (e) => toggleSwitchEl(e.currentTarget));
  $('advancedToggle')?.addEventListener('click', () => {
    $('advancedToggle').classList.toggle('open');
    $('advancedBody').classList.toggle('open');
  });
  wireScrimClickOutside($('scrim'), closeAddModal);

  // Export & Import modals
  $('exportOpenBtn')?.addEventListener('click', openExportModal);
  $('exportCancelBtn')?.addEventListener('click', closeExportModal);
  $('exportCancelBtn2')?.addEventListener('click', closeExportModal);
  $('exportSaveBtn')?.addEventListener('click', submitExport);
  $('exp_profiles_row')?.addEventListener('click', () => {
    const box = $('exp_profiles_box');
    const next = !isChecked(box);
    setCheckbox(box, next);
    box.classList.toggle('warn-on', next);
    onExportProfilesChange();
  });
  $('exp_settings_row')?.addEventListener('click', () => {
    const box = $('exp_settings_box');
    setCheckbox(box, !isChecked(box));
  });
  $('exp_activity_row')?.addEventListener('click', () => {
    const box = $('exp_activity_box');
    setCheckbox(box, !isChecked(box));
  });
  wireScrimClickOutside($('exportScrim'), closeExportModal);

  $('importOpenBtn')?.addEventListener('click', openImportModal);
  $('importCancelBtn')?.addEventListener('click', closeImportModal);
  $('importCancelBtn2')?.addEventListener('click', closeImportModal);
  $('importPreviewBtn')?.addEventListener('click', previewImport);
  $('importApplyBtn')?.addEventListener('click', applyImport);
  $('imp_profiles_wrap')?.addEventListener('click', () => {
    const box = $('imp_apply_profiles_box');
    setCheckbox(box, !isChecked(box));
  });
  $('imp_settings_wrap')?.addEventListener('click', () => {
    const box = $('imp_apply_settings_box');
    setCheckbox(box, !isChecked(box));
  });
  wireScrimClickOutside($('importScrim'), closeImportModal);
  document.querySelectorAll('#imp_conflict .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#imp_conflict .seg-btn').forEach((b) => b.classList.toggle('on', b === btn));
    });
  });
  const dropzone = $('imp_dropzone');
  if (dropzone) {
    dropzone.addEventListener('click', () => $('imp_file').click());
    $('imp_file_change')?.addEventListener('click', () => $('imp_file').click());
    $('imp_file')?.addEventListener('change', (e) => {
      if (e.target.files.length) selectImportFile(e.target.files[0]);
    });
    ['dragover', 'dragleave', 'drop'].forEach((evt) => {
      dropzone.addEventListener(evt, (e) => {
        e.preventDefault();
        dropzone.classList.toggle('drag-over', evt === 'dragover');
        if (evt === 'drop' && e.dataTransfer.files.length) selectImportFile(e.dataTransfer.files[0]);
      });
    });
  }

  // Copy buttons
  document.querySelectorAll('.copy-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const targetEl = $(btn.dataset.copyTarget);
      if (!targetEl) return;
      try {
        await navigator.clipboard.writeText(targetEl.textContent);
        const label = btn.querySelector('span');
        if (label) {
          const original = label.textContent;
          label.textContent = t('settings.network.copied');
          setTimeout(() => { label.textContent = original; }, 1200);
        }
      } catch (_) { /* clipboard denied */ }
    });
  });
}

// ---- Boot ----

async function boot() {
  wireEvents();
  wireDataTooltips();
  renderAddProfileTagRow();
  applyTheme(localStorage.getItem('cu-theme') || 'dark');
  applyMiniChartStyle('tokens', currentMiniChartStyle('tokens'));
  applyMiniChartStyle('model', currentMiniChartStyle('model'));
  applyMiniChartStyle('account', currentMiniChartStyle('account'));
  applyMetricMode('model', currentMetricMode('model'));
  applyMetricMode('project', currentMetricMode('project'));
  applyMetricMode('account', currentMetricMode('account'));
  applyProfilesView(currentProfilesView());
  setSettingsGroup(store.settingsGroup, { sync: false });

  // One-time accessibility pass for static HTML & modals.
  applyA11ySemantics(document);
  applyInputLabels(document);
  document.querySelectorAll('.modal-scrim .modal').forEach(labelModal);

  notePresence();
  initWidgetButton();

  // Load locale strings first so dynamic views never paint raw i18n keys.
  await loadLocales();

  // Restore route & query state from URL.
  const booted = viewFromLocation();
  const bootedState = _viewState[booted];
  if (bootedState) {
    bootedState.fromQuery(Object.fromEntries(new URLSearchParams(window.location.search)));
  }
  if (booted !== 'overview') {
    switchView(booted, { history: 'none' });
  }

  // Load fast essentials first (status + model catalogue), then primary view
  // data serialized behind profiles so cards render promptly without contention.
  await Promise.all([
    fetchResource('status', { force: true }),
    loadModelParity(),
  ]);

  if (store.view === 'overview') {
    await Promise.all([
      fetchResource('profiles', { force: true }),
      fetchResource('activityPreview', { force: true }),
    ]);
    scheduler.start();
    // Stagger heavy aggregate panels so Overview cards paint immediately.
    fetchResource('projects', { force: true }).then(() => {
      if (store.view === 'overview') fetchResource('summary', { force: true });
    });
  } else {
    scheduler.start();
    if (store.view === 'profiles') fetchResource('profiles', { force: true });
    else if (store.view === 'activity') fetchResource('activity', { force: true });
    else if (store.view === 'stats') fetchResource('stats', { force: true });
  }
}

boot();
