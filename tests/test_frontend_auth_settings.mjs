import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const apiJs = readFileSync(new URL('../static/js/api.js', import.meta.url), 'utf8');
const authJs = readFileSync(new URL('../static/js/auth.js', import.meta.url), 'utf8');
const settingsJs = readFileSync(new URL('../static/js/settings.js', import.meta.url), 'utf8');

function createRuntime(fetchHandler, { promptAnswer = null } = {}) {
  const elements = new Map();
  const docListeners = new Map();

  function makeNode(tag = 'div', id = '') {
    const classes = new Set();
    const attrs = {};
    const listeners = new Map();
    const node = {
      tagName: tag.toUpperCase(),
      id,
      value: '',
      textContent: '',
      innerText: '',
      innerHTML: '',
      disabled: false,
      isConnected: true,
      parentElement: null,
      children: [],
      options: id === 'setting-model' ? [{ value: 'gemini-3.6-flash', textContent: '' }] : undefined,
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
      },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
      },
      replaceChildren(...children) {
        this.children = [];
        children.forEach((c) => this.appendChild(c));
      },
      querySelectorAll() {
        if (this.id === 'auth-modal') {
          return [elements.get('auth-modal-close'), elements.get('auth-login-submit')].filter(Boolean);
        }
        if (this.id === 'settings-modal') {
          return [elements.get('setting-retention'), elements.get('btn-save-settings')].filter(Boolean);
        }
        return [];
      },
      focus() { context.document.activeElement = this; },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      dispatch(type, event = {}) {
        (listeners.get(type) || []).forEach((fn) => fn(event));
      },
    };
    return node;
  }

  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    const node = makeNode('div', match[1]);
    const tagMatch = html.match(new RegExp(`id="${match[1]}"[^>]*class="([^"]*)"`));
    if (tagMatch && tagMatch[1].split(/\s+/).includes('hidden')) {
      node.classList.add('hidden');
    }
    elements.set(match[1], node);
  }

  const localStore = new Map();
  const sessionStore = new Map();
  const promptCalls = [];

  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    document: {
      body: makeNode('body', ''),
      activeElement: null,
      getElementById: (id) => elements.get(id) || null,
      createElement: (tag) => makeNode(tag, ''),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
      removeEventListener(type, fn) {
        if (!docListeners.has(type)) return;
        docListeners.set(type, docListeners.get(type).filter((f) => f !== fn));
      },
      dispatchDoc(type, event = {}) {
        (docListeners.get(type) || []).slice().forEach((fn) => fn(event));
      },
    },
    localStorage: {
      getItem: (k) => (localStore.has(k) ? localStore.get(k) : null),
      setItem: (k, v) => localStore.set(k, String(v)),
      removeItem: (k) => localStore.delete(k),
      keys: () => Array.from(localStore.keys()),
    },
    sessionStorage: {
      getItem: (k) => (sessionStore.has(k) ? sessionStore.get(k) : null),
      setItem: (k, v) => sessionStore.set(k, String(v)),
      removeItem: (k) => sessionStore.delete(k),
      keys: () => Array.from(sessionStore.keys()),
    },
    window: {
      addEventListener() {},
      prompt(msg) {
        promptCalls.push(msg);
        return promptAnswer;
      },
    },
    Headers,
    URL,
    setTimeout: () => 1,
    clearTimeout() {},
    fetch: fetchHandler,
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.sessionStorage = context.sessionStorage;
  context.window.fetch = context.fetch;

  vm.runInContext(apiJs, context, { filename: 'static/js/api.js' });
  vm.runInContext(authJs, context, { filename: 'static/js/auth.js' });
  vm.runInContext(settingsJs, context, { filename: 'static/js/settings.js' });
  return { elements, context, localStore, sessionStore, promptCalls };
}

function jsonReply(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    clone() { return this; },
  };
}

