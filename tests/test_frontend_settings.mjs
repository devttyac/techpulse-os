import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const apiJs = readFileSync(new URL('../static/js/api.js', import.meta.url), 'utf8');
const settingsJs = readFileSync(new URL('../static/js/settings.js', import.meta.url), 'utf8');

function runtime(responses) {
  const elements = new Map();
  const docListeners = new Map();
  const calls = [];
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    const id = match[1];
    const classes = new Set();
    const tagMatch = html.match(new RegExp(`id="${id}"[^>]*class="([^"]*)"`));
    if (tagMatch && tagMatch[1].split(/\s+/).includes('hidden')) {
      classes.add('hidden');
    }
    const el = {
      id,
      value: '',
      textContent: '',
      innerText: '',
      innerHTML: '',
      disabled: false,
      isConnected: true,
      parentElement: null,
      options: id === 'setting-model' ? [{ value: 'gemini-3.6-flash', textContent: '' }] : undefined,
      classList: {
        add: (...names) => names.forEach((x) => classes.add(x)),
        remove: (...names) => names.forEach((x) => classes.delete(x)),
        contains: (x) => classes.has(x),
      },
      querySelectorAll() {
        return id === 'settings-modal'
          ? [elements.get('setting-retention'), elements.get('btn-save-settings')].filter(Boolean)
          : [];
      },
      focus() { context.document.activeElement = this; },
      addEventListener() {},
      setAttribute() {},
    };
    elements.set(id, el);
  }
  const storage = new Map();
  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    document: {
      body: { id: 'body' },
      activeElement: null,
      getElementById: (id) => elements.get(id) || null,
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
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    window: {
      addEventListener() {},
      prompt() { return null; },
    },
    Headers,
    URL,
    fetch: async (url, options = {}) => {
      calls.push({ url, options });
      assert.ok(responses.length > 0, `unexpected fetch to ${url}`);
      return responses.shift();
    },
    loadEpisodesFromBackend: () => { throw new Error('Settings save must not reload episodes'); },
    setTimeout: () => 1,
    clearTimeout() {},
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;

  vm.runInContext(apiJs, context, { filename: 'static/js/api.js' });
  vm.runInContext(settingsJs, context, { filename: 'static/js/settings.js' });
  return { elements, calls, context, storage };
}

function reply(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    clone() { return this; },
  };
}

test('committed Settings submit the whole snapshot with revision and zone, without cleanup claim or chapters', async () => {
  const config = {
    max_episodes_retained: 14,
    cron_schedule: '0 7 * * *',
    timezone_id: 'Asia/Singapore',
    chat_provider: 'gemini',
    chat_model: 'gemini-3.6-flash',
  };
  const r = runtime([
    reply(200, {
      revision: 3,
      config,
      selected_model_status: 'disabled',
      model_registry: [{
        provider: 'gemini',
        model: 'gemini-3.6-flash',
        approval_status: 'pending',
        status: 'disabled',
        reason: 'approval_pending',
        evaluation_reference: 'F05 Gemini Model Validation 2026-10-21',
        budget: { max_calls: 1, max_input_tokens: 20000, max_output_and_thinking_tokens: 2048, max_usd: 0.05 },
      }],
      application_status: { schedule: 'applied', retention: 'pending_next_tp26_cleanup' },
      storage_status: 'available',
      storage: {
        total_episodes: 4,
        total_audio: 3,
        disk_usage_mb: 12.5,
        max_episodes_retained: 14,
        bytes_by_class: { episodes: 1000, audio: 2000, evidence: 3000, staging: 0, audit_control: 500, other: 0 },
      },
    }),
    reply(200, {
      revision: 4,
      config: { ...config, max_episodes_retained: 30 },
      selected_model_status: 'disabled',
      model_registry: [],
      application_status: { schedule: 'applied', retention: 'pending_next_tp26_cleanup' },
      storage_status: 'unavailable',
      storage: null,
    }),
  ]);

  await r.context.loadSettings();
  assert.equal(r.elements.get('storage-stats-badge').textContent, '12.5 MB');
  assert.match(r.elements.get('storage-bytes-by-class').textContent, /episodes: 1000 B/);
  assert.match(r.elements.get('storage-bytes-by-class').textContent, /evidence: 3000 B/);
  assert.match(r.elements.get('settings-model-registry').textContent, /gemini-3\.6-flash/);
  assert.match(r.elements.get('settings-model-registry').textContent, /20000 in/);
  assert.match(r.elements.get('settings-effective-schedule-status').textContent, /Asia\/Singapore/);
  assert.match(r.elements.get('settings-effective-schedule-status').textContent, /applied/);
  assert.match(r.elements.get('ep-effective-timezone').textContent, /Asia\/Singapore/);

  r.elements.get('setting-retention').value = '30';
  await r.context.saveSettings();
  const body = JSON.parse(r.calls[1].options.body);
  assert.equal(body.expected_revision, 3);
  assert.equal(body.config.timezone_id, 'Asia/Singapore');
  assert.equal(body.config.max_episodes_retained, 30);
  assert.equal('chapters_per_episode' in body.config, false);
  assert.deepEqual(Object.keys(body.config).sort(), Object.keys(config).sort());
  assert.doesNotMatch(r.elements.get('settings-status-msg').textContent, /enforced|purged/i);
  assert.equal(r.elements.get('storage-stats-badge').textContent, 'Unavailable');
});

