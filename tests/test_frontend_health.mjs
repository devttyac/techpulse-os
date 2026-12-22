import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const apiJs = readFileSync(new URL('../static/js/api.js', import.meta.url), 'utf8');
const healthJs = readFileSync(new URL('../static/js/health.js', import.meta.url), 'utf8');

function createDomRuntime(fetchHandler) {
  const elements = new Map();

  function makeNode(tag = 'div', id = '') {
    const classes = new Set();
    const attrs = {};
    const node = {
      tagName: tag.toUpperCase(),
      id,
      textContent: '',
      innerHTML: '',
      disabled: false,
      children: [],
      className: '',
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
      },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      appendChild(child) { this.children.push(child); },
      replaceChildren(...children) { this.children = [...children]; },
      addEventListener() {},
    };
    return node;
  }

  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    elements.set(match[1], makeNode('div', match[1]));
  }

  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    document: {
      getElementById: (id) => elements.get(id) || null,
      createElement: (tag) => makeNode(tag, ''),
      addEventListener() {},
    },
    localStorage: {
      getItem: () => null,
      setItem() {},
      removeItem() {},
    },
    window: {
      addEventListener() {},
      prompt() { return null; },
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
  context.window.fetch = context.fetch;

  vm.runInContext(apiJs, context, { filename: 'static/js/api.js' });
  vm.runInContext(healthJs, context, { filename: 'static/js/health.js' });
  return { elements, context };
}

function jsonReply(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    clone() { return this; },
  };
}

test('TP29/TP40: renderSourceHealth renders all 5 stages and separates latest attempt from historical check', () => {
  const r = createDomRuntime(async () => jsonReply(200, {}));
  r.context.renderSourceHealth({
    schema_version: 2,
    status: 'disabled',
    reason: 'discovery_disabled',
    available_sources: 0,
    total_sources: 6,
    body_acquisition: 'not_checked',
    checked_at: null,
    last_attempt_at: '2026-12-16T10:00:00Z',
    last_completed_at: '2026-12-15T10:00:00Z',
    stages: {
      discovery: { state: 'unready', reason: 'source_not_ready', checked_at: '2026-12-16T10:00:00Z', run_id: 'run-2' },
      transport: { state: 'never_checked', reason: null, checked_at: null, run_id: null },
      admission: { state: 'unready', reason: 'unready_profile', checked_at: '2026-12-16T10:00:00Z', run_id: 'run-2' },
      curation: { state: 'never_checked', reason: null, checked_at: null, run_id: null },
      generation: { state: 'unavailable', reason: 'publication_failed', checked_at: '2026-12-16T10:00:00Z', run_id: 'run-2' },
    },
    latest: {
      run_id: 'run-2',
      status: 'failed',
      finished_at: '2026-12-16T10:00:05Z',
      stages: {
        discovery: 'unready',
        transport: 'never_checked',
        admission: 'unready',
        curation: 'never_checked',
        generation: 'unavailable',
      },
    },
    historical: {
      run_id: 'run-1',
      checked_at: '2026-12-15T10:00:00Z',
      stages: {
        discovery: 'valid_empty',
        transport: 'healthy',
        admission: 'healthy',
        curation: 'valid_empty',
        generation: 'healthy',
      },
    },
    sources: [
      { name: 'TLDR AI', edition_id: 'tldr_ai', outcome: 'disabled', accepted: 0, sponsor_excluded: 0, placement_unresolved: 0 },
      { name: 'TLDR InfoSec', edition_id: 'tldr_infosec', outcome: 'disabled', accepted: 0, sponsor_excluded: 0, placement_unresolved: 0 },
    ],
    latest_run: { status: 'failed', finished_at: '2026-12-16T10:00:05Z', episode_id: null },
  });

  assert.match(r.elements.get('source-health-summary').textContent, /Disabled/i);
  assert.match(r.elements.get('source-health-time').textContent, /2026-12-15T10:00:00Z/);
  assert.match(r.elements.get('source-health-time').textContent, /2026-12-16T10:00:00Z/);
  assert.match(r.elements.get('source-health-body').textContent, /not_checked/);
  assert.match(r.elements.get('source-health-note').textContent, /separate from selected episode/i);

  const stageRows = r.elements.get('source-health-stages').children;
  assert.equal(stageRows.length, 5);
  const stageText = stageRows.map((row) => row.children.map((c) => c.textContent).join(' ')).join('\n');
  for (const name of ['discovery', 'transport', 'admission', 'curation', 'generation']) {
    assert.match(stageText, new RegExp(name));
  }
  assert.match(stageText, /unready_profile/);
  assert.match(stageText, /publication_failed/);

  assert.match(r.elements.get('source-health-latest').textContent, /run-2/);
  assert.match(r.elements.get('source-health-latest').textContent, /failed/);
  assert.match(r.elements.get('source-health-historical').textContent, /run-1/);
  assert.match(r.elements.get('source-health-historical').textContent, /discovery=valid_empty/);
  assert.equal(r.elements.get('source-health-details').children.length, 2);
  assert.match(r.elements.get('source-health-details').children[0].textContent, /TLDR AI: disabled/);
  assert.match(r.elements.get('latest-check-banner').textContent, /failed/);
});