test('TP40/TP24: pending security acceptance surfaces 503 and transport_warning while keeping X-API-Key compatibility', async () => {
  const calls = [];
  let apiCalls = 0;
  const r = createRuntime(async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/auth/status') {
      return jsonReply(200, {
        schema_version: 1,
        security_acceptance_active: false,
        setup_open: true,
        bootstrap_state: { marker_present: true, marker_state: 'fresh_open', account_present: false, setup_open: true, bootstrap_token_configured: true },
        account_configured: false,
        username: null,
        mfa_enabled: false,
        mfa_pending: false,
        recovery_codes_remaining: 0,
        authenticated: false,
        transport: {
          mode: 'private_http_limited_trust',
          allowed: true,
          transport_warning: 'LIMITED-TRUST PRIVATE HTTP MODE: credentials are unencrypted.',
        },
        programmatic_api_auth_preserved: true,
      });
    }
    if (url === '/auth/setup') {
      return jsonReply(503, { detail: 'Admin authentication is pending independent security acceptance' });
    }
    if (url === '/api/settings') {
      apiCalls += 1;
      if (apiCalls === 1) return jsonReply(401, { detail: 'Unauthorized: invalid or missing X-API-Key header' });
      return jsonReply(200, { revision: 1, config: { max_episodes_retained: 14, cron_schedule: '0 7 * * *', timezone_id: 'Asia/Singapore', chat_provider: 'gemini', chat_model: 'gemini-3.6-flash' }, application_status: {} });
    }
    return jsonReply(200, {});
  }, { promptAnswer: 'api-key-test-123' });

  await r.context.TechPulse.auth.initAuth();
  assert.equal(r.context.TechPulse.auth.isSessionAuthActive(), false);
  assert.equal(r.elements.get('auth-acceptance-notice').classList.contains('hidden'), false);
  assert.match(r.elements.get('auth-acceptance-notice').textContent, /pending independent security acceptance/i);
  assert.equal(r.elements.get('transport-warning-banner').classList.contains('hidden'), false);
  assert.match(r.elements.get('auth-transport-warning').textContent, /LIMITED-TRUST PRIVATE HTTP MODE/);
  assert.equal(r.calls?.length ?? calls.length, 1);
  assert.equal(calls[0].options.credentials, 'same-origin');

  // Submitting setup while security_acceptance_active is false surfaces 503 truthfully
  r.elements.get('auth-setup-username').value = 'admin';
  r.elements.get('auth-setup-password').value = 'strongpass123';
  r.elements.get('auth-setup-bootstrap-token').value = 'boot-tok-1';
  const setupRes = await r.context.TechPulse.auth.submitSetup();
  assert.equal(setupRes.ok, false);
  assert.equal(setupRes.status, 503);
  assert.match(r.elements.get('auth-setup-status').textContent, /pending independent security acceptance/i);

  // apiFetch still falls back to X-API-Key compatibility when session auth is not active
  const apiRes = await r.context.apiFetch('/api/settings', { suppressErrorBanner: true });
  assert.equal(apiRes.status, 200);
  assert.equal(r.promptCalls.length, 1);
  assert.equal(r.localStore.get('techpulse_api_key'), 'api-key-test-123');
});

