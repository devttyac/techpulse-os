/**
 * TechPulse OS — Core API, Security, Escaping, Workbench Shell & Dialog Registry
 * (TP30, TP31, TP39, TP40, TP42)
 */
(function (global) {
  'use strict';

  const DOMAIN_IDS = ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];

  const DOMAIN_STYLES = {
    ai: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'ai', label: 'AI & Agents' },
    cloud: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'cloud', label: 'Cloud & Platforms' },
    data: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'data', label: 'Data & Lakehouse' },
    sec: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'sec', label: 'Zero Trust' },
    devops: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'devops', label: 'SRE & eBPF' },
    arch: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'arch', label: 'Distributed' },
    finops: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'finops', label: 'FinOps' },
    gov: { badgeBg: 'tp-dom-badge', dot: 'tp-dom-dot', domain: 'gov', label: 'AI Governance' }
  };

  const API_KEY_STORAGE = 'techpulse_api_key';
  const STUDIO_THEMES = ['cinematic', 'cyberpunk', 'graphite', 'tokyo-night', 'warm-stone', 'nordic'];
  const LEGACY_THEME_ALIASES = {
    oled: 'graphite',
    midnight: 'graphite',
    cobalt: 'graphite',
    amber: 'warm-stone',
  };
  const THEMES = ['cinematic', 'cyberpunk', 'graphite', 'tokyo-night', 'warm-stone', 'nordic', 'oled', 'midnight', 'cobalt', 'amber'];
  const DAYLIGHT_THEMES = new Set(['warm-stone', 'amber', 'nordic']);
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
      el.setAttribute('data-tone', 'err');
      el.className = 'fixed bottom-20 left-4 right-4 sm:left-auto sm:max-w-md z-[100] flex items-start gap-3 p-3 tp-status-box text-xs font-medium';
      const span = doc.createElement('span');
      span.className = 'flex-1 break-words';
      const btn = doc.createElement('button');
      btn.type = 'button';
      btn.setAttribute('aria-label', 'Dismiss');
      btn.className = 'bc-tbtn bc-tbtn-danger px-2 py-0.5 text-xs';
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
        if (!options.skipUnauthorizedHandler && typeof tp.auth.handleUnauthorized === 'function') {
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
    cinematic: 'Cinematic Dark',
    cyberpunk: 'Cyberpunk Studio',
    graphite: 'Console Graphite',
    'tokyo-night': 'Tokyo Night',
    'warm-stone': 'Warm Stone Paper',
    nordic: 'Nordic Daylight',
    oled: 'Console Graphite',
    midnight: 'Console Graphite',
    cobalt: 'Console Graphite',
    amber: 'Warm Stone Paper',
  };

  function setTheme(themeName, opts = {}) {
    const chosen = THEMES.includes(themeName) ? themeName : 'cinematic';
    const canonical = LEGACY_THEME_ALIASES[chosen] || chosen;
    const doc = global.document;
    if (doc && doc.documentElement) {
      doc.documentElement.setAttribute('data-theme', chosen);
      if (doc.documentElement.classList) {
        if (DAYLIGHT_THEMES.has(chosen)) doc.documentElement.classList.remove('dark');
        else doc.documentElement.classList.add('dark');
      }
    }
    if (!opts || opts.persist !== false) {
      try {
        if (global.localStorage) global.localStorage.setItem('techpulse-theme', chosen);
      } catch (e) { /* storage unavailable */ }
    }
    if (!doc) return;
    const labelEl = doc.getElementById('theme-dropdown-label');
    if (labelEl) labelEl.textContent = THEME_LABELS[chosen] || chosen;
    const swatchEl = doc.getElementById('theme-dropdown-swatch');
    if (swatchEl) swatchEl.className = 'studio-swatch swatch-' + canonical;
    const dropdown = doc.getElementById('theme-dropdown');
    if (dropdown && typeof dropdown.removeAttribute === 'function') dropdown.removeAttribute('open');
    STUDIO_THEMES.forEach((t) => {
      const btn = doc.getElementById('btn-theme-' + t);
      if (!btn) return;
      const active = t === canonical;
      btn.className = 'theme-pill inline-flex items-center gap-2 px-2.5 py-1.5 rounded-lg text-xs whitespace-nowrap' + (active ? ' font-semibold' : '');
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  function initTheme() {
    let rawSaved = null;
    try {
      if (global.localStorage) rawSaved = global.localStorage.getItem('techpulse-theme');
    } catch (e) { /* ignore */ }
    const savedTheme = rawSaved || 'cinematic';
    setTheme(savedTheme, { persist: Boolean(rawSaved) });
  }

  function syncProducerExpandUi(isExpanded) {
    const doc = global.document;
    if (!doc) return;
    const drawer = doc.getElementById('right-producer-drawer');
    const expandBtn = doc.getElementById('toggle-producer-expand-btn');
    if (drawer && typeof drawer.setAttribute === 'function') {
      drawer.setAttribute('data-expanded', isExpanded ? 'true' : 'false');
    }
    if (expandBtn) {
      if (typeof expandBtn.setAttribute === 'function') {
        expandBtn.setAttribute('aria-pressed', isExpanded ? 'true' : 'false');
        expandBtn.setAttribute(
          'aria-label',
          isExpanded ? 'Dock Producer AI back to side drawer' : 'Expand Producer AI to centered wide view'
        );
      }
      expandBtn.textContent = isExpanded ? '\u2921 Dock' : '\u2922 Expand';
    }
  }

  function syncMobileScrim() {
    const doc = global.document;
    if (!doc) return;
    const leftDrawer = doc.getElementById('left-archive-drawer');
    const rightDrawer = doc.getElementById('right-producer-drawer');
    const scrim = doc.getElementById('workbench-drawer-scrim');
    if (!scrim || typeof scrim.setAttribute !== 'function') return;
    const leftOpen = Boolean(
      leftDrawer && typeof leftDrawer.getAttribute === 'function' && leftDrawer.getAttribute('data-mobile-open') === 'true'
    );
    const rightOpen = Boolean(
      rightDrawer &&
      typeof rightDrawer.getAttribute === 'function' &&
      (rightDrawer.getAttribute('data-mobile-open') === 'true' ||
        rightDrawer.getAttribute('data-open') === 'true' ||
        rightDrawer.getAttribute('data-expanded') === 'true')
    );
    scrim.setAttribute('data-open', (leftOpen || rightOpen) ? 'true' : 'false');
  }

  function isDrawerCurrentlyOpen(wb, drawer, attrOpen, attrCollapsed) {
    if (drawer && drawer.classList && drawer.classList.contains('hidden')) return false;
    if (drawer && typeof drawer.getAttribute === 'function' && drawer.getAttribute('data-mobile-open') === 'true') return true;
    if (wb && typeof wb.getAttribute === 'function') {
      const rawOpen = wb.getAttribute(attrOpen);
      if (rawOpen !== null && rawOpen !== undefined) {
        return rawOpen === 'true' && wb.getAttribute(attrCollapsed) !== 'true';
      }
    }
    return false;
  }

  function toggleLeftDrawer() {
    const doc = global.document;
    if (!doc) return;
    const wb = doc.getElementById('tp-workbench');
    const drawer = doc.getElementById('left-archive-drawer');
    const btn = doc.getElementById('toggle-left-drawer-btn');
    const currentlyOpen = isDrawerCurrentlyOpen(wb, drawer, 'data-left-open', 'data-left-collapsed');
    const next = !currentlyOpen;
    if (wb && typeof wb.setAttribute === 'function') {
      wb.setAttribute('data-left-open', next ? 'true' : 'false');
      wb.setAttribute('data-left-collapsed', next ? 'false' : 'true');
    }
    if (drawer) {
      if (typeof drawer.setAttribute === 'function') drawer.setAttribute('data-mobile-open', next ? 'true' : 'false');
      if (drawer.classList) {
        if (next) drawer.classList.remove('hidden');
        else drawer.classList.add('hidden');
      }
    }
    if (btn && typeof btn.setAttribute === 'function') btn.setAttribute('aria-expanded', next ? 'true' : 'false');
    syncMobileScrim();
  }

  function toggleRightDrawer() {
    const doc = global.document;
    if (!doc) return;
    const wb = doc.getElementById('tp-workbench');
    const drawer = doc.getElementById('right-producer-drawer');
    const btn = doc.getElementById('toggle-right-drawer-btn');
    const currentlyOpen = isDrawerCurrentlyOpen(wb, drawer, 'data-right-open', 'data-right-collapsed');
    const next = !currentlyOpen;
    if (wb && typeof wb.setAttribute === 'function') {
      wb.setAttribute('data-right-open', next ? 'true' : 'false');
      wb.setAttribute('data-right-collapsed', next ? 'false' : 'true');
    }
    if (drawer) {
      if (typeof drawer.setAttribute === 'function') {
        drawer.setAttribute('data-open', next ? 'true' : 'false');
        drawer.setAttribute('data-mobile-open', next ? 'true' : 'false');
      }
      if (drawer.classList) {
        if (next) drawer.classList.remove('hidden');
        else drawer.classList.add('hidden');
      }
    }
    if (!next) {
      syncProducerExpandUi(false);
    }
    if (btn && typeof btn.setAttribute === 'function') btn.setAttribute('aria-expanded', next ? 'true' : 'false');
    syncMobileScrim();
  }

  function toggleProducerExpand(forceState) {
    const doc = global.document;
    if (!doc) return;
    const wb = doc.getElementById('tp-workbench');
    const drawer = doc.getElementById('right-producer-drawer');
    const rightBtn = doc.getElementById('toggle-right-drawer-btn');
    if (!drawer) return;
    const curExpanded = typeof drawer.getAttribute === 'function' && drawer.getAttribute('data-expanded') === 'true';
    const next = typeof forceState === 'boolean' ? forceState : !curExpanded;
    if (next) {
      if (wb && typeof wb.setAttribute === 'function') {
        wb.setAttribute('data-right-open', 'true');
        wb.setAttribute('data-right-collapsed', 'false');
      }
      if (typeof drawer.setAttribute === 'function') {
        drawer.setAttribute('data-open', 'true');
        drawer.setAttribute('data-mobile-open', 'true');
      }
      if (drawer.classList) drawer.classList.remove('hidden');
      if (rightBtn && typeof rightBtn.setAttribute === 'function') rightBtn.setAttribute('aria-expanded', 'true');
    }
    syncProducerExpandUi(next);
    syncMobileScrim();
  }

  function closeMobileDrawers() {
    const doc = global.document;
    if (!doc) return;
    const wb = doc.getElementById('tp-workbench');
    const leftDrawer = doc.getElementById('left-archive-drawer');
    const rightDrawer = doc.getElementById('right-producer-drawer');
    const leftBtn = doc.getElementById('toggle-left-drawer-btn');
    const rightBtn = doc.getElementById('toggle-right-drawer-btn');
    if (wb && typeof wb.setAttribute === 'function') {
      wb.setAttribute('data-left-open', 'false');
      wb.setAttribute('data-left-collapsed', 'true');
      wb.setAttribute('data-right-open', 'false');
      wb.setAttribute('data-right-collapsed', 'true');
    }
    if (leftDrawer) {
      if (typeof leftDrawer.setAttribute === 'function') leftDrawer.setAttribute('data-mobile-open', 'false');
      if (leftDrawer.classList) leftDrawer.classList.add('hidden');
    }
    if (rightDrawer) {
      if (typeof rightDrawer.setAttribute === 'function') {
        rightDrawer.setAttribute('data-open', 'false');
        rightDrawer.setAttribute('data-mobile-open', 'false');
      }
      if (rightDrawer.classList) rightDrawer.classList.add('hidden');
    }
    syncProducerExpandUi(false);
    if (leftBtn && typeof leftBtn.setAttribute === 'function') leftBtn.setAttribute('aria-expanded', 'false');
    if (rightBtn && typeof rightBtn.setAttribute === 'function') rightBtn.setAttribute('aria-expanded', 'false');
    const provDrawer = doc.getElementById('system-provenance-drawer');
    if (provDrawer && provDrawer.classList && !provDrawer.classList.contains('hidden')) {
      closeProvenanceDrawer();
      return;
    }
    syncMobileScrim();
  }

  let provenanceTriggerEl = null;

  function closeProvenanceDrawer() {
    const doc = global.document;
    if (!doc) return;
    const drawer = doc.getElementById('system-provenance-drawer');
    const btn = doc.getElementById('toggle-provenance-drawer-btn');
    if (drawer) {
      closeModal(drawer);
    }
    if (btn && typeof btn.setAttribute === 'function') btn.setAttribute('aria-expanded', 'false');
    const shell = doc.getElementById('tp-studio-shell');
    const authModal = doc.getElementById('auth-modal');
    const settingsModal = doc.getElementById('settings-modal');
    const authOpen = Boolean(authModal && authModal.classList && !authModal.classList.contains('hidden'));
    const settingsOpen = Boolean(settingsModal && settingsModal.classList && !settingsModal.classList.contains('hidden'));
    if (shell && shell.classList && !authOpen && !settingsOpen) {
      shell.classList.remove('hidden');
    }
    syncMobileScrim();
    if (provenanceTriggerEl && typeof provenanceTriggerEl.focus === 'function') {
      provenanceTriggerEl.focus();
      provenanceTriggerEl = null;
    }
  }

  function toggleProvenanceDrawer() {
    const doc = global.document;
    if (!doc) return;
    const drawer = doc.getElementById('system-provenance-drawer');
    const btn = doc.getElementById('toggle-provenance-drawer-btn');
    if (!drawer || !drawer.classList) return;
    const isHidden = drawer.classList.contains('hidden');
    if (isHidden) {
      const trigger = (doc.activeElement && doc.activeElement !== doc.body) ? doc.activeElement : (btn || null);
      provenanceTriggerEl = trigger;
      const wb = doc.getElementById('tp-workbench');
      const leftDrawer = doc.getElementById('left-archive-drawer');
      const rightDrawer = doc.getElementById('right-producer-drawer');
      const leftBtn = doc.getElementById('toggle-left-drawer-btn');
      const rightBtn = doc.getElementById('toggle-right-drawer-btn');
      if (wb && typeof wb.setAttribute === 'function') {
        wb.setAttribute('data-left-open', 'false');
        wb.setAttribute('data-left-collapsed', 'true');
        wb.setAttribute('data-right-open', 'false');
        wb.setAttribute('data-right-collapsed', 'true');
      }
      if (leftDrawer) {
        if (typeof leftDrawer.setAttribute === 'function') leftDrawer.setAttribute('data-mobile-open', 'false');
        if (leftDrawer.classList) leftDrawer.classList.add('hidden');
      }
      if (rightDrawer) {
        if (typeof rightDrawer.setAttribute === 'function') {
          rightDrawer.setAttribute('data-open', 'false');
          rightDrawer.setAttribute('data-mobile-open', 'false');
        }
        if (rightDrawer.classList) rightDrawer.classList.add('hidden');
      }
      syncProducerExpandUi(false);
      if (leftBtn && typeof leftBtn.setAttribute === 'function') leftBtn.setAttribute('aria-expanded', 'false');
      if (rightBtn && typeof rightBtn.setAttribute === 'function') rightBtn.setAttribute('aria-expanded', 'false');
      syncMobileScrim();

      const shell = doc.getElementById('tp-studio-shell');
      const settingsModal = doc.getElementById('settings-modal');
      if (settingsModal && settingsModal.classList) settingsModal.classList.add('hidden');
      if (shell && shell.classList) shell.classList.add('hidden');
      if (btn && typeof btn.setAttribute === 'function') btn.setAttribute('aria-expanded', 'true');
      const closeBtn = doc.getElementById('close-provenance-drawer-btn');
      openModal(drawer, {
        triggerEl: trigger,
        initialFocusEl: closeBtn,
        onClose: closeProvenanceDrawer,
      });
    } else {
      closeProvenanceDrawer();
    }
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
      if (cur.inert === true || (typeof cur.getAttribute === 'function' && cur.getAttribute('inert') !== null && cur.getAttribute('inert') !== undefined)) {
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
        if (event.defaultPrevented) return;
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
  TechPulse.STUDIO_THEMES = STUDIO_THEMES;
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
  TechPulse.workbench = {
    toggleLeftDrawer,
    toggleRightDrawer,
    toggleProducerExpand,
    closeMobileDrawers,
    toggleProvenanceDrawer,
    closeProvenanceDrawer,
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
  global.toggleLeftDrawer = toggleLeftDrawer;
  global.toggleRightDrawer = toggleRightDrawer;
  global.toggleProducerExpand = toggleProducerExpand;
  global.closeMobileDrawers = closeMobileDrawers;
  global.toggleProvenanceDrawer = toggleProvenanceDrawer;
  global.closeProvenanceDrawer = closeProvenanceDrawer;
})(typeof globalThis !== 'undefined' ? globalThis : window);
