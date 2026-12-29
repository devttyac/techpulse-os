import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const REPO_ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    toArray: () => Array.from(set),
  };
}

function makeEl(id, tag = 'div') {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  return {
    id,
    tagName: tag.toUpperCase(),
    textContent: '',
    innerHTML: '',
    className: '',
    value: '',
    disabled: false,
    options: [],
    classList: makeClassList(),
    children,
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, evt = {}) {
      (listeners.get(type) || []).forEach((fn) => fn({ target: this, ...evt }));
    },
    appendChild(child) { children.push(child); return child; },
    replaceChildren(...items) { children.length = 0; children.push(...items); },
    querySelectorAll: () => [],
    querySelector: () => null,
  };
}

test('PR 2 HTML wires Article Reader modal, curated model label, and provider Test Connection buttons', () => {
  const html = fs.readFileSync(path.join(REPO_ROOT, 'static', 'index.html'), 'utf8');
  for (const needle of [
    'id="article-reader-modal"',
    'id="article-reader-title"',
    'id="article-reader-meta"',
    'id="article-reader-link"',
    'id="article-reader-body"',
    'id="article-reader-close-btn"',
    'id="setting-model-status-label"',
    'id="provider-gemini-test-btn"',
    'id="provider-openrouter-test-btn"',
  ]) {
    assert.ok(html.includes(needle), `Missing ${needle} in static/index.html`);
  }
});

test('PR 2 audio.js chapter card body click syncs chapter and seeks audio', async () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'audio.js'), 'utf8');
  const chList = makeEl('chapters-list');
  const chCounter = makeEl('console-ch-counter');
  const curTime = makeEl('current-time');
  let playCalls = 0;
  const audioEl = {
    src: '/audio/ep-1.mp3',
    paused: true,
    currentTime: 0,
    pause() { this.paused = true; },
    load() {},
    play() { playCalls += 1; this.paused = false; return Promise.resolve(); },
    addEventListener() {},
  };
  const ep = {
    id: 'ep-1',
    audio_url: '/audio/ep-1.mp3',
    cue_alignment_status: 'measured_aligned',
    total_seconds: 300,
    chapters: [
      { title: 'Intro', seconds: 0, time: '00:00' },
      { title: 'Second Chapter', seconds: 145, time: '02:25' },
    ],
  };
  const doc = {
    getElementById(id) {
      if (id === 'chapters-list') return chList;
      if (id === 'console-ch-counter') return chCounter;
      if (id === 'current-time') return curTime;
      if (id === 'native-audio') return audioEl;
      return null;
    },
    addEventListener() {},
  };
  const ctx = {
    console,
    document: doc,
    window: { TechPulse: {} },
    TechPulse: {
      api: { safeUrl: (u) => u },
      state: {
        getEpisode: (id) => (id === 'ep-1' ? ep : null),
        getCurrentEpisodeId: () => 'ep-1',
      },
    },
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'audio.js' });

  ctx.renderChapters(ep);
  assert.ok(chList.innerHTML.includes('cursor-pointer'));
  assert.equal(chCounter.textContent, 'Ch 1 of 2');
  ctx.TechPulse.audio.bindAudioEvents();

  const seekBtn = makeEl('seek-1', 'button');
  seekBtn.disabled = false;
  seekBtn.setAttribute('data-seek-seconds', '145');
  seekBtn.setAttribute('data-seek-label', '02:25');
  const seg = makeEl('seg-1');
  seg.setAttribute('data-chapter-index', '1');
  seg.querySelector = (sel) => (sel === 'button[data-seek-seconds]' ? seekBtn : null);
  const labelTarget = {
    closest(sel) {
      if (sel === 'button[data-seek-seconds]') return null;
      if (sel === 'a, button') return null;
      if (sel === '[data-chapter-index]') return seg;
      return null;
    },
  };
  chList.dispatch('click', { target: labelTarget });
  await Promise.resolve();
  assert.equal(chCounter.textContent, 'Ch 2 of 2');
  assert.equal(audioEl.currentTime, 145);
  assert.equal(curTime.textContent, '02:25');
  assert.equal(playCalls, 1);
});