test('TP29: initHealth reads only /api/source-health and /api/refresh/status without triggering fetch or LLM calls', async () => {
  const calls = [];
  const r = createDomRuntime(async (url, options = {}) => {
    calls.push({ url, method: options.method || 'GET' });
    if (url === '/api/source-health') {
      return jsonReply(200, {
        source_health: {
          schema_version: 2,
          status: 'not_checked',
          available_sources: 0,
          total_sources: 6,
          body_acquisition: 'not_checked',
          stages: {},
          latest: { run_id: null, status: null, finished_at: null, stages: {} },
          historical: { run_id: null, checked_at: null, stages: {} },
          sources: [],
        },
      });
    }
    if (url === '/api/refresh/status') {
      return jsonReply(200, { running: false, stage: 'idle', message: 'Ready', coordinated_run: { status: 'idle' } });
    }
    throw new Error(`Unexpected call: ${url}`);
  });

  await r.context.TechPulse.health.initHealth();
  assert.deepEqual(calls, [
    { url: '/api/source-health', method: 'GET' },
    { url: '/api/refresh/status', method: 'GET' },
  ]);
  assert.match(r.elements.get('source-health-summary').textContent, /Not yet checked/);
  assert.equal(r.elements.get('cancel-run-btn').classList.contains('hidden'), true);
});

test('TP29/TP40: manual run trigger and cancel handle 503 blocked and stopped_reconciled', async () => {
  const calls = [];
  let phase = 'blocked';
  const r = createDomRuntime(async (url, options = {}) => {
    calls.push({ url, method: options.method || 'GET' });
    if (url === '/api/refresh' && options.method === 'POST') {
      if (phase === 'blocked') {
        return jsonReply(503, { detail: { status: 'blocked', reason: 'schedule_not_ready' } });
      }
      return jsonReply(200, { status: 'ok', state: { running: true, stage: 'processing', message: 'Started' } });
    }
    if (url === '/api/refresh/status') {
      return jsonReply(200, {
        running: phase === 'running',
        stage: phase === 'running' ? 'running' : 'idle',
        message: phase === 'running' ? 'Active' : 'Stopped',
      });
    }
    if (url === '/api/refresh/cancel' && options.method === 'POST') {
      phase = 'stopped';
      return jsonReply(200, {
        status: 'stopped_reconciled',
        outcome: 'cancelled',
        state: { running: false, stage: 'idle', message: 'Worker stopped; run recorded as cancelled.' },
      });
    }
    return jsonReply(200, {});
  });

  const blocked = await r.context.triggerManualRun();
  assert.equal(blocked.ok, false);
  assert.equal(blocked.status, 503);
  assert.match(r.elements.get('latest-check-banner').textContent, /schedule_not_ready/);

  phase = 'running';
  const started = await r.context.triggerManualRun();
  assert.equal(started.ok, true);
  assert.equal(r.elements.get('manual-run-btn').disabled, true);
  assert.equal(r.elements.get('cancel-run-btn').classList.contains('hidden'), false);

  const cancelled = await r.context.cancelManualRun();
  assert.equal(cancelled.ok, true);
  assert.equal(r.elements.get('manual-run-btn').disabled, false);
  assert.equal(r.elements.get('cancel-run-btn').classList.contains('hidden'), true);
});