test('TP40/TP24: full setup, login with conditional #auth-mfa-step, MFA enroll/verify/disable, and logout use in-memory CSRF only', async () => {
  const calls = [];
  let state = {
    authenticated: false,
    setup_open: true,
    account_configured: false,
    mfa_enabled: false,
    mfa_pending: false,
    recovery_codes_remaining: 0,
    csrf_token: null,
  };

  const r = createRuntime(async (url, options = {}) => {
    calls.push({ url, options });
    const headers = options.headers || {};
    const body = options.body ? JSON.parse(options.body) : {};

    if (url === '/auth/status') {
      return jsonReply(200, {
        schema_version: 1,
        security_acceptance_active: true,
        setup_open: state.setup_open,
        bootstrap_state: { marker_state: state.setup_open ? 'fresh_open' : 'closed', setup_open: state.setup_open },
        account_configured: state.account_configured,
        username: state.authenticated ? 'soleadmin' : null,
        mfa_enabled: state.mfa_enabled,
        mfa_pending: state.mfa_pending,
        recovery_codes_remaining: state.recovery_codes_remaining,
        authenticated: state.authenticated,
        session_expires_at_utc: state.authenticated ? '2026-12-17T08:00:00Z' : null,
        transport: { mode: 'https_public', allowed: true, transport_warning: null },
      });
    }
    if (url === '/auth/setup') {
      assert.equal(options.credentials, 'same-origin');
      state = { ...state, setup_open: false, account_configured: true, authenticated: true, csrf_token: 'csrf-setup-1' };
      return jsonReply(200, { status: 'setup_complete', username: body.username, mfa_enabled: false, csrf_token: 'csrf-setup-1', transport_warning: null });
    }
    if (url === '/auth/logout') {
      assert.equal(headers['X-CSRF-Token'], state.csrf_token);
      state = { ...state, authenticated: false, csrf_token: null };
      return jsonReply(200, { status: 'logged_out' });
    }
    if (url === '/auth/login') {
      assert.equal(options.credentials, 'same-origin');
      if (!body.totp_code && !body.recovery_code) {
        return jsonReply(401, { status: 'mfa_required', mfa_enabled: true, detail: 'Authenticator or recovery code required' });
      }
      state = { ...state, authenticated: true, csrf_token: 'csrf-login-2' };
      return jsonReply(200, { status: 'authenticated', username: 'soleadmin', mfa_enabled: state.mfa_enabled, csrf_token: 'csrf-login-2' });
    }
    if (url === '/auth/mfa/enroll') {
      assert.equal(headers['X-CSRF-Token'], state.csrf_token);
      state.mfa_pending = true;
      return jsonReply(200, { status: 'enrollment_pending', mfa_enabled: false, enrollment_secret: 'JBSWY3DPEHPK3PXP', enrollment_uri: 'otpauth://totp/TechPulse:soleadmin?secret=JBSWY3DPEHPK3PXP' });
    }
    if (url === '/auth/mfa/verify') {
      assert.equal(headers['X-CSRF-Token'], state.csrf_token);
      state = { ...state, mfa_pending: false, mfa_enabled: true, recovery_codes_remaining: 2, csrf_token: 'csrf-mfa-3' };
      return jsonReply(200, { status: 'mfa_enabled', mfa_enabled: true, csrf_token: 'csrf-mfa-3', recovery_codes: ['REC-1111', 'REC-2222'] });
    }
    if (url === '/auth/mfa/disable') {
      assert.equal(headers['X-CSRF-Token'], state.csrf_token);
      state = { ...state, mfa_enabled: false, recovery_codes_remaining: 0, csrf_token: 'csrf-dis-4' };
      return jsonReply(200, { status: 'mfa_disabled', mfa_enabled: false, csrf_token: 'csrf-dis-4' });
    }
    return jsonReply(404, {});
  });

  await r.context.TechPulse.auth.initAuth();
  assert.equal(r.elements.get('auth-setup-panel').classList.contains('hidden'), false);

  // Setup
  r.elements.get('auth-setup-username').value = 'soleadmin';
  r.elements.get('auth-setup-password').value = 'AdminPass!234';
  r.elements.get('auth-setup-bootstrap-token').value = 'one-time-boot';
  await r.context.TechPulse.auth.submitSetup();
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), 'csrf-setup-1');
  assert.equal(r.context.TechPulse.auth.isSessionAuthActive(), true);
  assert.equal(r.elements.get('auth-setup-password').value, '');
  assert.equal(r.elements.get('auth-setup-bootstrap-token').value, '');

  // MFA enroll + verify
  await r.context.TechPulse.auth.startMfaEnroll();
  assert.equal(r.elements.get('auth-mfa-pending-panel').classList.contains('hidden'), false);
  assert.equal(r.elements.get('auth-mfa-secret').textContent, 'JBSWY3DPEHPK3PXP');

  r.elements.get('auth-mfa-verify-code').value = '123456';
  await r.context.TechPulse.auth.verifyMfaEnroll();
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), 'csrf-mfa-3');
  assert.equal(r.elements.get('auth-mfa-secret').textContent, '');
  assert.equal(r.elements.get('auth-mfa-recovery-codes-panel').classList.contains('hidden'), false);
  assert.equal(r.elements.get('auth-mfa-recovery-codes-list').children.length, 2);

  // Logout -> login triggers conditional #auth-mfa-step on 401 mfa_required
  await r.context.TechPulse.auth.logout();
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), '');
  assert.equal(r.elements.get('auth-mfa-recovery-codes-list').children.length, 0);

  r.elements.get('auth-login-username').value = 'soleadmin';
  r.elements.get('auth-login-password').value = 'AdminPass!234';
  const step1 = await r.context.TechPulse.auth.submitLogin();
  assert.equal(step1.mfa_required, true);
  assert.equal(r.elements.get('auth-mfa-step').classList.contains('hidden'), false);
  assert.equal(r.elements.get('auth-login-password').value, 'AdminPass!234');

  r.elements.get('auth-login-totp').value = '654321';
  const step2 = await r.context.TechPulse.auth.submitLogin();
  assert.equal(step2.ok, true);
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), 'csrf-login-2');
  assert.equal(r.elements.get('auth-mfa-step').classList.contains('hidden'), true);
  assert.equal(r.elements.get('auth-login-password').value, '');

  // Disable MFA
  r.elements.get('auth-mfa-disable-password').value = 'AdminPass!234';
  r.elements.get('auth-mfa-disable-code').value = '654321';
  await r.context.TechPulse.auth.disableMfa();
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), 'csrf-dis-4');

  // Verify zero Web Storage secrets
  assert.equal(r.localStore.size, 0);
  assert.equal(r.sessionStore.size, 0);
});