test('PR 2 briefings.js openArticleReader escapes XSS and enforces safeUrl', async () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'briefings.js'), 'utf8');
  const els = new Map([
    ['article-reader-modal', makeEl('article-reader-modal')],
    ['article-reader-title', makeEl('article-reader-title')],
    ['article-reader-meta', makeEl('article-reader-meta')],
    ['article-reader-link', makeEl('article-reader-link', 'a')],
    ['article-reader-body', makeEl('article-reader-body')],
  ]);
  els.get('article-reader-modal').classList.add('hidden');
  const doc = {
    getElementById: (id) => els.get(id) || null,
    createElement: (tag) => makeEl('', tag),
    addEventListener() {},
    querySelectorAll: () => [],
  };
  const ctx = {
    console,
    document: doc,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    encodeURIComponent,
    TechPulse: {
      api: {
        safeUrl: (u) => (typeof u === 'string' && u.startsWith('https://') ? u : '#'),
        apiFetch: async () => ({
          ok: true,
          json: async () => ({
            title: '<script>alert(1)</script> Title',
            publisher: 'example.org',
            published_at: '2026-12-22',
            source_url: 'javascript:alert(1)',
            paragraphs: ['<img src=x onerror=alert(1)> Safe text'],
          }),
        }),
      },
      state: { getCurrentEpisode: () => null },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'briefings.js' });

  await ctx.TechPulse.briefings.openArticleReader({
    episodeId: 'ep-300',
    articleId: 'hl-123',
    title: 'Loading',
    publisher: 'example.org',
    sourceUrl: 'javascript:alert(1)',
  });

  assert.equal(els.get('article-reader-modal').classList.contains('hidden'), false);
  assert.equal(els.get('article-reader-title').textContent, '<script>alert(1)</script> Title');
  assert.equal(els.get('article-reader-link').getAttribute('href'), '#');
  assert.equal(els.get('article-reader-link').classList.contains('hidden'), true);
  assert.equal(els.get('article-reader-body').children.length, 1);
  assert.equal(els.get('article-reader-body').children[0].textContent, '<img src=x onerror=alert(1)> Safe text');
  assert.equal(els.get('article-reader-body').innerHTML, '');
});

test('PR 2 settings.js enables curated homelab dropdown, sage badge, and Test Connection', async () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'settings.js'), 'utf8');
  const els = new Map([
    ['setting-model', makeEl('setting-model', 'select')],
    ['setting-model-status-label', makeEl('setting-model-status-label', 'span')],
    ['settings-model-registry', makeEl('settings-model-registry')],
    ['provider-gemini-status', makeEl('provider-gemini-status', 'span')],
    ['provider-openrouter-status', makeEl('provider-openrouter-status', 'span')],
    ['settings-providers-msg', makeEl('settings-providers-msg', 'p')],
    ['setting-retention', makeEl('setting-retention', 'select')],
    ['setting-cron', makeEl('setting-cron', 'input')],
    ['setting-timezone', makeEl('setting-timezone', 'input')],
    ['settings-status-msg', makeEl('settings-status-msg', 'p')],
  ]);
  const calls = [];
  const doc = {
    getElementById: (id) => els.get(id) || null,
    createElement: (tag) => makeEl('', tag),
    addEventListener() {},
  };
  const ctx = {
    console,
    document: doc,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    encodeURIComponent,
    TechPulse: {
      auth: { getCsrfToken: () => 'csrf-tok' },
      api: {
        apiFetch: async (url, opts) => {
          calls.push({ url, method: (opts && opts.method) || 'GET' });
          if (url === '/api/settings') {
            return {
              ok: true,
              json: async () => ({
                revision: 2,
                config: {
                  max_episodes_retained: 14,
                  cron_schedule: '0 6 * * *',
                  timezone_id: 'Asia/Singapore',
                  chat_provider: 'gemini',
                  chat_model: 'gemini-3.6-flash',
                },
                homelab_chat_enabled: true,
                homelab_chat_models: {
                  gemini: ['gemini-3.6-flash', 'gemini-2.5-flash'],
                  openrouter: ['anthropic/claude-sonnet-4'],
                },
                selected_model_status: 'active',
                model_registry: [{ provider: 'gemini', model: 'gemini-3.6-flash', status: 'active', approval_status: 'homelab_opt_in', budget: {} }],
                provider_credentials: {
                  gemini: { source: 'environment', status: 'present_unverified' },
                  openrouter: { source: 'unconfigured', status: 'missing' },
                },
              }),
            };
          }
          if (url === '/auth/providers/gemini/test') {
            return {
              ok: true,
              json: async () => ({ ok: true, provider: 'gemini', status: 'verified', message: 'Gemini API key verified.' }),
            };
          }
          return { ok: false, status: 404, json: async () => ({}) };
        },
      },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'settings.js' });

  await ctx.TechPulse.settings.loadSettings();
  assert.equal(els.get('setting-model').disabled, false);
  assert.equal(els.get('setting-model').children.length, 3);
  assert.equal(els.get('setting-model-status-label').textContent, 'Active (homelab opt-in)');
  assert.ok(els.get('provider-gemini-status').className.includes('text-[var(--status-ok)]'));
  assert.ok(els.get('provider-openrouter-status').className.includes('text-[var(--status-err)]'));

  const testBtn = makeEl('provider-gemini-test-btn', 'button');
  els.set('provider-gemini-test-btn', testBtn);
  ctx.TechPulse.settings.initSettings();
  // Invoke the bound click handler by calling test via button dispatch
  testBtn.dispatch('click');
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(calls.some((c) => c.url === '/auth/providers/gemini/test' && c.method === 'POST'));
});

