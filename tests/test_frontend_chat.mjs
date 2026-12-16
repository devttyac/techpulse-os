import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const jsModules = ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js', 'chat.js'].map((name) => ({
  name,
  code: readFileSync(new URL(`../static/js/${name}`, import.meta.url), 'utf8'),
}));

function makeEpisode(id, overrides = {}) {
  const ver = id === 'ep-200' ? 'a'.repeat(64) : 'b'.repeat(64);
  return {
    schema: 'techpulse-managed-episode-v1',
    is_managed: true,
    id,
    episode_number: Number(id.slice(3)),
    date: '2026-12-16',
    title: `Episode ${id}`,
    duration: '05:00',
    total_seconds: 300,
    audio_url: '',
    audio_availability: { podcast: { status: 'unavailable', reason: 'test' } },
    cue_alignment_status: 'unavailable',
    article_version_ids: [ver],
    source_units: [
      {
        article_id: `art-${id}`,
        version_id: ver,
        source_kind: 'html_article',
        unit_scope: 'full_article',
        title: `Article for ${id}`,
        publication: { publisher: `Pub ${id}`, source_url: `https://example.test/${id}` },
        blocks: [
          { block_id: 'b1', kind: 'paragraph', text: `Saved passage text for ${id}.`, relations: [] },
          { block_id: 'b2', kind: 'qualification', text: `Qualification caveat for ${id}.`, relations: [{ relation: 'qualifies', target_block_id: 'b1' }] },
        ],
        passages: [
          {
            passage_id: `${ver}:b1:0:20`,
            version_id: ver,
            block_id: 'b1',
            text: `Saved passage text for ${id}.`,
            source_locator: { kind: 'html', details: { selector: 'article > p:first-child' } },
          },
        ],
      },
    ],
    briefings_by_domain: {
      ai: [
        {
          job_id: `job-${id}`,
          article_id: `art-${id}`,
          version_id: ver,
          primary_domain: 'ai',
          status: 'available',
          article_title: `Article for ${id}`,
          publisher_name: `Pub ${id}`,
          publisher_url: `https://example.test/${id}`,
          briefing: {
            summary: `Summary for ${id}`,
            takeaways: [],
          },
        },
      ],
    },
    content_availability: {
      schema_version: 1,
      domains: {
        ai: { status: 'available', reason: '1 article', candidate_count: 1 },
        cloud: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
        data: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
        sec: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
        devops: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
        arch: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
        finops: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
        gov: { status: 'no_received_candidates', reason: 'none', candidate_count: 0 },
      },
    },
    practice_cards: [],
    chapters: [],
    ...overrides,
  };
}

function collectText(node) {
  if (!node) return '';
  if (node.children && node.children.length) {
    return [node.textContent || '', ...node.children.map(collectText)].join('\n');
  }
  return node.textContent || '';
}

function findNodes(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  if (Array.isArray(node.children)) {
    node.children.forEach((c) => findNodes(c, pred, out));
  }
  return out;
}