test('TP40: session 401 calls handleUnauthorized while preserving unsent #chat-input', async () => {
  const r = createRuntime(async (url) => {
    if (url === '/auth/status') {
      return jsonReply(200, {
        schema_version: 1,
        security_acceptance_active: true,
        account_configured: true,
        authenticated: true,
        username: 'soleadmin',
        csrf_token: 'csrf-active',
        transport: { mode: 'https_public', allowed: true, transport_warning: null },
      });
    }
    return jsonReply(401, { detail: 'Session expired' });
  });

  await r.context.TechPulse.auth.initAuth();
  r.elements.get('chat-input').value = 'Unsent grounded question';
  const res = await r.context.apiFetch('/api/episodes/ep-200/chat', { suppressErrorBanner: true });
  assert.equal(res.status, 401);
  assert.equal(r.elements.get('chat-input').value, 'Unsent grounded question');
  assert.equal(r.elements.get('auth-modal').classList.contains('hidden'), false);
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), '');
});

test('TP40/TP38: Settings -> Providers manages gemini/openrouter keys without readback, preserves input on error, clears on commit', async () => {
  const readHeader = (headers, name) => (
    headers && typeof headers.get === 'function' ? headers.get(name) : (headers && headers[name])
  );

  const calls = [];
  let geminiRev = 1;
  let force401 = false;
  const r = createRuntime(async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/auth/status') {
      return jsonReply(200, {
        schema_version: 1,
        security_acceptance_active: true,
        account_configured: true,
        authenticated: true,
        username: 'soleadmin',
        csrf_token: 'csrf-prov-1',
        transport: { mode: 'https_public', allowed: true, transport_warning: null },
      });
    }
    if (url === '/api/settings') {
      return jsonReply(200, {
        revision: 5,
        config: {
          max_episodes_retained: 14,
          cron_schedule: '0 7 * * *',
          timezone_id: 'Asia/Singapore',
          chat_provider: 'gemini',
          chat_model: 'gemini-3.6-flash',
        },
        selected_model_status: 'disabled',
        model_registry: [],
        provider_credentials: {
          gemini: { source: 'environment', status: 'present_unverified', credential_revision: 'gemini:environment:rev-1' },
          openrouter: { source: 'unconfigured', status: 'missing' },
        },
        application_status: { schedule: 'applied' },
        storage_status: 'available',
        storage: { total_episodes: 1, total_audio: 1, disk_usage_mb: 1.0, bytes_by_class: {} },
      });
    }
    if (url === '/auth/providers/gemini/managed') {
      assert.equal(options.credentials, 'same-origin');
      if (force401) {
        return jsonReply(401, { detail: 'Unauthorized: valid admin session required' });
      }
      assert.equal(readHeader(options.headers, 'X-CSRF-Token'), 'csrf-prov-1');
      const body = JSON.parse(options.body);
      if (body.api_key === 'bad-retry') {
        return jsonReply(409, { detail: 'stale provider credential revision' });
      }
      geminiRev += 1;
      assert.equal(body.expected_revision, 1);
      return jsonReply(200, {
        status: 'committed',
        provider: 'gemini',
        credential: { source: 'managed', status: 'configured', credential_revision: `gemini:managed:rev-${geminiRev}`, key_version: 'kv-1' },
        provider_credentials: {
          gemini: { source: 'managed', status: 'configured', credential_revision: `gemini:managed:rev-${geminiRev}`, key_version: 'kv-1' },
          openrouter: { source: 'unconfigured', status: 'missing' },
        },
      });
    }
    if (url === '/auth/providers/openrouter/environment') {
      assert.equal(readHeader(options.headers, 'X-CSRF-Token'), 'csrf-prov-1');
      assert.equal(JSON.parse(options.body).expected_revision, 0);
      return jsonReply(200, {
        status: 'committed',
        provider: 'openrouter',
        credential: { source: 'environment', status: 'present_unverified', credential_revision: 'openrouter:environment:rev-1' },
      });
    }
    if (url === '/auth/providers/gemini/disable') {
      assert.equal(readHeader(options.headers, 'X-CSRF-Token'), 'csrf-prov-1');
      assert.equal(JSON.parse(options.body).expected_revision, 2);
      return jsonReply(200, {
        status: 'disabled',
        provider: 'gemini',
        credential: { source: 'disabled', status: 'disabled', credential_revision: 'gemini:disabled:rev-3' },
      });
    }
    if (url === '/auth/providers/rotate-key') {
      assert.equal(readHeader(options.headers, 'X-CSRF-Token'), 'csrf-prov-1');
      assert.equal(JSON.parse(options.body).new_key_version, 'kv-2');
      return jsonReply(200, {
        status: 'rotated',
        rotated_providers: ['gemini'],
        key_version: 'kv-2',
        provider_credentials: {
          gemini: { source: 'disabled', status: 'disabled', credential_revision: 'gemini:disabled:rev-3' },
          openrouter: { source: 'environment', status: 'present_unverified', credential_revision: 'openrouter:environment:rev-1' },
        },
      });
    }
    return jsonReply(404, {});
  });

  await r.context.TechPulse.auth.initAuth();
  await r.context.TechPulse.settings.initSettings();

  assert.match(r.elements.get('provider-gemini-status').textContent, /environment · present_unverified · gemini:environment:rev-1/);
  assert.match(r.elements.get('provider-openrouter-status').textContent, /unconfigured · missing/);

  // Volatile input preserved on 409 error
  r.elements.get('provider-gemini-key-input').value = 'bad-retry';
  const errSave = await r.context.TechPulse.settings.saveProviderKey('gemini');
  assert.equal(errSave.ok, false);
  assert.equal(r.elements.get('provider-gemini-key-input').value, 'bad-retry');
  assert.match(r.elements.get('settings-providers-msg').textContent, /stale provider credential revision/);

  // Successful save clears volatile input and renders metadata without secret readback
  r.elements.get('provider-gemini-key-input').value = 'AIzaSyTestSecretKeyValue123456';
  const okSave = await r.context.TechPulse.settings.saveProviderKey('gemini');
  assert.equal(okSave.ok, true);
  assert.equal(r.elements.get('provider-gemini-key-input').value, '');
  assert.match(r.elements.get('provider-gemini-status').textContent, /managed · configured · gemini:managed:rev-2 · key:kv-1/);
  assert.ok(!r.elements.get('provider-gemini-status').textContent.includes('AIzaSy'));

  await r.context.TechPulse.settings.useEnvironmentProviderKey('openrouter');
  assert.match(r.elements.get('provider-openrouter-status').textContent, /openrouter:environment:rev-1/);

  await r.context.TechPulse.settings.disableProviderKey('gemini');
  assert.match(r.elements.get('provider-gemini-status').textContent, /disabled · disabled · gemini:disabled:rev-3/);

  r.elements.get('provider-rotate-key-version').value = 'kv-2';
  await r.context.TechPulse.settings.rotateProviderEncryptionKey();
  assert.equal(r.elements.get('provider-rotate-key-version').value, '');
  assert.match(r.elements.get('settings-providers-msg').textContent, /kv-2/);

  // 401 on /auth/providers/* resets stale csrfToken, invokes handleUnauthorized(), and preserves volatile key input
  force401 = true;
  r.elements.get('provider-gemini-key-input').value = 'AIzaSyPreserveOn401Key12345';
  const unauthRes = await r.context.TechPulse.settings.saveProviderKey('gemini');
  assert.equal(unauthRes.ok, false);
  assert.equal(unauthRes.status, 401);
  assert.equal(r.context.TechPulse.auth.getCsrfToken(), '');
  assert.equal(r.elements.get('auth-modal').classList.contains('hidden'), false);
  assert.equal(r.elements.get('provider-gemini-key-input').value, 'AIzaSyPreserveOn401Key12345');

  assert.equal(r.localStore.size, 0);
  assert.equal(r.sessionStore.size, 0);
});