test('PR 2 chat.js Clear auto-collapses activity drawer and renders legacy disclosure', () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'chat.js'), 'utf8');
  assert.ok(code.includes('state.activityExpanded = false;'), 'clearChat must auto-collapse activity drawer');
  assert.ok(code.includes('data-chat-disclosure'), 'renderTurnNode must render disclosure pill');
});

test('PR 2 chat.js renders clickable article reader button for homelab citations without passage_id', async () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'chat.js'), 'utf8');
  const readerCalls = [];
  const messagesEl = makeEl('chat-messages');
  const doc = {
    getElementById: (id) => (id === 'chat-messages' ? messagesEl : null),
    createElement: (tag) => makeEl('', tag),
    addEventListener() {},
  };
  const turn = {
    episode_id: 'ep-250',
    attempt_id: 'att-1',
    turn_id: 'att-1',
    question: 'What happened?',
    answer: 'Grounded answer.',
    answer_explanation: { evidence_support: ['blog.example.org — Homelab Pipelines'], uncertainty: 'Homelab direct mode' },
    citations: [{
      article_id: 'art-1',
      version_id: 'v1',
      title: 'Homelab Pipelines',
      publisher: 'blog.example.org',
      source_url: 'https://blog.example.org/post',
    }],
    publisher_link: 'https://blog.example.org/post',
  };
  const ctx = {
    console,
    document: doc,
    encodeURIComponent,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    TechPulse: {
      api: {
        safeUrl: (u) => (typeof u === 'string' && u.startsWith('https://') ? u : '#'),
        apiFetch: async () => ({
          ok: true,
          json: async () => ({ episode_id: 'ep-250', completed_turns: [turn], attempts: [], events_by_attempt: {} }),
        }),
      },
      briefings: { openArticleReader: (opts) => readerCalls.push(opts) },
      episodes: {},
      state: { getCurrentEpisodeId: () => 'ep-250', getEpisode: () => ({ id: 'ep-250' }) },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'chat.js' });

  await ctx.TechPulse.chat.onEpisodeSelected({ id: 'ep-250' }, 'ep-250');
  await new Promise((r) => setTimeout(r, 15));
  const all = [];
  const walk = (n) => {
    if (!n) return;
    all.push(n);
    (n.children || []).forEach(walk);
  };
  walk(messagesEl);
  const artBtn = all.find((n) => n.className && n.className.includes('tp-open-cited-article'));
  assert.ok(artBtn, 'Expected clickable .tp-open-cited-article button');
  assert.equal(artBtn.textContent, 'Read: blog.example.org');
  artBtn.dispatch('click');
  assert.equal(readerCalls.length, 1);
  assert.equal(readerCalls[0].articleId, 'art-1');
  assert.equal(readerCalls[0].episodeId, 'ep-250');
});