function createRuntime(fetchHandler) {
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
      href: '',
      textContent: '',
      innerHTML: '',
      disabled: false,
      style: {},
      children: [],
      parentNode: null,
      className: '',
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
      },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      removeAttribute(k) { delete attrs[k]; },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        this.children = this.children.filter((c) => c !== child);
      },
      replaceChildren(...children) {
        this.children = [];
        children.forEach((c) => this.appendChild(c));
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      dispatch(type, event = {}) {
        (listeners.get(type) || []).forEach((fn) => fn(event));
      },
      closest(selector) {
        if (selector.startsWith('.')) {
          const cls = selector.slice(1);
          if (String(this.className || '').split(/\s+/).includes(cls)) return this;
        }
        return this.parentNode && typeof this.parentNode.closest === 'function'
          ? this.parentNode.closest(selector)
          : null;
      },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      pause() {},
      load() {},
      focus() {},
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

  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    document: {
      documentElement: { setAttribute() {} },
      body: makeNode('body', ''),
      getElementById: (id) => elements.get(id) || null,
      createElement: (tag) => makeNode(tag, ''),
      querySelectorAll: () => [],
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
      dispatchDoc(type, event) {
        (docListeners.get(type) || []).forEach((fn) => fn(event));
      },
    },
    localStorage: {
      getItem: () => null,
      setItem() {},
      removeItem() {},
    },
    window: {
      location: { origin: 'https://example.test' },
      addEventListener() {},
      prompt() { return null; },
    },
    AbortController,
    Headers,
    URL,
    crypto: globalThis.crypto,
    setTimeout: () => 1,
    clearTimeout() {},
    fetch: fetchHandler,
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;

  for (const mod of jsModules) {
    vm.runInContext(mod.code, context, { filename: `static/js/${mod.name}` });
  }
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

test('TP39: per-episode state restores durable turns/attempts/events from GET /api/episodes/{id}/chat without cross-episode leakage', async () => {
  const ep200 = makeEpisode('ep-200');
  const ep201 = makeEpisode('ep-201');
  const ver200 = 'a'.repeat(64);

  const r = createRuntime(async (url) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep200, ep201] });
    if (url === '/api/episodes/ep-200/chat') {
      return jsonReply(200, {
        episode_id: 'ep-200',
        history_complete: false,
        completed_turns: [
          {
            turn_id: 'att-200',
            attempt_id: 'att-200',
            request_id: 'req-200',
            episode_id: 'ep-200',
            question: 'Question for 200?',
            answer: 'Grounded answer for 200.',
            citations: [{ article_id: 'art-ep-200', version_id: ver200, passage_id: `${ver200}:b1:0:20`, quoted_span: 'Saved passage' }],
            answer_explanation: {
              evidence_support: ['Direct quote <script>alert(1)</script> from saved article.'],
              interpretation: 'Bounded inference for 200.',
              uncertainty: 'Applies only to isolated test scope.',
            },
            actual_provider: 'gemini',
            actual_model: 'gemini-3.6-flash',
            finish_reason: 'STOP',
          },
        ],
        open_attempts: [],
        attempts: [{ attempt_id: 'att-200', request_id: 'req-200', episode_id: 'ep-200', question: 'Question for 200?', state: 'complete' }],
        events_by_attempt: {
          'att-200': [
            { attempt_id: 'att-200', sequence: 3, kind: 'provider_summary', stage: 'provider_summary', status: 'ok', reason: '', text: 'Provider thought summary separate from evidence.' },
            { attempt_id: 'att-200', sequence: 1, kind: 'application_event', stage: 'request_saved', status: 'ok', reason: '' },
            { attempt_id: 'att-200', sequence: 2, kind: 'application_event', stage: 'evidence_loaded', status: 'ok', reason: '' },
          ],
        },
      });
    }
    if (url === '/api/episodes/ep-201/chat') {
      return jsonReply(200, {
        episode_id: 'ep-201',
        history_complete: true,
        completed_turns: [
          {
            turn_id: 'att-201',
            attempt_id: 'att-201',
            episode_id: 'ep-201',
            question: 'Question for 201?',
            answer: 'Grounded answer for 201.',
            citations: [],
            answer_explanation: { evidence_support: ['201 evidence'], interpretation: '201 interp', uncertainty: '201 uncert' },
          },
        ],
        open_attempts: [],
        attempts: [{ attempt_id: 'att-201', episode_id: 'ep-201', question: 'Question for 201?', state: 'complete' }],
        events_by_attempt: {
          'att-201': [
            { attempt_id: 'att-201', sequence: 1, kind: 'application_event', stage: 'request_saved', status: 'ok', reason: '' },
          ],
        },
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  r.context.TechPulse.briefings.bindPassageDelegation();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setTimeout(resolve, 10));

  // Verify ep-200 restored
  assert.match(r.elements.get('chat-ep-badge').textContent, /ep-200/);
  assert.match(r.elements.get('chat-status-banner').textContent, /incomplete/i);
  const msgText200 = collectText(r.elements.get('chat-messages'));
  assert.match(msgText200, /Grounded answer for 200/);
  assert.match(msgText200, /Saved evidence/);
  assert.match(msgText200, /TechPulse interpretation/);
  assert.match(msgText200, /Uncertainty/);
  // Provider summary is NOT in evidence/chat-messages, ONLY in #chat-provider-summary
  assert.doesNotMatch(msgText200, /Provider thought summary/);
  assert.equal(r.elements.get('chat-provider-summary').textContent, 'Provider thought summary separate from evidence.');
  // Activity timeline sorted by sequence 1, 2, 3
  const timelineItems = r.elements.get('chat-activity-timeline').children.map((c) => c.textContent);
  assert.match(timelineItems[0], /^#1 \[request_saved\]/);
  assert.match(timelineItems[1], /^#2 \[evidence_loaded\]/);
  assert.match(timelineItems[2], /^#3 \[provider_summary\]/);
  // Script payload stayed inert text (zero innerHTML script nodes)
  assert.equal(r.elements.get('chat-messages').innerHTML, '');

  // Expand Activity on ep-200, switch to ep-201, verify isolation & collapsed default on ep-201
  r.context.TechPulse.chat.toggleActivityPanel();
  assert.equal(r.elements.get('chat-activity-toggle').getAttribute('aria-expanded'), 'true');
  assert.equal(r.elements.get('chat-activity-panel').classList.contains('hidden'), false);

  await r.context.changeEpisode('ep-201');
  await new Promise((resolve) => setTimeout(resolve, 10));
  const msgText201 = collectText(r.elements.get('chat-messages'));
  assert.match(msgText201, /Grounded answer for 201/);
  assert.doesNotMatch(msgText201, /Grounded answer for 200/);
  assert.equal(r.elements.get('chat-activity-toggle').getAttribute('aria-expanded'), 'false');
  assert.equal(r.elements.get('chat-activity-panel').classList.contains('hidden'), true);
  assert.equal(r.elements.get('chat-provider-summary').textContent, 'No provider summary available.');

  // Switch back to ep-200 -> Activity disclosure state survives episode switching!
  await r.context.changeEpisode('ep-200');
  assert.equal(r.elements.get('chat-activity-toggle').getAttribute('aria-expanded'), 'true');
  assert.equal(r.elements.get('chat-activity-panel').classList.contains('hidden'), false);

  // Inspect saved passage button opens Saved Passage Viewer modal
  const inspectBtns = findNodes(r.elements.get('chat-messages'), (n) => String(n.className || '').includes('tp-inspect-passage'));
  assert.equal(inspectBtns.length, 1);
  r.context.document.dispatchDoc('click', { target: inspectBtns[0] });
  assert.equal(r.elements.get('passage-viewer-modal').classList.contains('hidden'), false);
  assert.equal(r.elements.get('passage-modal-text').textContent, 'Saved passage text for ep-200.');

  // Logical spacing classes (ms-6 / me-2) used instead of physical ml-6 / mr-2
  const turnBoxes = findNodes(r.elements.get('chat-messages'), (n) => /\b(ms-6|me-2)\b/.test(String(n.className || '')));
  assert.equal(turnBoxes.length, 2);
});

test('TP39: restored started open attempt is treated as non-retryable (#chat-retry-btn stays hidden)', async () => {
  const ep200 = makeEpisode('ep-200');
  const r = createRuntime(async (url) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep200] });
    if (url === '/api/episodes/ep-200/chat') {
      return jsonReply(200, {
        episode_id: 'ep-200',
        history_complete: true,
        completed_turns: [],
        open_attempts: [
          { attempt_id: 'att-started-1', request_id: 'req-started-1', episode_id: 'ep-200', question: 'Still starting?', state: 'started' },
        ],
        attempts: [
          { attempt_id: 'att-started-1', request_id: 'req-started-1', episode_id: 'ep-200', question: 'Still starting?', state: 'started' },
        ],
        events_by_attempt: {},
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(r.elements.get('chat-retry-btn').classList.contains('hidden'), true);
  assert.equal(r.context.TechPulse.chat.getEpisodeConversation('ep-200').lastRetryable, null);
});

test('TP39: requires selected episode_id (never ep-142), handles 503 with zero offline keyword fallback', async () => {
  const ep200 = makeEpisode('ep-200');
  const postBodies = [];
  let episodesList = [];

  const r = createRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: episodesList });
    if (url.endsWith('/chat') && options.method !== 'POST') {
      return jsonReply(200, { episode_id: 'ep-200', history_complete: true, completed_turns: [], open_attempts: [], attempts: [], events_by_attempt: {} });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      postBodies.push(JSON.parse(options.body));
      return jsonReply(503, { detail: 'Chat model and adapter are not approved' });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  // No episode selected -> submit refuses without calling /api/chat or falling back to ep-142
  r.elements.get('chat-input').value = 'Why did this fail?';
  r.context.handleChatSubmit();
  assert.equal(postBodies.length, 0);
  assert.match(r.elements.get('chat-status-banner').textContent, /Select an episode/i);

  // Load ep-200, submit -> 503 renders exact disabled notice with zero offline keyword answer
  episodesList = [ep200];
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setTimeout(resolve, 10));

  r.elements.get('chat-input').value = 'What is the AI takeaway?';
  r.context.handleChatSubmit();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(postBodies.length, 1);
  assert.equal(postBodies[0].episode_id, 'ep-200');
  assert.notEqual(postBodies[0].episode_id, 'ep-142');
  assert.ok(postBodies[0].request_id);
  assert.ok(postBodies[0].attempt_id);
  assert.ok(postBodies[0].client_idempotency_key);
  assert.equal(r.elements.get('chat-status-banner').textContent, 'AI chat disabled pending model & adapter approval');
  const conv = r.context.TechPulse.chat.getEpisodeConversation('ep-200');
  assert.equal(conv.turns.length, 0);
});

test('TP39: Stop (AbortController + Cancelled terminal guard) ignores late replies, and Manual Retry uses new idempotency key', async () => {
  const ep200 = makeEpisode('ep-200');
  const requests = [];
  let resolveSlowCall = null;
  let abortedObserved = false;

  const r = createRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep200] });
    if (url === '/api/episodes/ep-200/chat') {
      return jsonReply(200, { episode_id: 'ep-200', history_complete: true, completed_turns: [], open_attempts: [], attempts: [], events_by_attempt: {} });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      const body = JSON.parse(options.body);
      requests.push(body);
      if (requests.length === 1) {
        if (options.signal) {
          options.signal.addEventListener('abort', () => { abortedObserved = true; });
        }
        return new Promise((resolve) => {
          resolveSlowCall = () => resolve(jsonReply(200, {
            status: 'validated',
            answer: 'LATE REPLY MUST BE IGNORED',
          }));
        });
      }
      return jsonReply(200, {
        status: 'validated',
        answer: 'Retried verified answer.',
        publisher_link: 'javascript:alert(1)',
        citations: [],
        answer_explanation: {
          evidence_support: ['Retry evidence item'],
          interpretation: 'Retry interpretation',
          uncertainty: 'Retry uncertainty',
        },
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setTimeout(resolve, 10));

  r.elements.get('chat-input').value = 'Explain retry bounds';
  r.context.handleChatSubmit();
  assert.equal(r.elements.get('chat-stop-btn').classList.contains('hidden'), false);

  // Stop the in-flight request
  r.context.TechPulse.chat.stopChatRequest();
  assert.equal(abortedObserved, true);
  assert.equal(r.elements.get('chat-stop-btn').classList.contains('hidden'), true);
  assert.equal(r.elements.get('chat-retry-btn').classList.contains('hidden'), false);

  // Late response arrives after Cancelled -> ignored by terminal guard
  resolveSlowCall();
  await new Promise((resolve) => setTimeout(resolve, 10));
  const convAfterStop = r.context.TechPulse.chat.getEpisodeConversation('ep-200');
  assert.equal(convAfterStop.turns.length, 0);
  assert.doesNotMatch(collectText(r.elements.get('chat-messages')), /LATE REPLY MUST BE IGNORED/);

  // Manual Retry uses same episode_id + question, same request_id, NEW attempt_id & NEW client_idempotency_key
  await r.context.TechPulse.chat.retryLastChat();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].episode_id, 'ep-200');
  assert.equal(requests[1].query, 'Explain retry bounds');
  assert.equal(requests[1].request_id, requests[0].request_id);
  assert.notEqual(requests[1].attempt_id, requests[0].attempt_id);
  assert.notEqual(requests[1].client_idempotency_key, requests[0].client_idempotency_key);
  assert.match(collectText(r.elements.get('chat-messages')), /Retried verified answer/);
  // Unsafe javascript: publisher_link must be blocked (no <a> rendered)
  const links = findNodes(r.elements.get('chat-messages'), (n) => n.tagName === 'A');
  assert.equal(links.length, 0);
});

