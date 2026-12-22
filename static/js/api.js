/**
 * TechPulse OS — Core API, Security, Escaping & Module Hook Registry
 * (TP30, TP31, TP39, TP40, TP42)
 */
(function (global) {
  'use strict';

  const DOMAIN_IDS = ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];

  const DOMAIN_STYLES = {
    ai: { badgeBg: 'bg-white/10 text-indigo-300 border border-white/10', dot: 'bg-indigo-400', label: 'AI & Agents' },
    cloud: { badgeBg: 'bg-white/10 text-cyan-300 border border-white/10', dot: 'bg-cyan-400', label: 'Cloud & Platforms' },
    data: { badgeBg: 'bg-white/10 text-emerald-300 border border-white/10', dot: 'bg-emerald-400', label: 'Data & Lakehouse' },
    sec: { badgeBg: 'bg-white/10 text-rose-300 border border-white/10', dot: 'bg-rose-400', label: 'Zero Trust' },
    devops: { badgeBg: 'bg-white/10 text-amber-300 border border-white/10', dot: 'bg-amber-400', label: 'SRE & eBPF' },
    arch: { badgeBg: 'bg-white/10 text-purple-300 border border-white/10', dot: 'bg-purple-400', label: 'Distributed' },
    finops: { badgeBg: 'bg-white/10 text-teal-300 border border-white/10', dot: 'bg-teal-400', label: 'FinOps' },
    gov: { badgeBg: 'bg-white/10 text-orange-300 border border-white/10', dot: 'bg-orange-400', label: 'AI Governance' }
  };

  const API_KEY_STORAGE = 'techpulse_api_key';
  const THEMES = ['tokyo-night', 'cyberpunk', 'midnight', 'oled', 'cobalt', 'nordic', 'amber'];
  const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

  const assetErrors = Array.isArray(global.__tpAssetErrorQueue)
    ? global.__tpAssetErrorQueue.slice()
    : [];

  function reportAssetError(kind, name) {
    assetErrors.push({ kind: String(kind || 'asset'), name: String(name || '') });
    const banner = global.document ? global.document.getElementById('asset-error-banner') : null;
    if (!banner) return;
    if (kind === 'css') {
      banner.textContent = 'Local stylesheet failed to load; showing critical fallback layout. Content remains readable.';
    } else {
      banner.textContent = 'Local interactive script failed to load (' + (name || 'module') + '); interactive features are unavailable.';
    }
    banner.classList.remove('hidden');
  }

  function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function safeUrl(u) {
    if (!u || typeof u !== 'string') return '#';
    const candidate = u.trim();
    if (!candidate || candidate.includes('\\')) return '#';
    for (let i = 0; i < candidate.length; i++) {
      const code = candidate.charCodeAt(i);
      if (code < 32 || code === 127) return '#';
    }
    try {
      const parsed = new URL(candidate);
      if ((parsed.protocol === 'https:' || parsed.protocol === 'http:') &&
          parsed.hostname && !parsed.username && !parsed.password) {
        return parsed.href;
      }
    } catch (e) {
      // Fall through to inert default
    }
    return '#';
  }

  function readStoredApiKey() {
    try {
      return global.localStorage ? (global.localStorage.getItem(API_KEY_STORAGE) || '') : '';
    } catch (e) {
      return '';
    }
  }

  function clearStoredApiKey() {
    try {
      if (global.localStorage) global.localStorage.removeItem(API_KEY_STORAGE);
    } catch (e) { /* storage unavailable */ }
  }

  function getApiKey() {
    let key = readStoredApiKey();
    if (key) return key;
    const entered = global.window && typeof global.window.prompt === 'function'
      ? global.window.prompt('Enter the TechPulse API key (API_SECRET_KEY on the server):')
      : null;
    key = entered ? entered.trim() : '';
    if (!key) return null;
    try {
      if (global.localStorage) global.localStorage.setItem(API_KEY_STORAGE, key);
    } catch (e) { /* storage unavailable */ }
    return key;
  }

  let apiErrorTimer = null;
  function showApiError(message) {
    const doc = global.document;
    if (!doc) return;
    let el = doc.getElementById('api-error-banner');
    if (!el && doc.body) {
      el = doc.createElement('div');
      el.id = 'api-error-banner';
      el.setAttribute('role', 'alert');
      el.className = 'fixed bottom-4 left-4 right-4 sm:left-auto sm:max-w-md z-[100] flex items-start gap-3 p-3 rounded-xl bg-slate-900/95 backdrop-blur-sm border border-rose-500/40 text-rose-300 text-xs font-medium shadow-lg';
      const span = doc.createElement('span');
      span.className = 'flex-1 break-words';
      const btn = doc.createElement('button');
      btn.type = 'button';
      btn.setAttribute('aria-label', 'Dismiss');
      btn.className = 'text-rose-300 hover:text-white font-bold px-1';
      btn.textContent = '\u00d7';
      btn.addEventListener('click', () => el.classList.add('hidden'));
      el.appendChild(span);
      el.appendChild(btn);
      doc.body.appendChild(el);
    }
    if (!el) return;
    const target = el.firstChild || el;
    target.textContent = String(message);
    el.classList.remove('hidden');
    if (typeof global.clearTimeout === 'function') global.clearTimeout(apiErrorTimer);
    if (typeof global.setTimeout === 'function') {
      apiErrorTimer = global.setTimeout(() => el.classList.add('hidden'), 8000);
    }
  }

  function showDiagnosticWarning(message) {
    const doc = global.document;
    if (!doc) return;
    const banner = doc.getElementById('diagnostic-warning-banner');
    if (!banner) return;
    if (!message) {
      banner.textContent = '';
      banner.classList.add('hidden');
      return;
    }
    banner.textContent = String(message);
    banner.classList.remove('hidden');
  }

  async function reportApiFailure(res) {
    let message = 'Request failed (HTTP ' + res.status + ').';
    try {
      const body = await res.clone().json();
      if (body && typeof body.detail === 'string' && body.detail) {
        message = body.detail;
      } else if (body && body.detail && typeof body.detail.detail === 'string' && body.detail.detail) {
        message = body.detail.detail;
      } else if (body && body.detail && typeof body.detail.message === 'string' && body.detail.message) {
        message = body.detail.message;
      }
    } catch (e) { /* keep generic message */ }
    try { showApiError(message); } catch (e) { /* ignore */ }
  }

  async function apiFetch(url, options = {}) {
    const tp = global.TechPulse || {};
    const method = String(options.method || 'GET').toUpperCase();
    const send = (key) => {
      const headers = new global.Headers(options.headers || {});
      if (key && !headers.has('X-API-Key')) headers.set('X-API-Key', key);
      if (MUTATING_METHODS.has(method) && !headers.has('X-CSRF-Token')) {
        const csrf = tp.auth && typeof tp.auth.getCsrfToken === 'function' ? tp.auth.getCsrfToken() : '';
        if (csrf) headers.set('X-CSRF-Token', csrf);
      }
      const fetchOpts = { ...options, headers };
      if (!fetchOpts.credentials) fetchOpts.credentials = 'same-origin';
      return global.fetch(url, fetchOpts);
    };

    const authStatus = tp.auth && typeof tp.auth.getLastStatus === 'function' ? tp.auth.getLastStatus() : null;
    const sessionActive = Boolean(
      (tp.auth && typeof tp.auth.isSessionAuthActive === 'function' && tp.auth.isSessionAuthActive()) ||
      (authStatus && authStatus.security_acceptance_active === true && authStatus.authenticated === true)
    );
    if (sessionActive) clearStoredApiKey();
    const sentKey = sessionActive ? '' : readStoredApiKey();
    let res = await send(sentKey);
    if (res.status === 401 && !String(url).startsWith('/auth/')) {
      const useSessionAuth = Boolean(
        sessionActive ||
        (authStatus && authStatus.security_acceptance_active === true && authStatus.account_configured === true)
      );
      const explicitLegacyKeyMode = Boolean(authStatus && authStatus.security_acceptance_active === false);
      if (useSessionAuth) {
        if (typeof tp.auth.handleUnauthorized === 'function') {
          tp.auth.handleUnauthorized(url, res);
        }
      } else if (explicitLegacyKeyMode && !options.skipKeyPrompt) {
        if (sentKey && readStoredApiKey() === sentKey) clearStoredApiKey();
        const retryKey = getApiKey();
        if (retryKey) {
          res = await send(retryKey);
          if (res.status === 401 && readStoredApiKey() === retryKey) clearStoredApiKey();
        }
      }
    }
    if (!res.ok && !options.suppressErrorBanner) {
      await reportApiFailure(res);
    }
    return res;
  }

  const THEME_LABELS = {
    'tokyo-night': 'Tokyo Night',
    cyberpunk: 'Cyberpunk',
    midnight: 'Midnight',
    oled: 'OLED',
    cobalt: 'Cobalt',
    nordic: 'Nordic',
    amber: 'Amber',
  };

  function setTheme(themeName) {
    const chosen = THEMES.includes(themeName) ? themeName : 'tokyo-night';
    const doc = global.document;
    if (doc && doc.documentElement) {
      doc.documentElement.setAttribute('data-theme', chosen);
    }
    try {
      if (global.localStorage) global.localStorage.setItem('techpulse-theme', chosen);
    } catch (e) { /* storage unavailable */ }
    if (!doc) return;
    const labelEl = doc.getElementById('theme-dropdown-label');
    if (labelEl) labelEl.textContent = THEME_LABELS[chosen] || chosen;
    const swatchEl = doc.getElementById('theme-dropdown-swatch');
    if (swatchEl) swatchEl.className = 'studio-swatch swatch-' + chosen;
    const dropdown = doc.getElementById('theme-dropdown');
    if (dropdown && typeof dropdown.removeAttribute === 'function') dropdown.removeAttribute('open');
    THEMES.forEach((t) => {
      const btn = doc.getElementById('btn-theme-' + t);
      if (!btn) return;
      if (t === chosen) {
        btn.className = 'theme-pill inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-[11px] font-semibold whitespace-nowrap transition';
        btn.setAttribute('aria-pressed', 'true');
      } else {
        btn.className = 'theme-pill inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-[11px] whitespace-nowrap transition';
        btn.setAttribute('aria-pressed', 'false');
      }
    });
  }

  function initTheme() {
    let savedTheme = 'tokyo-night';
    try {
      if (global.localStorage) savedTheme = global.localStorage.getItem('techpulse-theme') || 'tokyo-night';
    } catch (e) { /* ignore */ }
    setTheme(savedTheme);
  }

  const dialogState = new WeakMap();

  function isElementHiddenOrDisabled(el, root) {
    if (!el || el.disabled) return true;
    const type = typeof el.getAttribute === 'function' ? el.getAttribute('type') : el.type;
    if (String(type || '').toLowerCase() === 'hidden') return true;
    let cur = el;
    while (cur && cur !== root) {
      if (cur.classList && typeof cur.classList.contains === 'function' && cur.classList.contains('hidden')) {
        return true;
      }
      if (typeof cur.getAttribute === 'function' && cur.getAttribute('aria-hidden') === 'true') {
        return true;
      }
      cur = cur.parentElement || null;
    }
    return false;
  }

  function getFocusableElements(modalEl) {
    if (!modalEl || typeof modalEl.querySelectorAll !== 'function') return [];
    const candidates = Array.from(modalEl.querySelectorAll(
      'a[href], button, input, select, textarea, [tabindex]'
    ));
    return candidates.filter((el) => {
      if (isElementHiddenOrDisabled(el, modalEl)) return false;
      const tabAttr = typeof el.getAttribute === 'function' ? el.getAttribute('tabindex') : null;
      if (tabAttr === '-1') return false;
      return true;
    });
  }

  function closeModal(modalEl) {
    if (!modalEl) return;
    if (modalEl.classList && typeof modalEl.classList.add === 'function') {
      modalEl.classList.add('hidden');
    }
    const state = dialogState.get(modalEl);
    if (state) {
      const doc = global.document;
      if (doc && typeof doc.removeEventListener === 'function' && state.keydownHandler) {
        doc.removeEventListener('keydown', state.keydownHandler);
      }
      dialogState.delete(modalEl);
      const trigger = state.triggerEl;
      if (trigger && trigger.isConnected !== false && typeof trigger.focus === 'function') {
        trigger.focus();
      }
    }
  }

  function openModal(modalEl, opts = {}) {
    if (!modalEl) return;
    const doc = global.document;
    const prev = dialogState.get(modalEl);
    if (prev && doc && typeof doc.removeEventListener === 'function' && prev.keydownHandler) {
      doc.removeEventListener('keydown', prev.keydownHandler);
    }
    const triggerEl = opts.triggerEl ||
      (doc && doc.activeElement && doc.activeElement !== doc.body ? doc.activeElement : null);

    if (modalEl.classList && typeof modalEl.classList.remove === 'function') {
      modalEl.classList.remove('hidden');
    }

    const onClose = typeof opts.onClose === 'function' ? opts.onClose : () => closeModal(modalEl);

    const keydownHandler = (event) => {
      if (!modalEl.classList || modalEl.classList.contains('hidden')) return;
      if (event.key === 'Escape') {
        if (typeof event.preventDefault === 'function') event.preventDefault();
        onClose();
        return;
      }
      if (event.key === 'Tab') {
        const focusables = getFocusableElements(modalEl);
        if (!focusables.length) {
          if (typeof event.preventDefault === 'function') event.preventDefault();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = doc ? doc.activeElement : null;
        if (event.shiftKey) {
          if (active === first || !focusables.includes(active)) {
            if (typeof event.preventDefault === 'function') event.preventDefault();
            if (typeof last.focus === 'function') last.focus();
          }
        } else if (active === last || !focusables.includes(active)) {
          if (typeof event.preventDefault === 'function') event.preventDefault();
          if (typeof first.focus === 'function') first.focus();
        }
      }
    };

    dialogState.set(modalEl, { triggerEl, onClose, keydownHandler });
    if (doc && typeof doc.addEventListener === 'function') {
      doc.addEventListener('keydown', keydownHandler);
    }

    const focusables = getFocusableElements(modalEl);
    const initial = opts.initialFocusEl && !isElementHiddenOrDisabled(opts.initialFocusEl, modalEl)
      ? opts.initialFocusEl
      : (focusables[0] || modalEl);
    if (initial && typeof initial.focus === 'function') {
      initial.focus();
    }
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.DOMAIN_IDS = DOMAIN_IDS;
  TechPulse.DOMAIN_STYLES = DOMAIN_STYLES;
  TechPulse.THEMES = THEMES;
  TechPulse.api = {
    API_KEY_STORAGE,
    escapeHtml,
    safeUrl,
    readStoredApiKey,
    clearStoredApiKey,
    getApiKey,
    showApiError,
    showDiagnosticWarning,
    reportApiFailure,
    apiFetch,
    setTheme,
    initTheme,
    reportAssetError,
    getAssetErrors: () => assetErrors.slice(),
  };
  TechPulse.dialog = {
    openModal,
    closeModal,
    getFocusableElements,
  };
  TechPulse.state = TechPulse.state || {};
  TechPulse.episodes = TechPulse.episodes || {};
  TechPulse.audio = TechPulse.audio || {};
  TechPulse.briefings = TechPulse.briefings || {};
  TechPulse.practice = TechPulse.practice || {};
  TechPulse.export = TechPulse.export || {};
  TechPulse.chat = TechPulse.chat || null;
  TechPulse.auth = TechPulse.auth || null;
  TechPulse.settings = TechPulse.settings || null;
  TechPulse.health = TechPulse.health || null;
  TechPulse.modules = { ...(TechPulse.modules || {}), api: true };

  global.TechPulse = TechPulse;
  global.__tpAssetError = reportAssetError;
  global.DOMAIN_IDS = DOMAIN_IDS;
  global.DOMAIN_STYLES = DOMAIN_STYLES;
  global.API_KEY_STORAGE = API_KEY_STORAGE;
  global.escapeHtml = escapeHtml;
  global.safeUrl = safeUrl;
  global.readStoredApiKey = readStoredApiKey;
  global.clearStoredApiKey = clearStoredApiKey;
  global.getApiKey = getApiKey;
  global.showApiError = showApiError;
  global.showDiagnosticWarning = showDiagnosticWarning;
  global.reportApiFailure = reportApiFailure;
  global.apiFetch = apiFetch;
  global.setTheme = setTheme;
})(typeof globalThis !== 'undefined' ? globalThis : window);