test('PR 2 briefings.js openArticleReader ignores stale responses and resets unsafe source_url', async () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'briefings.js'), 'utf8');
  const els = new Map([
    ['article-reader-modal', makeEl('article-reader-modal')],
    ['article-reader-title', makeEl('article-reader-title')],
    ['article-reader-meta', makeEl('article-reader-meta')],
    ['article-reader-link', makeEl('article-reader-link', 'a')],
    ['article-reader-body', makeEl('article-reader-body')],
  ]);
  const resolvers = [];
  const doc = {
    getElementById: (id) => els.get(id) || null,
    createElement: (tag) => makeEl('', tag),
    addEventListener() {},
    querySelectorAll: () => [],
  };
  const ctx = {
    console,
    document: doc,
    encodeURIComponent,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    TechPulse: {
      api: {
        safeUrl: (u) => (typeof u === 'string' && u.startsWith('https://') ? u : '#'),
        apiFetch: () => new Promise((resolve) => resolvers.push(resolve)),
      },
      dialog: { openModal() {}, closeModal() {} },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'briefings.js' });

  const p1 = ctx.TechPulse.briefings.openArticleReader({
    episodeId: 'ep-1', articleId: 'slow', title: 'Slow', sourceUrl: 'https://example.org/slow',
  });
  const p2 = ctx.TechPulse.briefings.openArticleReader({
    episodeId: 'ep-1', articleId: 'fast', title: 'Fast', sourceUrl: 'https://example.org/fast',
  });
  resolvers[1]({
    ok: true,
    json: async () => ({ title: 'Fast Final', publisher: 'fast.org', source_url: 'javascript:alert(1)', paragraphs: ['Fast body'] }),
  });
  await p2;
  assert.equal(els.get('article-reader-title').textContent, 'Fast Final');
  assert.equal(els.get('article-reader-link').getAttribute('href'), '#');
  assert.ok(els.get('article-reader-link').classList.contains('hidden'));

  // Stale first request resolves later — must NOT overwrite Fast Final
  resolvers[0]({
    ok: true,
    json: async () => ({ title: 'Stale Slow', publisher: 'slow.org', source_url: 'https://slow.org', paragraphs: ['Stale body'] }),
  });
  await p1;
  assert.equal(els.get('article-reader-title').textContent, 'Fast Final');
});

test('PR 2 settings.js resets statusEl class to rose when provider info is missing', async () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'settings.js'), 'utf8');
  const gemStatus = makeEl('provider-gemini-status');
  gemStatus.className = 'font-mono text-[10px] text-[var(--status-ok)]';
  const els = new Map([
    ['provider-gemini-status', gemStatus],
    ['setting-model', makeEl('setting-model', 'select')],
    ['setting-model-status-label', makeEl('setting-model-status-label')],
    ['setting-model-details', makeEl('setting-model-details')],
  ]);
  const doc = {
    getElementById: (id) => els.get(id) || null,
    createElement: (tag) => makeEl('', tag),
    addEventListener() {},
    querySelectorAll: () => [],
  };
  const ctx = {
    console,
    document: doc,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    TechPulse: {
      api: {
        apiFetch: async () => ({
          ok: true,
          json: async () => ({
            revision: 1,
            initialized: true,
            config: { max_episodes_retained: 14, cron_schedule: '0 6 * * *', timezone_id: 'UTC', chat_provider: 'gemini', chat_model: 'gemini-3.6-flash' },
            model_registry: [],
            provider_credentials: { gemini: null },
          }),
        }),
      },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'settings.js' });
  await ctx.TechPulse.settings.loadSettings();
  assert.equal(gemStatus.textContent, 'unconfigured (missing)');
  assert.ok(gemStatus.className.includes('text-[var(--status-err)]'));
  assert.ok(!gemStatus.className.includes('status-ok'));
});