test('TP39: late response for ep-200 after switching to ep-201 never leaks into ep-201 DOM, and outcomes/401 behave distinctly', async () => {
  const ep200 = makeEpisode('ep-200');
  const ep201 = makeEpisode('ep-201');
  let resolveEp200 = null;
  let nextOutcome = null;

  const r = createRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep200, ep201] });
    if (url === '/api/episodes/ep-200/chat' || url === '/api/episodes/ep-201/chat') {
      const epId = url.split('/')[3];
      return jsonReply(200, { episode_id: epId, history_complete: true, completed_turns: [], open_attempts: [], attempts: [], events_by_attempt: {} });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      const body = JSON.parse(options.body);
      if (body.episode_id === 'ep-200') {
        return new Promise((resolve) => {
          resolveEp200 = () => resolve(jsonReply(200, {
            status: 'validated',
            answer: 'Answer meant only for ep-200',
            answer_explanation: { evidence_support: ['ev'], interpretation: 'int', uncertainty: 'unc' },
          }));
        });
      }
      return nextOutcome();
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setTimeout(resolve, 10));

  // Start request on ep-200, then switch to ep-201 before it resolves
  r.elements.get('chat-input').value = 'Ep 200 question';
  r.context.handleChatSubmit();
  await r.context.changeEpisode('ep-201');
  await new Promise((resolve) => setTimeout(resolve, 10));

  resolveEp200();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.doesNotMatch(collectText(r.elements.get('chat-messages')), /Answer meant only for ep-200/);
  assert.equal(r.context.TechPulse.chat.getEpisodeConversation('ep-200').turns.length, 1);
  assert.equal(r.context.TechPulse.chat.getEpisodeConversation('ep-201').turns.length, 0);

  // Distinct refusal / failure / 401 outcomes on ep-201
  const outcomes = [
    [200, { status: 'grounding_unavailable' }, /Grounding unavailable/i],
    [200, { status: 'insufficient_support' }, /Insufficient support/i],
    [200, { status: 'clarification_required', clarification_prompt: 'Which article do you mean?' }, /Which article do you mean/i],
    [200, { status: 'input_budget_exceeded' }, /20,000-token/i],
    [200, { status: 'incomplete_stream', terminal_reason: 'broken_stream:incomplete_stream' }, /incomplete_stream/i],
  ];

  for (const [status, payload, pattern] of outcomes) {
    nextOutcome = () => jsonReply(status, payload);
    r.elements.get('chat-input').value = 'Test question';
    r.context.handleChatSubmit();
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.match(r.elements.get('chat-status-banner').textContent, pattern);
  }

  // 401 preserves unsent input
  nextOutcome = () => jsonReply(401, { detail: 'Session expired' });
  r.elements.get('chat-input').value = 'Preserve this unsent prompt';
  r.context.handleChatSubmit();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(r.elements.get('chat-input').value, 'Preserve this unsent prompt');
  assert.match(r.elements.get('chat-status-banner').textContent, /preserved/i);
});
