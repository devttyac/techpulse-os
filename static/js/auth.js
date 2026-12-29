/**
 * TechPulse OS — Sole-Admin Session Auth, First-Boot Welcome Setup, MFA & Transport Warning
 * (TP24, TP40)
 * Uses cookie-backed sessions (credentials: 'same-origin') and in-memory CSRF tokens only.
 * Never persists session tokens, CSRF tokens, MFA secrets, or recovery codes in Web Storage.
 */
(function (global) {
  'use strict';

  let csrfToken = '';
  let lastStatus = null;
  let initialized = false;
  let manualAccountPanelOpen = false;

  function closeAccountDropdown() {
    const dd = el('account-menu-dropdown');
    if (dd && typeof dd.removeAttribute === 'function') {
      dd.removeAttribute('open');
    }
  }

  function requiresStandaloneAuth(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return false;
    if (snapshot.authenticated === true) return false;
    if (isWelcomeSetupOpen(snapshot)) return true;
    return Boolean(
      snapshot.security_acceptance_active === true &&
      (snapshot.account_configured === true || snapshot.account_present === true)
    );
  }

  function syncShellVisibility(showAuthView, allowBackToStudio) {
    show('auth-modal', showAuthView);
    show('auth-modal-close', Boolean(allowBackToStudio));
    if (showAuthView) {
      show('settings-modal', false);
      show('tp-studio-shell', false);
    } else {
      const settingsEl = el('settings-modal');
      const settingsOpen = Boolean(settingsEl && settingsEl.classList && !settingsEl.classList.contains('hidden'));
      if (!settingsOpen) {
        show('tp-studio-shell', true);
      }
    }
  }

  function el(id) {
    return global.document ? global.document.getElementById(id) : null;
  }

  function setText(id, text) {
    const node = el(id);
    if (node) node.textContent = text == null ? '' : String(text);
  }

  function show(id, visible) {
    const node = el(id);
    if (!node || !node.classList) return;
    if (visible) node.classList.remove('hidden');
    else node.classList.add('hidden');
  }

  function clearValue(id) {
    const node = el(id);
    if (node) node.value = '';
  }

  function clearVolatileMfaSecrets() {
    setText('auth-mfa-secret', '');
    setText('auth-mfa-uri', '');
    show('auth-mfa-pending-panel', false);
    const list = el('auth-mfa-recovery-codes-list');
    if (list) {
      if (typeof list.replaceChildren === 'function') list.replaceChildren();
      else list.textContent = '';
    }
    show('auth-mfa-recovery-codes-panel', false);
  }

  function clearSensitiveInputs() {
    for (const id of [
      'auth-setup-password',
      'auth-setup-bootstrap-token',
      'auth-login-password',
      'auth-login-totp',
      'auth-login-recovery',
      'auth-mfa-enroll-password',
      'auth-mfa-enroll-current-code',
      'auth-mfa-verify-code',
      'auth-mfa-disable-password',
      'auth-mfa-disable-code',
    ]) {
      clearValue(id);
    }
  }

  function isBootstrapTokenRequired(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return true;
    if (snapshot.bootstrap_token_required === false) return false;
    if (snapshot.bootstrap_state && snapshot.bootstrap_state.bootstrap_token_required === false) return false;
    return true;
  }

  function isWelcomeSetupOpen(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return false;
    if (snapshot.setup_open !== true || snapshot.authenticated === true) return false;
    if (snapshot.account_present === false) return true;
    if (snapshot.bootstrap_state && snapshot.bootstrap_state.account_present === false && snapshot.account_configured !== true) {
      return true;
    }
    return false;
  }

  async function readJsonSafe(res) {
    try {
      return await res.json();
    } catch (e) {
      return null;
    }
  }

  function formatErrorDetail(body, status) {
    if (!body) return 'Authentication request failed (HTTP ' + status + ').';
    const d = body.detail;
    if (typeof d === 'string' && d) return d;
    if (Array.isArray(d) && d.length) {
      return d.map((item) => {
        if (!item || typeof item !== 'object') return String(item);
        const loc = Array.isArray(item.loc) ? item.loc.join('.') : '';
        return (loc ? loc + ': ' : '') + (item.msg || 'invalid value');
      }).join('; ');
    }
    if (d && typeof d === 'object') {
      return d.detail || d.message || d.reason || d.code || ('Authentication request failed (HTTP ' + status + ').');
    }
    if (typeof body.status === 'string' && body.status) return body.status;
    return 'Authentication request failed (HTTP ' + status + ').';
  }

  function applyTransportAndAcceptance(snapshot) {
    const transport = snapshot && snapshot.transport && typeof snapshot.transport === 'object'
      ? snapshot.transport
      : null;

    const warningMessages = [];
    if (transport && typeof transport.transport_warning === 'string' && transport.transport_warning.trim()) {
      warningMessages.push(transport.transport_warning.trim());
    }
    if (transport && transport.allowed === false) {
      warningMessages.push('Auth transport blocked: ' + (transport.block_reason || 'transport_blocked'));
    }

    if (warningMessages.length) {
      const joined = warningMessages.join(' ');
      setText('transport-warning-banner', joined);
      show('transport-warning-banner', true);
      setText('auth-transport-warning', joined);
      show('auth-transport-warning', true);
    } else {
      setText('transport-warning-banner', '');
      show('transport-warning-banner', false);
      setText('auth-transport-warning', '');
      show('auth-transport-warning', false);
    }

    const acceptanceActive = Boolean(snapshot && snapshot.security_acceptance_active === true);
    if (snapshot && !acceptanceActive) {
      const preserved = snapshot.programmatic_api_auth_preserved !== false
        ? ' Programmatic X-API-Key access remains supported where configured.'
        : '';
      setText(
        'auth-acceptance-notice',
        'Admin session authentication is pending independent security acceptance (503 on mutating /auth/* routes).' + preserved
      );
      show('auth-acceptance-notice', true);
    } else {
      setText('auth-acceptance-notice', '');
      show('auth-acceptance-notice', false);
    }
  }

  function renderAuthStatus(snapshot) {
    lastStatus = snapshot && typeof snapshot === 'object' ? snapshot : null;

    if (!lastStatus) {
      csrfToken = '';
      setText('auth-status-badge', 'Auth Unavailable');
      show('auth-setup-panel', false);
      show('auth-login-panel', false);
      show('auth-session-panel', false);
      setText('auth-modal-status', 'Authentication status is unavailable.');
      return;
    }

    if (lastStatus.authenticated === true && typeof lastStatus.csrf_token === 'string') {
      csrfToken = lastStatus.csrf_token;
    } else if (lastStatus.authenticated !== true) {
      csrfToken = '';
    }

    applyTransportAndAcceptance(lastStatus);

    const acceptanceActive = lastStatus.security_acceptance_active === true;
    const authenticated = lastStatus.authenticated === true;
    const setupOpen = lastStatus.setup_open === true;
    const accountConfigured = lastStatus.account_configured === true || lastStatus.account_present === true;
    const tokenRequired = isBootstrapTokenRequired(lastStatus);
    show('auth-setup-bootstrap-row', tokenRequired);

    if (!acceptanceActive) {
      setText('auth-status-badge', 'Auth Pending');
      setText('topbar-account-caption', 'Auth pending acceptance');
      setText('topbar-mfa-link-label', 'Auth Status');
      show('topbar-logout-btn', false);
    } else if (authenticated) {
      setText('auth-status-badge', 'Admin: ' + (lastStatus.username || 'Signed In'));
      setText('topbar-account-caption', 'Signed in as ' + (lastStatus.username || 'admin'));
      setText('topbar-mfa-link-label', 'MFA & Password');
      show('topbar-logout-btn', true);
    } else if (setupOpen) {
      setText('auth-status-badge', 'Create Admin');
      setText('topbar-account-caption', 'First-run admin setup');
      setText('topbar-mfa-link-label', 'Create Admin Account');
      show('topbar-logout-btn', false);
    } else if (accountConfigured) {
      setText('auth-status-badge', 'Sign In');
      setText('topbar-account-caption', 'Not signed in');
      setText('topbar-mfa-link-label', 'Sign In');
      show('topbar-logout-btn', false);
    } else {
      setText('auth-status-badge', 'Auth Blocked');
      setText('topbar-account-caption', 'Authentication unavailable');
      setText('topbar-mfa-link-label', 'Auth Status');
      show('topbar-logout-btn', false);
    }

    if (authenticated) {
      setText('auth-modal-title', 'MFA & Session Security');
      setText('auth-modal-subtitle', 'Manage authenticator TOTP, recovery codes, or sign out.');
      show('auth-setup-panel', false);
      show('auth-login-panel', false);
      show('auth-session-panel', true);
      show('auth-mfa-step', false);
      setText('auth-session-user', 'Signed in as ' + (lastStatus.username || 'admin'));
      const expParts = [];
      if (lastStatus.session_expires_at_utc) expParts.push('Expires: ' + lastStatus.session_expires_at_utc);
      if (lastStatus.session_idle_expires_at_utc) expParts.push('Idle limit: ' + lastStatus.session_idle_expires_at_utc);
      setText('auth-session-expiry', expParts.join(' · ') || 'Active admin session');

      const mfaEnabled = lastStatus.mfa_enabled === true;
      const mfaPending = lastStatus.mfa_pending === true;
      setText('auth-mfa-status-text', mfaEnabled ? 'Enabled' : (mfaPending ? 'Pending verification' : 'Disabled'));
      const rem = Number.isInteger(lastStatus.recovery_codes_remaining) ? lastStatus.recovery_codes_remaining : 0;
      setText('auth-mfa-recovery-remaining', 'Single-use recovery codes remaining: ' + rem);
      show('auth-mfa-disable-panel', mfaEnabled);
      setText('auth-modal-status', '');
      syncShellVisibility(manualAccountPanelOpen, true);
      return;
    }

    const forceStandalone = requiresStandaloneAuth(lastStatus);
    const lockWithoutEscape = Boolean(acceptanceActive && forceStandalone);

    show('auth-session-panel', false);
    if (setupOpen) {
      setText('auth-modal-title', 'Create Admin Account');
      setText('auth-modal-subtitle', 'Set up your private TechPulse Studio administrator account.');
      setText('auth-setup-heading', 'Create Admin Account');
      show('auth-setup-panel', true);
      show('auth-login-panel', false);
      setText('auth-modal-status', '');
    } else if (accountConfigured) {
      setText('auth-modal-title', 'Sign in');
      setText('auth-modal-subtitle', 'Access your private audio studio and saved library.');
      show('auth-setup-panel', false);
      show('auth-login-panel', true);
      setText('auth-modal-status', '');
    } else {
      setText('auth-modal-title', 'Studio Authentication');
      setText('auth-modal-subtitle', 'Sole-admin cookie session');
      show('auth-setup-panel', false);
      show('auth-login-panel', false);
      const bs = lastStatus.bootstrap_state || {};
      const reason = lastStatus.fail_closed_reason || bs.marker_state || 'auth_unavailable';
      setText('auth-modal-status', 'Sole-admin auth is closed or unavailable (' + reason + ').');
    }

    if (forceStandalone || manualAccountPanelOpen) {
      syncShellVisibility(true, !lockWithoutEscape);
    } else {
      syncShellVisibility(false, true);
    }
  }

  async function authFetch(url, options = {}) {
    const fetchFn = global.fetch;
    if (typeof fetchFn !== 'function') {
      throw new Error('fetch is unavailable');
    }
    const method = String(options.method || 'GET').toUpperCase();
    const headers = Object.assign({ Accept: 'application/json' }, options.headers || {});
    if (method !== 'GET' && method !== 'HEAD') {
      if (!headers['Content-Type'] && !headers['content-type']) {
        headers['Content-Type'] = 'application/json';
      }
      if (options.sendCsrf && csrfToken && !headers['X-CSRF-Token']) {
        headers['X-CSRF-Token'] = csrfToken;
      }
    }
    return fetchFn(url, {
      method,
      headers,
      body: options.body,
      credentials: 'same-origin',
    });
  }

  async function refreshAuthStatus() {
    try {
      const res = await authFetch('/auth/status', { method: 'GET' });
      const body = await readJsonSafe(res);
      if (res.ok && body && typeof body === 'object') {
        renderAuthStatus(body);
        return body;
      }
      renderAuthStatus(null);
      setText('auth-modal-status', formatErrorDetail(body, res.status));
      return null;
    } catch (e) {
      renderAuthStatus(null);
      return null;
    }
  }

  async function submitSetup(event) {
    if (event && typeof event.preventDefault === 'function') event.preventDefault();
    const username = (el('auth-setup-username') && el('auth-setup-username').value || '').trim();
    const password = (el('auth-setup-password') && el('auth-setup-password').value) || '';
    const tokenRequired = isBootstrapTokenRequired(lastStatus);
    const bootstrapToken = tokenRequired
      ? ((el('auth-setup-bootstrap-token') && el('auth-setup-bootstrap-token').value) || '').trim()
      : '';

    if (!username || !password || (tokenRequired && !bootstrapToken)) {
      setText(
        'auth-setup-status',
        tokenRequired
          ? 'Username, password, and one-use bootstrap token are required.'
          : 'Admin username and password are required.'
      );
      return { ok: false, reason: 'validation_error' };
    }

    setText('auth-setup-status', 'Creating admin account...');
    try {
      const res = await authFetch('/auth/setup', {
        method: 'POST',
        body: JSON.stringify({ username, password, bootstrap_token: tokenRequired ? bootstrapToken : '' }),
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        const msg = formatErrorDetail(body, res.status);
        setText('auth-setup-status', msg);
        if (res.status === 503) {
          setText('auth-acceptance-notice', msg);
          show('auth-acceptance-notice', true);
        }
        return { ok: false, status: res.status, detail: msg };
      }
      if (body && typeof body.csrf_token === 'string') csrfToken = body.csrf_token;
      clearValue('auth-setup-password');
      clearValue('auth-setup-bootstrap-token');
      if (body && body.transport_warning) {
        setText('auth-transport-warning', body.transport_warning);
        show('auth-transport-warning', true);
      }
      setText('auth-setup-status', 'Admin account created. Signed in as ' + (body.username || username) + '.');
      manualAccountPanelOpen = false;
      await refreshAuthStatus();
      const tp = global.TechPulse || {};
      if (tp.episodes && typeof tp.episodes.loadEpisodesFromBackend === 'function') {
        const curEp = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
        if (!curEp) tp.episodes.loadEpisodesFromBackend();
      }
      return { ok: true, data: body };
    } catch (e) {
      setText('auth-setup-status', 'Admin setup request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function submitLogin(event) {
    if (event && typeof event.preventDefault === 'function') event.preventDefault();
    const username = (el('auth-login-username') && el('auth-login-username').value || '').trim();
    const password = (el('auth-login-password') && el('auth-login-password').value) || '';
    const totpCode = (el('auth-login-totp') && el('auth-login-totp').value || '').trim();
    const recoveryCode = (el('auth-login-recovery') && el('auth-login-recovery').value || '').trim();

    if (!username || !password) {
      setText('auth-login-status', 'Username and password are required.');
      return { ok: false, reason: 'validation_error' };
    }

    const payload = { username, password };
    if (totpCode) payload.totp_code = totpCode;
    if (recoveryCode) payload.recovery_code = recoveryCode;

    setText('auth-login-status', 'Signing in...');
    try {
      const res = await authFetch('/auth/login', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      const body = await readJsonSafe(res);
      if (res.status === 401 && body && (body.status === 'mfa_required' || body.detail === 'mfa_required')) {
        show('auth-mfa-step', true);
        setText('auth-login-status', 'Authenticator TOTP code or single-use recovery code required.');
        return { ok: false, status: 401, mfa_required: true };
      }
      if (!res.ok) {
        const msg = formatErrorDetail(body, res.status);
        setText('auth-login-status', msg);
        if (res.status === 503) {
          setText('auth-acceptance-notice', msg);
          show('auth-acceptance-notice', true);
        }
        return { ok: false, status: res.status, detail: msg };
      }
      if (body && typeof body.csrf_token === 'string') csrfToken = body.csrf_token;
      clearValue('auth-login-password');
      clearValue('auth-login-totp');
      clearValue('auth-login-recovery');
      show('auth-mfa-step', false);
      if (body && body.transport_warning) {
        setText('auth-transport-warning', body.transport_warning);
        show('auth-transport-warning', true);
      }
      setText('auth-login-status', 'Signed in.');
      manualAccountPanelOpen = false;
      await refreshAuthStatus();
      const tp = global.TechPulse || {};
      if (tp.episodes && typeof tp.episodes.loadEpisodesFromBackend === 'function') {
        const curEp = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
        if (!curEp) tp.episodes.loadEpisodesFromBackend();
      }
      return { ok: true, data: body };
    } catch (e) {
      setText('auth-login-status', 'Sign-in request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function logout() {
    closeAccountDropdown();
    try {
      const res = await authFetch('/auth/logout', {
        method: 'POST',
        sendCsrf: true,
        body: JSON.stringify({}),
      });
      const body = await readJsonSafe(res);
      if (!res.ok && res.status !== 401) {
        setText('auth-modal-status', formatErrorDetail(body, res.status));
        return { ok: false, status: res.status };
      }
      csrfToken = '';
      manualAccountPanelOpen = false;
      clearVolatileMfaSecrets();
      clearSensitiveInputs();
      setText('auth-modal-status', 'Signed out.');
      await refreshAuthStatus();
      return { ok: true };
    } catch (e) {
      setText('auth-modal-status', 'Sign-out request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function startMfaEnroll() {
    const password = (el('auth-mfa-enroll-password') && el('auth-mfa-enroll-password').value) || '';
    const factor = (el('auth-mfa-enroll-current-code') && el('auth-mfa-enroll-current-code').value || '').trim();
    const isTotp = /^[0-9]{6}$/.test(factor);
    const bodyPayload = {
      password: password || null,
      totp_code: factor ? (isTotp ? factor : null) : null,
      recovery_code: factor ? (isTotp ? null : factor) : null,
    };

    try {
      const res = await authFetch('/auth/mfa/enroll', {
        method: 'POST',
        sendCsrf: true,
        body: JSON.stringify(bodyPayload),
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('auth-modal-status', formatErrorDetail(body, res.status));
        return { ok: false, status: res.status };
      }
      clearValue('auth-mfa-enroll-password');
      clearValue('auth-mfa-enroll-current-code');
      setText('auth-mfa-secret', (body && body.enrollment_secret) || '');
      setText('auth-mfa-uri', (body && body.enrollment_uri) || '');
      show('auth-mfa-pending-panel', true);
      setText('auth-modal-status', 'MFA enrollment staged. Enter a 6-digit TOTP code to verify and activate.');
      return { ok: true, data: body };
    } catch (e) {
      setText('auth-modal-status', 'MFA enrollment request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function verifyMfaEnroll() {
    const totpCode = (el('auth-mfa-verify-code') && el('auth-mfa-verify-code').value || '').trim();
    if (!totpCode) {
      setText('auth-modal-status', 'Enter the 6-digit TOTP code to activate MFA.');
      return { ok: false, reason: 'validation_error' };
    }

    try {
      const res = await authFetch('/auth/mfa/verify', {
        method: 'POST',
        sendCsrf: true,
        body: JSON.stringify({ totp_code: totpCode }),
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('auth-modal-status', formatErrorDetail(body, res.status));
        return { ok: false, status: res.status };
      }
      if (body && typeof body.csrf_token === 'string') csrfToken = body.csrf_token;
      clearValue('auth-mfa-verify-code');
      setText('auth-mfa-secret', '');
      setText('auth-mfa-uri', '');
      show('auth-mfa-pending-panel', false);

      const list = el('auth-mfa-recovery-codes-list');
      const codes = body && Array.isArray(body.recovery_codes) ? body.recovery_codes : [];
      if (list && global.document) {
        if (typeof list.replaceChildren === 'function') list.replaceChildren();
        else list.textContent = '';
        codes.forEach((code) => {
          const li = global.document.createElement('li');
          li.textContent = String(code);
          list.appendChild(li);
        });
      }
      show('auth-mfa-recovery-codes-panel', codes.length > 0);
      setText('auth-modal-status', 'MFA activated. Store your single-use recovery codes safely.');
      await refreshAuthStatus();
      return { ok: true, data: body };
    } catch (e) {
      setText('auth-modal-status', 'MFA verification request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function disableMfa() {
    const password = (el('auth-mfa-disable-password') && el('auth-mfa-disable-password').value) || '';
    const factor = (el('auth-mfa-disable-code') && el('auth-mfa-disable-code').value || '').trim();
    if (!password || !factor) {
      setText('auth-modal-status', 'Current password and TOTP or recovery code are required to disable MFA.');
      return { ok: false, reason: 'validation_error' };
    }
    const isTotp = /^[0-9]{6}$/.test(factor);
    const payload = {
      password,
      totp_code: isTotp ? factor : null,
      recovery_code: isTotp ? null : factor,
    };

    try {
      const res = await authFetch('/auth/mfa/disable', {
        method: 'POST',
        sendCsrf: true,
        body: JSON.stringify(payload),
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('auth-modal-status', formatErrorDetail(body, res.status));
        return { ok: false, status: res.status };
      }
      if (body && typeof body.csrf_token === 'string') csrfToken = body.csrf_token;
      clearVolatileMfaSecrets();
      clearValue('auth-mfa-disable-password');
      clearValue('auth-mfa-disable-code');
      setText('auth-modal-status', 'MFA disabled.');
      await refreshAuthStatus();
      return { ok: true, data: body };
    } catch (e) {
      setText('auth-modal-status', 'MFA disable request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  function showAuthDialog(opts = {}) {
    const tp = global.TechPulse || {};
    const modal = el('auth-modal');
    const lockWithoutEscape = Boolean(
      lastStatus &&
      lastStatus.security_acceptance_active === true &&
      requiresStandaloneAuth(lastStatus)
    );
    syncShellVisibility(true, !lockWithoutEscape);
    if (modal && tp.dialog && typeof tp.dialog.openModal === 'function') {
      tp.dialog.openModal(modal, {
        triggerEl: opts.triggerEl,
        initialFocusEl: opts.initialFocusEl || el('auth-modal-close'),
        onClose: () => {
          if (!lockWithoutEscape) closeAuthModal();
        },
      });
    }
  }

  function openAuthModal(opts = {}) {
    closeAccountDropdown();
    manualAccountPanelOpen = true;
    showAuthDialog(opts);
    return refreshAuthStatus();
  }

  function closeAuthModal() {
    if (lastStatus && lastStatus.security_acceptance_active === true && requiresStandaloneAuth(lastStatus)) {
      return;
    }
    manualAccountPanelOpen = false;
    const tp = global.TechPulse || {};
    const modal = el('auth-modal');
    if (modal && tp.dialog && typeof tp.dialog.closeModal === 'function') {
      tp.dialog.closeModal(modal);
    } else {
      show('auth-modal', false);
    }
    syncShellVisibility(false, true);
    clearVolatileMfaSecrets();
    clearSensitiveInputs();
  }

  function getCsrfToken() {
    return csrfToken;
  }

  function isSessionAuthActive() {
    return Boolean(
      lastStatus &&
      lastStatus.security_acceptance_active === true &&
      lastStatus.authenticated === true
    );
  }

  function handleUnauthorized() {
    csrfToken = '';
    if (lastStatus && typeof lastStatus === 'object') {
      lastStatus = { ...lastStatus, authenticated: false };
    }
    setText('auth-status-badge', 'Sign In');
    show('auth-session-panel', false);
    if (lastStatus && (lastStatus.account_configured || lastStatus.account_present)) {
      show('auth-login-panel', true);
    }
    setText('auth-login-status', 'Session expired or unauthorized. Sign in again; unsent form inputs remain preserved.');
    setText('auth-modal-status', 'Session expired or unauthorized.');
    showAuthDialog();
  }

  function bindHandlers() {
    if (initialized || !global.document) return;
    initialized = true;

    const setupForm = el('auth-setup-panel');
    if (setupForm && typeof setupForm.addEventListener === 'function') {
      setupForm.addEventListener('submit', submitSetup);
    }
    const loginForm = el('auth-login-panel');
    if (loginForm && typeof loginForm.addEventListener === 'function') {
      loginForm.addEventListener('submit', submitLogin);
    }

    const clickMap = [
      ['auth-logout-btn', logout],
      ['topbar-logout-btn', logout],
      ['auth-mfa-enroll-start-btn', startMfaEnroll],
      ['auth-mfa-verify-btn', verifyMfaEnroll],
      ['auth-mfa-disable-btn', disableMfa],
    ];
    clickMap.forEach(([id, handler]) => {
      const node = el(id);
      if (node && typeof node.addEventListener === 'function') {
        node.addEventListener('click', handler);
      }
    });

    const tp = global.TechPulse || {};
    if (typeof global.document.addEventListener === 'function' &&
        !(tp.dialog && typeof tp.dialog.openModal === 'function')) {
      global.document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
          const modal = el('auth-modal');
          if (modal && modal.classList && !modal.classList.contains('hidden')) {
            closeAuthModal();
          }
        }
      });
    }
  }

  function applyInitialAuthStatus(snapshot, opts = {}) {
    bindHandlers();
    if (!snapshot || typeof snapshot !== 'object') return null;
    renderAuthStatus(snapshot);
    if (isWelcomeSetupOpen(snapshot) && opts.autoOpenWelcomeSetup !== false) {
      showAuthDialog({
        initialFocusEl: el('auth-setup-username') || el('auth-modal-close'),
      });
    }
    return lastStatus;
  }

  async function initAuth(opts = {}) {
    bindHandlers();
    const snapshot = await refreshAuthStatus();
    if (isWelcomeSetupOpen(snapshot) && opts.autoOpenWelcomeSetup !== false) {
      showAuthDialog({
        initialFocusEl: el('auth-setup-username') || el('auth-modal-close'),
      });
    }
    return snapshot;
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.auth = {
    initAuth,
    applyInitialAuthStatus,
    refreshAuthStatus,
    getCsrfToken,
    isSessionAuthActive,
    isBootstrapTokenRequired,
    isWelcomeSetupOpen,
    handleUnauthorized,
    openAuthModal,
    closeAuthModal,
    submitSetup,
    submitLogin,
    logout,
    startMfaEnroll,
    verifyMfaEnroll,
    disableMfa,
    getLastStatus: () => lastStatus,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), auth: true };
  global.TechPulse = TechPulse;

  global.openAuthModal = openAuthModal;
  global.closeAuthModal = closeAuthModal;
})(typeof globalThis !== 'undefined' ? globalThis : window);