test('PR 2 briefings.js legacy renderSyncedBriefing shows takeaways and remaining chapter feed safely', () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'briefings.js'), 'utf8');
  const ids = [
    'synced-story-kicker', 'synced-story-source', 'synced-story-title',
    'synced-story-summary', 'synced-story-points', 'synced-story-actions',
    'up-next-card', 'up-next-kicker', 'up-next-title', 'up-next-jump-btn',
    'synced-episode-feed', 'synced-feed-count', 'synced-feed-list',
  ];
  const els = new Map(ids.map((id) => [id, makeEl(id)]));
  els.get('synced-episode-feed').classList.add('hidden');
  const doc = {
    getElementById: (id) => els.get(id) || null,
    createElement: (tag) => makeEl('', tag),
    addEventListener() {},
    querySelectorAll: () => [],
  };
  const ctx = {
    console,
    document: doc,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    TechPulse: {
      DOMAIN_IDS: ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'],
      DOMAIN_STYLES: { ai: { label: 'AI & Agents' }, cloud: { label: 'Cloud & Platforms' } },
      api: {
        safeUrl: (u) => (typeof u === 'string' && u.startsWith('https://') ? u : '#'),
        escapeHtml: (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
      },
      episodes: { isManagedEpisode: () => false, readStoryDisplay: () => ({ state: 'absent', byId: new Map() }) },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'briefings.js' });

  const ep = {
    id: 'ep-139',
    title: 'Legacy Ep',
    chapters: [
      { title: '1. AI Routing', domain: 'ai', time: '00:00', _jumpTime: '00:00', _seekable: true, _seconds: 0 },
      { title: '2. <script>alert(1)</script> Cloud', domain: 'cloud', time: '01:15', _jumpTime: '01:15', _seekable: true, _seconds: 75 },
    ],
    takeaways: {
      ai: {
        title: 'Deterministic Main-as-Router',
        bullets: ['Decoupled planning stops drift.', 'Dry-run gates protect writes.'],
        interview_framing: 'Frame routing as an enterprise control.',
      },
      cloud: {
        title: 'Multi-Region Resiliency',
        bullets: ['<img src=x onerror=alert(1)> Active-active failover.'],
      },
    },
  };
  ctx.TechPulse.briefings.renderSyncedBriefing(ep, 0, ep.chapters);
  assert.equal(els.get('synced-story-summary').textContent, 'Deterministic Main-as-Router');
  assert.ok(els.get('synced-story-points').innerHTML.includes('Decoupled planning stops drift.'));
  assert.ok(els.get('synced-story-points').innerHTML.includes('Interview Framing'));
  assert.ok(els.get('synced-story-actions').innerHTML.includes('Read Briefing'));
  assert.equal(els.get('synced-episode-feed').classList.contains('hidden'), false);
  assert.equal(els.get('synced-feed-count').textContent, '1 more in this episode');
  const feedHtml = els.get('synced-feed-list').innerHTML;
  assert.ok(!feedHtml.includes('<script>'));
  assert.ok(!feedHtml.includes('<img '));
  assert.ok(feedHtml.includes('&lt;script&gt;'));
  assert.ok(feedHtml.includes('data-feed-chapter-index="1"'));
});

test('PR 2 briefings.js switchTab all shows populated domains and switchConsoleView defaults to all', () => {
  const code = fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'briefings.js'), 'utf8');
  const domains = ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
  const els = new Map();
  ['console-view-synced', 'console-view-domains', 'console-view-passages', 'practice-deck-section',
    'console-tab-synced', 'console-tab-domains', 'console-tab-passages', 'console-tab-practice',
    'tab-btn-all'].forEach((id) => els.set(id, makeEl(id)));
  domains.forEach((d) => {
    els.set('tab-btn-' + d, makeEl('tab-btn-' + d));
    const panel = makeEl('content-' + d);
    if (d !== 'ai') panel.classList.add('hidden');
    els.set('content-' + d, panel);
  });
  const doc = { getElementById: (id) => els.get(id) || null, createElement: (tag) => makeEl('', tag), addEventListener() {}, querySelectorAll: () => [] };
  const ep = {
    id: 'ep-139',
    takeaways: {
      ai: { title: 'AI', bullets: ['b1'] },
      sec: { title: 'Sec', bullets: ['b2'] },
    },
  };
  const ctx = {
    console,
    document: doc,
    Math, Number, String, Array, Object, Boolean, JSON, RegExp, Date, Promise, Set, Map, WeakMap,
    TechPulse: {
      DOMAIN_IDS: domains,
      state: { getCurrentEpisode: () => ep },
      episodes: {},
      api: { safeUrl: (u) => u },
    },
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(code, ctx, { filename: 'briefings.js' });

  ctx.TechPulse.briefings.switchConsoleView('domains');
  assert.equal(els.get('tab-btn-all').getAttribute('aria-selected'), 'true');
  assert.equal(els.get('content-ai').classList.contains('hidden'), false);
  assert.equal(els.get('content-sec').classList.contains('hidden'), false);
  assert.equal(els.get('content-cloud').classList.contains('hidden'), true);

  ctx.TechPulse.briefings.switchTab('ai');
  assert.equal(els.get('tab-btn-all').getAttribute('aria-selected'), 'false');
  assert.equal(els.get('tab-btn-ai').getAttribute('aria-selected'), 'true');
  assert.equal(els.get('content-ai').classList.contains('hidden'), false);
  assert.equal(els.get('content-sec').classList.contains('hidden'), true);
});