test('TP40/WCAG: auth modal focus trap, volatile MFA secret clearing on close, and startMfaEnroll recovery code submission', async () => {
  const enrollPayloads = [];
  const r = createRuntime(async (url, options = {}) => {
    if (url === '/auth/status') {
      return jsonReply(200, {
        schema_version: 1,
        security_acceptance_active: true,
        account_configured: true,
        authenticated: true,
        username: 'soleadmin',
        mfa_enabled: true,
        recovery_codes_remaining: 2,
        csrf_token: 'csrf-mfa-rec-1',
        transport: { mode: 'https_public', allowed: true, transport_warning: null },
      });
    }
    if (url === '/auth/mfa/enroll') {
      enrollPayloads.push(JSON.parse(options.body));
      return jsonReply(200, {
        status: 'enrollment_pending',
        mfa_enabled: true,
        enrollment_secret: 'STAGEDSECRET999',
        enrollment_uri: 'otpauth://totp/TechPulse:soleadmin?secret=STAGEDSECRET999',
      });
    }
    return jsonReply(200, {});
  });

  await r.context.TechPulse.auth.initAuth();
  const triggerBtn = r.elements.get('auth-status-btn');
  r.context.document.activeElement = triggerBtn;

  await r.context.openAuthModal({ triggerEl: triggerBtn });
  assert.equal(r.elements.get('auth-modal').classList.contains('hidden'), false);
  assert.equal(r.context.document.activeElement, r.elements.get('auth-modal-close'));

  // Tab trap cycles inside #auth-modal
  r.context.document.activeElement = r.elements.get('auth-login-submit');
  r.context.document.dispatchDoc('keydown', { key: 'Tab', shiftKey: false, preventDefault() {} });
  assert.equal(r.context.document.activeElement, r.elements.get('auth-modal-close'));
  r.context.document.dispatchDoc('keydown', { key: 'Tab', shiftKey: true, preventDefault() {} });
  assert.equal(r.context.document.activeElement, r.elements.get('auth-login-submit'));

  // startMfaEnroll distinguishes recovery code vs 6-digit TOTP
  r.elements.get('auth-mfa-enroll-password').value = 'AdminPass!234';
  r.elements.get('auth-mfa-enroll-current-code').value = 'REC-ABCD-1234';
  await r.context.TechPulse.auth.startMfaEnroll();
  assert.deepEqual(enrollPayloads[0], {
    password: 'AdminPass!234',
    totp_code: null,
    recovery_code: 'REC-ABCD-1234',
  });
  assert.equal(r.elements.get('auth-mfa-secret').textContent, 'STAGEDSECRET999');

  // Closing modal via Escape restores trigger focus and clears volatile MFA secret/URI/codes
  r.context.document.dispatchDoc('keydown', { key: 'Escape', preventDefault() {} });
  assert.equal(r.elements.get('auth-modal').classList.contains('hidden'), true);
  assert.equal(r.context.document.activeElement, triggerBtn);
  assert.equal(r.elements.get('auth-mfa-secret').textContent, '');
  assert.equal(r.elements.get('auth-mfa-uri').textContent, '');
  assert.equal(r.elements.get('auth-mfa-pending-panel').classList.contains('hidden'), true);
});