test('fresh and migration require an explicit choice and deliberate cron entry', async () => {
  for (const kind of ['fresh', 'migrate']) {
    const detail = {
      initialization: kind,
      fresh_defaults: kind === 'fresh'
        ? { max_episodes_retained: 14, timezone_id: 'Asia/Singapore' }
        : undefined,
    };
    const r = runtime([
      reply(409, { detail }),
      reply(200, {
        revision: 1,
        config: {
          max_episodes_retained: 14,
          cron_schedule: '0 6 * * *',
          timezone_id: 'Asia/Singapore',
          chat_provider: 'gemini',
          chat_model: 'gemini-3.6-flash',
        },
        application_status: {},
      }),
    ]);
    await r.context.loadSettings();
    assert.equal(r.elements.get('setting-cron').value, '');
    assert.equal(r.elements.get('setting-initialization').value, '');
    assert.equal(r.elements.get('setting-init-row').classList.contains('hidden'), false);
    await r.context.saveSettings();
    assert.equal(r.calls.length, 1);

    r.elements.get('setting-initialization').value = kind;
    r.elements.get('setting-cron').value = '0 6 * * *';
    if (kind === 'migrate') {
      r.elements.get('setting-retention').value = '14';
      r.elements.get('setting-timezone').value = 'Asia/Singapore';
    }
    await r.context.saveSettings();
    const submitted = JSON.parse(r.calls[1].options.body);
    assert.equal(submitted.initialization, kind);
    assert.equal(submitted.expected_revision, 0);
  }
});

test('conflict preserves the entered values and explains revision failure', async () => {
  const config = {
    max_episodes_retained: 14,
    cron_schedule: '0 7 * * *',
    timezone_id: 'Asia/Singapore',
    chat_provider: 'gemini',
    chat_model: 'gemini-3.6-flash',
  };
  const r = runtime([
    reply(200, { revision: 2, config, storage: {} }),
    reply(409, { detail: 'stale Settings revision' }),
  ]);
  await r.context.loadSettings();
  r.elements.get('setting-cron').value = '0 9 * * *';
  await r.context.saveSettings();
  assert.equal(r.elements.get('setting-cron').value, '0 9 * * *');
  assert.match(r.elements.get('settings-status-msg').textContent, /stale|conflict|changed/i);
});

test('cleanup displays blocked legacy and pending audit without a false success', async () => {
  const r = runtime([
    reply(200, {
      status: 'pending',
      cleanup: { status: 'pending', removed: 0, blocked_legacy: 2, blocked: 0, pending: 1, freed_bytes: 0 },
      storage: { disk_usage_mb: 5, total_episodes: 2, total_audio: 2, bytes_by_class: {} },
    }),
  ]);
  await r.context.runStorageCleanup();
  assert.match(r.elements.get('settings-status-msg').textContent, /pending/i);
  assert.match(r.elements.get('settings-status-msg').textContent, /2.*legacy/i);
  assert.doesNotMatch(r.elements.get('settings-status-msg').textContent, /cleaned|purged/i);
});

test('resetPipelineState surfaces 409 reconciliation block truthfully', async () => {
  const r = runtime([
    reply(409, { detail: { status: 'blocked', reason: 'run_or_publication_reconciliation_required' } }),
    reply(200, { status: 'reset', message: 'No active run was reset.' }),
  ]);
  await r.context.resetPipelineState();
  assert.match(r.elements.get('settings-status-msg').textContent, /reconciliation/i);
  await r.context.resetPipelineState();
  assert.equal(r.elements.get('settings-status-msg').textContent, 'No active run was reset.');
});

test('settings modal traps Tab focus and restores trigger focus on Escape close', async () => {
  const r = runtime([
    reply(200, {
      revision: 1,
      config: { max_episodes_retained: 14, cron_schedule: '0 7 * * *', timezone_id: 'Asia/Singapore', chat_provider: 'gemini', chat_model: 'gemini-3.6-flash' },
      application_status: {},
    }),
  ]);
  const triggerBtn = r.elements.get('storage-stats-badge');
  r.context.document.activeElement = triggerBtn;

  await r.context.openSettingsModal({ triggerEl: triggerBtn });
  assert.equal(r.elements.get('settings-modal').classList.contains('hidden'), false);
  assert.equal(r.context.document.activeElement, r.elements.get('setting-retention'));

  r.context.document.activeElement = r.elements.get('btn-save-settings');
  r.context.document.dispatchDoc('keydown', { key: 'Tab', shiftKey: false, preventDefault() {} });
  assert.equal(r.context.document.activeElement, r.elements.get('setting-retention'));

  r.context.document.dispatchDoc('keydown', { key: 'Escape', preventDefault() {} });
  assert.equal(r.elements.get('settings-modal').classList.contains('hidden'), true);
  assert.equal(r.context.document.activeElement, triggerBtn);
});