test('Live status badge updates safely via textContent across READY/SYNCING/BLOCKED/OFFLINE without LOCAL wording', async () => {
  assert.doesNotMatch(html, /LOCAL\s*(?:&middot;|·)\s*1-PRESENTER/i);
  assert.match(html, /id="live-status-badge"/);
  assert.match(html, /id="live-status-text">CHECKING<\/span>/);

  let mode = 'ready';
  const r = createDomRuntime(async (url) => {
    if (url === '/api/refresh/status') {
      if (mode === 'offline') return jsonReply(503, {});
      if (mode === 'syncing') return jsonReply(200, { running: true, stage: 'acquisition', message: 'Syncing feeds' });
      if (mode === 'blocked') return jsonReply(200, { running: false, stage: 'blocked', error: 'retained_run_state_unavailable' });
      return jsonReply(200, { running: false, stage: 'idle', message: 'Ready' });
    }
    if (url === '/healthz') {
      if (mode === 'healthz_blocked') return jsonReply(200, { status: 'healthy', scheduler_status: { status: 'blocked' } });
      if (mode === 'offline') return jsonReply(503, {});
      return jsonReply(200, { status: 'healthy', scheduler_status: { status: 'ok' }, pipeline_status: { running: false, stage: 'idle' } });
    }
    return jsonReply(200, {});
  });

  await r.context.pollRefreshStatus();
  assert.equal(r.elements.get('live-status-text').textContent, 'READY');
  assert.equal(r.elements.get('live-status-badge').getAttribute('data-state'), 'ready');

  mode = 'syncing';
  await r.context.pollRefreshStatus();
  assert.equal(r.elements.get('live-status-text').textContent, 'SYNCING');
  assert.equal(r.elements.get('live-status-badge').getAttribute('data-state'), 'syncing');

  mode = 'blocked';
  await r.context.pollRefreshStatus();
  assert.equal(r.elements.get('live-status-text').textContent, 'BLOCKED');
  assert.equal(r.elements.get('live-status-badge').getAttribute('data-state'), 'blocked');
  assert.equal(r.elements.get('live-status-badge').innerHTML, '');

  mode = 'offline';
  await r.context.pollRefreshStatus();
  assert.equal(r.elements.get('live-status-text').textContent, 'OFFLINE');
  assert.equal(r.elements.get('live-status-badge').getAttribute('data-state'), 'offline');

  // Recover to ready via pollRefreshStatus + healthz
  mode = 'ready';
  await r.context.pollRefreshStatus();
  await r.context.TechPulse.health.checkServerHealthz();
  assert.equal(r.elements.get('live-status-text').textContent, 'READY');
  const rAuth = createDomRuntime(async (url) => {
    if (url === '/api/refresh/status') return jsonReply(401, { detail: 'Unauthorized' });
    if (url === '/healthz') return jsonReply(200, { status: 'healthy', scheduler_status: { status: 'ready' }, pipeline_status: { running: false, stage: 'idle' } });
    return jsonReply(200, {});
  });
  await rAuth.context.TechPulse.health.checkServerHealthz();
  await rAuth.context.pollRefreshStatus();
  assert.equal(rAuth.elements.get('live-status-text').textContent, 'READY');

  // BLOCKED scheduler in /healthz must beat READY refresh status (fixed precedence, CR-006)
  const rPrec = createDomRuntime(async (url) => {
    if (url === '/api/refresh/status') return jsonReply(200, { running: false, stage: 'idle', message: 'Ready' });
    if (url === '/healthz') return jsonReply(200, { status: 'healthy', scheduler_status: { status: 'blocked' }, pipeline_status: { running: false, stage: 'idle' } });
    return jsonReply(200, {});
  });
  await rPrec.context.TechPulse.health.checkServerHealthz();
  assert.equal(rPrec.elements.get('live-status-text').textContent, 'BLOCKED');
  await rPrec.context.pollRefreshStatus();
  assert.equal(rPrec.elements.get('live-status-text').textContent, 'BLOCKED');

  mode = 'healthz_blocked';
  await r.context.TechPulse.health.checkServerHealthz();
  assert.equal(r.elements.get('live-status-text').textContent, 'BLOCKED');

  // CR-002: syncing -> ready and offline -> ready recover via pollRefreshStatus() alone
  let hzState = 'syncing';
  let rfState = 'ready';
  const rRec = createDomRuntime(async (url) => {
    if (url === '/healthz') {
      if (hzState === 'offline') return jsonReply(503, {});
      if (hzState === 'syncing') return jsonReply(200, { status: 'healthy', pipeline_status: { running: true, stage: 'acquisition' } });
      return jsonReply(200, { status: 'healthy', scheduler_status: { status: 'ready' }, pipeline_status: { running: false, stage: 'idle' } });
    }
    if (url === '/api/refresh/status') {
      if (rfState === 'ready') return jsonReply(200, { running: false, stage: 'idle', message: 'Ready' });
      return jsonReply(200, { running: true, stage: 'acquisition' });
    }
    return jsonReply(200, {});
  });
  await rRec.context.TechPulse.health.checkServerHealthz();
  assert.equal(rRec.elements.get('live-status-text').textContent, 'SYNCING');
  hzState = 'ready';
  await rRec.context.pollRefreshStatus();
  assert.equal(rRec.elements.get('live-status-text').textContent, 'READY');

  hzState = 'offline';
  await rRec.context.TechPulse.health.checkServerHealthz();
  assert.equal(rRec.elements.get('live-status-text').textContent, 'OFFLINE');
  hzState = 'ready';
  await rRec.context.pollRefreshStatus();
  assert.equal(rRec.elements.get('live-status-text').textContent, 'READY');

  // Re-review 2 CR-001: stale /healthz running=true must NOT pin badge to SYNCING when /api/refresh/status reports running=false
  hzState = 'syncing';
  rfState = 'ready';
  const rStale = createDomRuntime(async (url) => {
    if (url === '/healthz') return jsonReply(200, { status: 'healthy', pipeline_status: { running: true, stage: 'acquisition' } });
    if (url === '/api/refresh/status') return jsonReply(200, { running: false, stage: 'idle', message: 'Ready' });
    return jsonReply(200, {});
  });
  await rStale.context.TechPulse.health.checkServerHealthz();
  assert.equal(rStale.elements.get('live-status-text').textContent, 'SYNCING');
  await rStale.context.pollRefreshStatus();
  assert.equal(rStale.elements.get('live-status-text').textContent, 'READY');

  // CR-003: failed poll schedules bounded retry timer and recovers to READY
  const timers = [];
  let failOnce = true;
  const rRetry = createDomRuntime(async (url) => {
    if (url === '/api/refresh/status') {
      if (failOnce) {
        failOnce = false;
        return jsonReply(503, {});
      }
      return jsonReply(200, { running: false, stage: 'idle', message: 'Ready' });
    }
    if (url === '/healthz') return jsonReply(200, { status: 'healthy', scheduler_status: { status: 'ready' }, pipeline_status: { running: false, stage: 'idle' } });
    return jsonReply(200, {});
  });
  rRetry.context.setTimeout = (fn) => { timers.push(fn); return timers.length; };
  rRetry.context.clearTimeout = () => {};
  await rRetry.context.pollRefreshStatus();
  assert.equal(rRetry.elements.get('live-status-text').textContent, 'OFFLINE');
  assert.equal(timers.length, 1);
  await timers[0]();
  assert.equal(rRetry.elements.get('live-status-text').textContent, 'READY');
});