test('PR A: unauthenticated 401 under active sole-admin auth opens Sign In modal instead of API key prompt', async () => {
  let prompted = false;
  const r = createRuntime(async (url) => {
    if (url === '/auth/status') {
      return jsonReply(200, {
        security_acceptance_active: true,
        setup_open: false,
        account_configured: true,
        authenticated: false,
        mfa_enabled: true,
        transport: { allowed: true, private_http_mode: false, transport_warning: '' },
      });
    }
    if (url === '/api/episodes') {
      return jsonReply(401, { detail: 'Unauthorized: sole-admin session required' });
    }
    return jsonReply(200, {});
  }, {
    promptAnswer: 'should-never-be-asked',
  });
  r.context.window.prompt = () => {
    prompted = true;
    return 'should-never-be-asked';
  };

  await r.context.TechPulse.auth.initAuth();
  assert.equal(r.context.TechPulse.auth.isSessionAuthActive(), false);
  const res = await r.context.TechPulse.api.apiFetch('/api/episodes', { suppressErrorBanner: true });
  assert.equal(res.status, 401);
  assert.equal(prompted, false);
  assert.equal(r.elements.get('auth-modal').classList.contains('hidden'), false);
  assert.equal(r.elements.get('auth-login-panel').classList.contains('hidden'), false);
});
