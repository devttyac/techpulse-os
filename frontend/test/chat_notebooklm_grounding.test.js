'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const HTML = fs.readFileSync(path.join(REPO_ROOT, 'static', 'index.html'), 'utf8');
const JS_MODULES = ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js', 'chat.js'].map((name) => ({
  name,
  code: fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', name), 'utf8'),
}));

function collectText(node) {
  if (!node) return '';
  const parts = [];
  if (node.textContent && (!node.children || node.children.length === 0)) {
    parts.push(node.textContent);
  } else if (node.textContent && (!node.children || !node.children.length)) {
    parts.push(node.textContent);
  }
  if (Array.isArray(node.children) && node.children.length > 0) {
    if (node.textContent) parts.push(node.textContent);
    node.children.forEach((child) => parts.push(collectText(child)));
  }
  return parts.filter(Boolean).join(' ');
}

function findNodes(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  if (Array.isArray(node.children)) {
    node.children.forEach((c) => findNodes(c, pred, out));
  }
  return out;
}

function createChatRuntime(fetchHandler) {
  const elements = new Map();
  const docListeners = new Map();
  const innerHtmlViolations = [];
  const scrollIntoViewCalls = [];

  function makeNode(tag = 'div', id = '', forbidInnerHtml = false) {
    const classes = new Set();
    const attrs = {};
    const listeners = new Map();
    let textVal = '';
    let htmlVal = '';

    const node = {
      tagName: String(tag || 'div').toUpperCase(),
      id,
      type: '',
      title: '',
      value: '',
      href: '',
      target: '',
      rel: '',
      disabled: false,
      style: { setProperty() {}, getPropertyValue() { return ''; } },
      children: [],
      parentNode: null,
      className: '',
      classList: {
        add: (...names) => names.forEach((n) => n && classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
        toggle: (n, force) => {
          if (force === undefined) {
            if (classes.has(n)) { classes.delete(n); return false; }
            classes.add(n); return true;
          }
          if (force) classes.add(n); else classes.delete(n);
          return Boolean(force);
        },
      },
      setAttribute(k, v) {
        const sv = String(v);
        attrs[k] = sv;
        if (k === 'class') this.className = sv;
        if (k === 'title') this.title = sv;
        if (k === 'id') this.id = sv;
      },
      getAttribute(k) {
        return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
      },
      removeAttribute(k) { delete attrs[k]; },
      appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        this.children = this.children.filter((c) => c !== child);
      },
      replaceChildren(...nextChildren) {
        this.children = [];
        textVal = '';
        nextChildren.forEach((c) => this.appendChild(c));
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      removeEventListener(type, fn) {
        if (!listeners.has(type)) return;
        listeners.set(type, listeners.get(type).filter((f) => f !== fn));
      },
      dispatch(type, event = {}) {
        const ev = {
          target: this,
          currentTarget: this,
          defaultPrevented: false,
          preventDefault() { this.defaultPrevented = true; },
          stopPropagation() {},
          ...event,
        };
        (listeners.get(type) || []).forEach((fn) => fn(ev));
        return ev;
      },
      click() {
        this.dispatch('click');
      },
      closest(selector) {
        if (selector.startsWith('.')) {
          const cls = selector.slice(1);
          const allCls = new Set([...String(this.className || '').split(/\s+/), ...classes]);
          if (allCls.has(cls)) return this;
        }
        return this.parentNode && typeof this.parentNode.closest === 'function'
          ? this.parentNode.closest(selector)
          : null;
      },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      scrollIntoView(opts) {
        scrollIntoViewCalls.push({ node: this, opts });
      },
      pause() {},
      load() {},
      focus() {},
    };

    Object.defineProperties(node, {
      textContent: {
        get: () => textVal,
        set(v) {
          textVal = String(v == null ? '' : v);
          if (textVal === '') this.children = [];
        },
      },
      innerHTML: {
        get: () => htmlVal,
        set(v) {
          if (forbidInnerHtml) innerHtmlViolations.push({ tag: node.tagName, id: node.id, value: String(v) });
          htmlVal = String(v == null ? '' : v);
        },
      },
      firstChild: {
        get: () => node.children[0] || null,
      },
    });

    return node;
  }

  for (const match of HTML.matchAll(/\bid="([^"]+)"/g)) {
    const id = match[1];
    const isChatNode = id.startsWith('chat-');
    const node = makeNode('div', id, isChatNode);
    const tagMatch = HTML.match(new RegExp(`id="${id}"[^>]*class="([^"]*)"`));
    if (tagMatch && tagMatch[1].split(/\s+/).includes('hidden')) {
      node.classList.add('hidden');
    }
    elements.set(id, node);
  }

  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    document: {
      documentElement: { setAttribute() {} },
      body: makeNode('body', ''),
      getElementById: (id) => elements.get(id) || null,
      // Enforce zero innerHTML across all dynamically created nodes in chat.js
      createElement: (tag) => makeNode(tag, '', true),
      querySelectorAll: () => [],
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
      removeEventListener(type, fn) {
        if (!docListeners.has(type)) return;
        docListeners.set(type, docListeners.get(type).filter((f) => f !== fn));
      },
      dispatchDoc(type, event) {
        (docListeners.get(type) || []).forEach((fn) => fn({
          defaultPrevented: false,
          preventDefault() { this.defaultPrevented = true; },
          ...event,
        }));
      },
    },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    window: {
      location: { origin: 'https://studio.techpulse.test' },
      addEventListener() {},
      prompt() { return null; },
    },
    AbortController,
    Headers,
    URL,
    crypto: globalThis.crypto,
    Promise,
    setTimeout: (fn) => { if (typeof fn === 'function') fn(); return 1; },
    clearTimeout() {},
    fetch: fetchHandler,
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;

  for (const mod of JS_MODULES) {
    vm.runInContext(mod.code, context, { filename: `static/js/${mod.name}` });
  }

  return { elements, context, innerHtmlViolations, scrollIntoViewCalls };
}

function jsonReply(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    clone() { return this; },
  };
}

function buildMultiSourceEpisode() {
  const verA = 'a'.repeat(64);
  const verB = 'b'.repeat(64);
  return {
    schema: 'techpulse-managed-episode-v1',
    is_managed: true,
    id: 'ep-410',
    episode_number: 410,
    date: '2026-12-29',
    title: 'NotebookLM Multi-Source Grounding Episode',
    duration: '07:30',
    total_seconds: 450,
    audio_url: '',
    audio_availability: { podcast: { status: 'unavailable', reason: 'test' } },
    cue_alignment_status: 'unavailable',
    article_version_ids: [verA, verB],
    source_units: [
      {
        article_id: 'art-cf-edge',
        version_id: verA,
        source_kind: 'html_article',
        unit_scope: 'full_article',
        title: 'Zero-RTT Edge Routing Architecture',
        publication: {
          publisher: 'Cloudflare Blog',
          source_url: 'https://blog.cloudflare.com/zero-rtt-edge-routing',
        },
        blocks: [
          { block_id: 'b1', kind: 'paragraph', text: 'Anycast connection coalescing cut p95 handshake overhead by 42%.', relations: [] },
        ],
        passages: [
          {
            passage_id: `${verA}:b1:0:64`,
            version_id: verA,
            block_id: 'b1',
            text: 'Anycast connection coalescing cut p95 handshake overhead by 42%.',
            source_locator: { kind: 'html', details: { selector: 'article > p:nth-of-type(1)' } },
          },
        ],
      },
      {
        article_id: 'art-acm-tail',
        version_id: verB,
        source_kind: 'html_article',
        unit_scope: 'full_article',
        title: 'Hedged Requests Under Tail Amplification',
        publication: {
          publisher: 'ACM Queue',
          source_url: 'https://queue.acm.org/hedged-requests-tail',
        },
        blocks: [
          { block_id: 'b2', kind: 'paragraph', text: 'Capping secondary hedged probes at 5% token bucket budget prevents retry storms.', relations: [] },
        ],
        passages: [
          {
            passage_id: `${verB}:b2:0:80`,
            version_id: verB,
            block_id: 'b2',
            text: 'Capping secondary hedged probes at 5% token bucket budget prevents retry storms.',
            source_locator: { kind: 'html', details: { selector: 'article > p:nth-of-type(3)' } },
          },
        ],
      },
    ],
    briefings_by_domain: {},
    content_availability: { schema_version: 1, domains: {} },
    practice_cards: [],
    chapters: [],
  };
}

test('PR #73: inline [1]/[2] citation badges & bottom citation bar render DOM-only with per-citation URLs and leave [99]/code plain', async () => {
  const stylesCss = fs.readFileSync(path.join(REPO_ROOT, 'static', 'styles.css'), 'utf8');
  assert.match(stylesCss, /\.tp-inline-citation\{/);
  assert.match(stylesCss, /\.tp-followup-chips\{/);
  assert.match(stylesCss, /\.tp-followup-chip\{/);

  const ep = buildMultiSourceEpisode();
  const verA = 'a'.repeat(64);
  const verB = 'b'.repeat(64);
  const pidA = `${verA}:b1:0:64`;
  const pidB = `${verB}:b2:0:80`;

  const r = createChatRuntime(async (url) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep] });
    if (url === '/api/episodes/ep-410/chat') {
      return jsonReply(200, {
        episode_id: 'ep-410',
        history_complete: true,
        completed_turns: [
          {
            turn_id: 'turn-inline-1',
            attempt_id: 'att-inline-1',
            episode_id: 'ep-410',
            question: 'How do connection coalescing and hedged probes interact?',
            answer: [
              'Handshake latency dropped **42% [1]** via Anycast coalescing while `buckets[1]` stayed bounded.',
              '- Secondary hedged probes stay under a 5% budget [2]; unverified [99] and partial [3] stay plain text.',
            ].join('\n'),
            publisher_link: 'https://blog.cloudflare.com/zero-rtt-edge-routing',
            citations: [
              {
                article_id: 'art-cf-edge',
                version_id: verA,
                passage_id: pidA,
                title: 'Zero-RTT Edge Routing Architecture',
                publisher: 'Cloudflare Blog',
                source_url: 'https://blog.cloudflare.com/zero-rtt-edge-routing',
                quoted_span: 'cut p95 handshake overhead by 42%',
              },
              {
                article_id: 'art-acm-tail',
                version_id: verB,
                passage_id: pidB,
                title: 'Hedged Requests Under Tail Amplification',
                publisher: 'ACM Queue',
                source_url: 'https://queue.acm.org/hedged-requests-tail',
                quoted_span: 'Capping secondary hedged probes at 5% token bucket budget',
              },
              {
                article_id: 'art-no-passage',
                title: 'Metadata-only reference',
                publisher: 'Example Org',
                source_url: 'javascript:alert(1)',
              },
            ],
            answer_explanation: { evidence_support: [], interpretation: '', uncertainty: '' },
          },
        ],
        open_attempts: [],
        attempts: [{ attempt_id: 'att-inline-1', episode_id: 'ep-410', question: 'How do connection coalescing and hedged probes interact?', state: 'complete' }],
        events_by_attempt: {},
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  r.context.TechPulse.briefings.bindPassageDelegation();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setImmediate(resolve));

  // Strict DOM-only invariant: zero innerHTML assignments in chat rendering
  assert.deepEqual(r.innerHtmlViolations, []);

  const chatMessages = r.elements.get('chat-messages');
  const inlineBadges = findNodes(
    chatMessages,
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-inline-citation')
  );
  assert.equal(inlineBadges.length, 2, 'Only valid [1] and [2] with version_id+passage_id become inline buttons');

  // Badge [1] attributes
  assert.equal(inlineBadges[0].textContent, '[1]');
  assert.ok(String(inlineBadges[0].className).includes('tp-inspect-passage'));
  assert.equal(inlineBadges[0].getAttribute('aria-label'), 'Inspect cited passage 1: Zero-RTT Edge Routing Architecture');
  assert.equal(inlineBadges[0].getAttribute('title'), 'Cloudflare Blog \u2014 Zero-RTT Edge Routing Architecture');
  assert.equal(inlineBadges[0].getAttribute('data-passage-article'), 'art-cf-edge');
  assert.equal(inlineBadges[0].getAttribute('data-passage-version'), verA);
  assert.equal(inlineBadges[0].getAttribute('data-passage-id'), pidA);
  assert.equal(inlineBadges[0].getAttribute('data-passage-title'), 'Zero-RTT Edge Routing Architecture');
  assert.equal(inlineBadges[0].getAttribute('data-passage-pub'), 'Cloudflare Blog');
  assert.equal(inlineBadges[0].getAttribute('data-passage-url'), 'https://blog.cloudflare.com/zero-rtt-edge-routing');
  assert.equal(inlineBadges[0].getAttribute('data-passage-quote'), 'cut p95 handshake overhead by 42%');

  // Badge [2] uses citation #2's own URL/title/publisher (never turn-level pubHref!)
  assert.equal(inlineBadges[1].textContent, '[2]');
  assert.equal(inlineBadges[1].getAttribute('aria-label'), 'Inspect cited passage 2: Hedged Requests Under Tail Amplification');
  assert.equal(inlineBadges[1].getAttribute('title'), 'ACM Queue \u2014 Hedged Requests Under Tail Amplification');
  assert.equal(inlineBadges[1].getAttribute('data-passage-article'), 'art-acm-tail');
  assert.equal(inlineBadges[1].getAttribute('data-passage-version'), verB);
  assert.equal(inlineBadges[1].getAttribute('data-passage-id'), pidB);
  assert.equal(inlineBadges[1].getAttribute('data-passage-title'), 'Hedged Requests Under Tail Amplification');
  assert.equal(inlineBadges[1].getAttribute('data-passage-pub'), 'ACM Queue');
  assert.equal(inlineBadges[1].getAttribute('data-passage-url'), 'https://queue.acm.org/hedged-requests-tail');

  // Out-of-range [99], partial citation [3], and inline code `buckets[1]` remain plain text / <code>
  const fullText = collectText(chatMessages);
  assert.match(fullText, /\[99\]/);
  assert.match(fullText, /\[3\]/);
  const codeNodes = findNodes(chatMessages, (n) => n.tagName === 'CODE');
  assert.equal(codeNodes.length, 1);
  assert.equal(codeNodes[0].textContent, 'buckets[1]');

  // Bottom citation bar buttons ALSO carry per-citation URLs, titles, and publishers (never hardcoded pubHref)
  const bottomPassageBtns = findNodes(
    chatMessages,
    (n) =>
      n.tagName === 'BUTTON' &&
      String(n.className || '').includes('tp-inspect-passage') &&
      !String(n.className || '').includes('tp-inline-citation')
  );
  assert.equal(bottomPassageBtns.length, 2);
  assert.equal(bottomPassageBtns[0].getAttribute('data-passage-url'), 'https://blog.cloudflare.com/zero-rtt-edge-routing');
  assert.equal(bottomPassageBtns[0].getAttribute('data-passage-title'), 'Zero-RTT Edge Routing Architecture');
  assert.equal(bottomPassageBtns[0].getAttribute('data-passage-pub'), 'Cloudflare Blog');
  assert.equal(bottomPassageBtns[1].getAttribute('data-passage-url'), 'https://queue.acm.org/hedged-requests-tail');
  assert.equal(bottomPassageBtns[1].getAttribute('data-passage-title'), 'Hedged Requests Under Tail Amplification');
  assert.equal(bottomPassageBtns[1].getAttribute('data-passage-pub'), 'ACM Queue');

  // Clicking inline [2] opens #passage-viewer-modal hydrated with citation #2's exact passage & ACM Queue URL
  r.context.document.dispatchDoc('click', { target: inlineBadges[1] });
  assert.equal(r.elements.get('passage-viewer-modal').classList.contains('hidden'), false);
  assert.equal(r.elements.get('passage-modal-title').textContent, 'Hedged Requests Under Tail Amplification');
  assert.equal(r.elements.get('passage-modal-publisher').textContent, 'ACM Queue');
  assert.equal(
    r.elements.get('passage-modal-text').textContent,
    'Capping secondary hedged probes at 5% token bucket budget prevents retry storms.'
  );
  assert.equal(r.elements.get('passage-modal-publisher-link').href, 'https://queue.acm.org/hedged-requests-tail');
});

test('PR #73: grounded starter chips and follow_up_questions chips populate #chat-input and immediately send POST /api/chat', async () => {
  const ep = buildMultiSourceEpisode();
  const sentBodies = [];

  const r = createChatRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep] });
    if (url === '/api/episodes/ep-410/chat') {
      return jsonReply(200, {
        episode_id: 'ep-410',
        history_complete: true,
        completed_turns: [],
        open_attempts: [],
        attempts: [],
        events_by_attempt: {},
      });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      const payload = JSON.parse(options.body);
      sentBodies.push(payload);
      return jsonReply(200, {
        status: 'validated',
        turn_id: 'turn-' + sentBodies.length,
        answer: 'Verified answer #' + sentBodies.length + ' [1].',
        citations: [
          {
            article_id: 'art-cf-edge',
            version_id: 'a'.repeat(64),
            passage_id: `${'a'.repeat(64)}:b1:0:64`,
            title: 'Zero-RTT Edge Routing Architecture',
            publisher: 'Cloudflare Blog',
            source_url: 'https://blog.cloudflare.com/zero-rtt-edge-routing',
          },
        ],
        follow_up_questions: [
          'How does the 5% hedged token bucket behave during regional packet loss?',
          'What TLS replay safeguards apply to Zero-RTT coalescing?',
        ],
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setImmediate(resolve));

  // 1. Starter chips are grounded in ep.source_units titles and click-to-send immediately
  const starterContainer = r.elements.get('chat-starter-chips');
  const starterBtns = findNodes(starterContainer, (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-starter-chip'));
  assert.equal(starterBtns.length, 2);
  assert.match(starterBtns[0].textContent, /Zero-RTT Edge Routing Architecture/);
  assert.match(starterBtns[1].textContent, /Hedged Requests Under Tail Amplification/);

  const firstPrompt = starterBtns[0].textContent;
  starterBtns[0].click();
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(sentBodies.length, 1, 'Clicking starter chip immediately dispatches POST /api/chat');
  assert.equal(sentBodies[0].episode_id, 'ep-410');
  assert.equal(sentBodies[0].query, firstPrompt);

  // 2. Response renders .tp-followup-chips with clickable .tp-followup-chip buttons that click-to-send immediately
  const chatMessages = r.elements.get('chat-messages');
  const followUpBtns = findNodes(chatMessages, (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-followup-chip'));
  assert.equal(followUpBtns.length, 2);
  assert.equal(followUpBtns[0].textContent, 'How does the 5% hedged token bucket behave during regional packet loss?');
  assert.equal(followUpBtns[1].textContent, 'What TLS replay safeguards apply to Zero-RTT coalescing?');

  followUpBtns[1].click();
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(sentBodies.length, 2, 'Clicking follow-up chip immediately dispatches POST /api/chat');
  assert.equal(sentBodies[1].episode_id, 'ep-410');
  assert.equal(sentBodies[1].query, 'What TLS replay safeguards apply to Zero-RTT coalescing?');
  assert.deepEqual(r.innerHtmlViolations, []);
});

test('PI-ADV-01 & 4-digit bound: metadata-only citation strips unsafe javascript:/data: source_url before openArticleReader, and [1000] inline badge tokenizes up to 4 digits', async () => {
  const ep = buildMultiSourceEpisode();
  const readerCalls = [];

  const r = createChatRuntime(async (url) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep] });
    if (url === '/api/episodes/ep-410/chat') {
      return jsonReply(200, {
        episode_id: 'ep-410',
        history_complete: true,
        completed_turns: [
          {
            turn_id: 'turn-pi-adv-01',
            attempt_id: 'att-pi-adv-01',
            episode_id: 'ep-410',
            question: 'Inspect hostile metadata-only citation URLs',
            answer: 'Grounded response.',
            citations: [
              {
                article_id: 'art-hostile-js',
                title: 'Hostile JS Link',
                publisher: 'Untrusted Feed',
                source_url: 'javascript:alert(document.cookie)',
              },
              {
                article_id: 'art-hostile-data',
                title: 'Hostile Data Link',
                publisher: 'Untrusted Data',
                source_url: 'data:text/html,<script>alert(1)</script>',
              },
              {
                article_id: 'art-safe-https',
                title: 'Safe HTTPS Link',
                publisher: 'Trusted Pub',
                source_url: 'https://trusted.example.org/post',
              },
            ],
            answer_explanation: { evidence_support: [], interpretation: '', uncertainty: '' },
          },
        ],
        open_attempts: [],
        attempts: [{ attempt_id: 'att-pi-adv-01', episode_id: 'ep-410', question: 'Inspect hostile metadata-only citation URLs', state: 'complete' }],
        events_by_attempt: {},
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.briefings.openArticleReader = (opts) => {
    readerCalls.push(opts);
  };
  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setImmediate(resolve));

  const chatMessages = r.elements.get('chat-messages');
  const readBtns = findNodes(
    chatMessages,
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-open-cited-article')
  );
  assert.equal(readBtns.length, 3);

  readBtns[0].click();
  readBtns[1].click();
  readBtns[2].click();

  assert.equal(readerCalls.length, 3);
  assert.equal(readerCalls[0].sourceUrl, '', 'javascript: source_url must be stripped to empty string before openArticleReader');
  assert.equal(readerCalls[1].sourceUrl, '', 'data: source_url must be stripped to empty string before openArticleReader');
  assert.equal(readerCalls[2].sourceUrl, 'https://trusted.example.org/post');

  // Verify 4-digit [1000] inline citation tokenization aligns with backend _HOMELAB_INLINE_CITATION_RE
  const fourDigitCits = Array.from({ length: 1000 }, (_, i) => (
    i === 999
      ? {
          article_id: 'art-1000',
          version_id: 'c'.repeat(64),
          passage_id: 'p-1000',
          title: 'Thousandth Passage',
          publisher: 'Deep Corpus',
          source_url: 'https://corpus.example.org/1000',
        }
      : { article_id: 'art-' + (i + 1) }
  ));
  const scratchParent = r.context.document.createElement('div');
  r.context.TechPulse.chat.renderMarkdownBlocks(
    r.context.document,
    scratchParent,
    'Deep corpus citation [1000] resolves cleanly.',
    fourDigitCits,
    ep
  );
  const badge1000 = findNodes(scratchParent, (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-inline-citation'));
  assert.equal(badge1000.length, 1);
  assert.equal(badge1000[0].textContent, '[1000]');
  assert.equal(badge1000[0].getAttribute('data-passage-url'), 'https://corpus.example.org/1000');
});

test('CR-003: clicking starter or follow-up chip while a request is in flight neither dispatches duplicate POST /api/chat nor overwrites #chat-input', async () => {
  const ep = buildMultiSourceEpisode();
  const sentBodies = [];
  let resolveInFlight = null;

  const r = createChatRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep] });
    if (url === '/api/episodes/ep-410/chat') {
      return jsonReply(200, {
        episode_id: 'ep-410',
        history_complete: true,
        completed_turns: [
          {
            turn_id: 'turn-existing',
            attempt_id: 'att-existing',
            episode_id: 'ep-410',
            question: 'Initial question',
            answer: 'Initial grounded answer.',
            citations: [],
            follow_up_questions: ['Follow-up chip while busy?'],
          },
        ],
        open_attempts: [],
        attempts: [{ attempt_id: 'att-existing', episode_id: 'ep-410', question: 'Initial question', state: 'complete' }],
        events_by_attempt: {},
      });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      sentBodies.push(JSON.parse(options.body));
      return new Promise((resolve) => {
        resolveInFlight = () => resolve(jsonReply(200, {
          status: 'validated',
          turn_id: 'turn-inflight',
          answer: 'Completed in-flight answer.',
          citations: [],
        }));
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setImmediate(resolve));

  // Start an in-flight request, then type a draft in #chat-input while waiting
  const chatInput = r.elements.get('chat-input');
  chatInput.value = 'First in-flight question';
  r.context.handleChatSubmit();
  assert.equal(sentBodies.length, 1);

  chatInput.value = 'Unsent user draft typed while waiting';

  // Click a starter chip while request #1 is still in flight
  const starterBtns = findNodes(
    r.elements.get('chat-starter-chips'),
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-starter-chip')
  );
  assert.ok(starterBtns.length > 0);
  starterBtns[0].click();

  assert.equal(sentBodies.length, 1, 'Starter chip must not dispatch duplicate POST /api/chat while in flight');
  assert.equal(chatInput.value, 'Unsent user draft typed while waiting', 'Starter chip must not overwrite #chat-input while in flight');
  assert.match(r.elements.get('chat-status-banner').textContent, /Wait for the current response to finish/i);

  // Click a follow-up chip while request #1 is still in flight
  const followUpBtns = findNodes(
    r.elements.get('chat-messages'),
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-followup-chip')
  );
  assert.equal(followUpBtns.length, 1);
  followUpBtns[0].click();

  assert.equal(sentBodies.length, 1, 'Follow-up chip must not dispatch duplicate POST /api/chat while in flight');
  assert.equal(chatInput.value, 'Unsent user draft typed while waiting', 'Follow-up chip must not overwrite #chat-input while in flight');

  // Resolve in-flight request -> user's distinct draft remains preserved
  resolveInFlight();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(chatInput.value, 'Unsent user draft typed while waiting');
});

test('PR #74: live-sending UX clears #chat-input immediately, disables #chat-send-btn, renders live user bubble + .tp-chat-thinking instead of empty prompt, and restores question on 401', async () => {
  const stylesCss = fs.readFileSync(path.join(REPO_ROOT, 'static', 'styles.css'), 'utf8');
  assert.match(stylesCss, /\.tp-chat-thinking\{/);
  assert.match(stylesCss, /\.tp-thinking-dots\{/);
  assert.match(stylesCss, /#chat-send-btn:disabled\{/);

  const ep = buildMultiSourceEpisode();
  let resolveChatPost = null;
  let return401 = false;

  const r = createChatRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep] });
    if (url === '/api/episodes/ep-410/chat') {
      return jsonReply(200, {
        episode_id: 'ep-410',
        history_complete: true,
        completed_turns: [],
        open_attempts: [],
        attempts: [],
        events_by_attempt: {},
      });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      return new Promise((resolve) => {
        resolveChatPost = () => {
          if (return401) {
            resolve(jsonReply(401, { detail: 'Session expired' }));
            return;
          }
          resolve(jsonReply(200, {
            status: 'validated',
            turn_id: 'turn-live-1',
            answer: 'Grounded answer after live search [1].',
            citations: [
              {
                article_id: 'art-cf-edge',
                version_id: 'a'.repeat(64),
                passage_id: `${'a'.repeat(64)}:b1:0:64`,
                title: 'Zero-RTT Edge Routing Architecture',
                publisher: 'Cloudflare Blog',
                source_url: 'https://blog.cloudflare.com/zero-rtt-edge-routing',
              },
            ],
          }));
        };
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setImmediate(resolve));

  const chatInput = r.elements.get('chat-input');
  const sendBtn = r.elements.get('chat-send-btn');
  const stopBtn = r.elements.get('chat-stop-btn');
  const chatMessages = r.elements.get('chat-messages');

  // Before send: empty-state prompt visible, send enabled
  assert.match(collectText(chatMessages), /Ask a grounded question about ep-410 saved articles\./);
  assert.equal(sendBtn.disabled, false);

  // Click a starter chip -> immediately clears #chat-input, disables #chat-send-btn, hides empty prompt, shows user bubble + thinking bubble
  const starterBtns = findNodes(
    r.elements.get('chat-starter-chips'),
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-starter-chip')
  );
  const chipQuestion = starterBtns[0].textContent;
  starterBtns[0].click();

  assert.equal(chatInput.value, '', '#chat-input must clear immediately on send');
  assert.equal(sendBtn.disabled, true, '#chat-send-btn must be disabled while request is in flight');
  assert.equal(sendBtn.getAttribute('aria-busy'), 'true');
  assert.equal(stopBtn.classList.contains('hidden'), false, '#chat-stop-btn must be visible while in flight');
  assert.equal(r.elements.get('chat-status-banner').classList.contains('hidden'), true, 'Redundant info sending banner stays hidden');

  const inFlightText = collectText(chatMessages);
  assert.doesNotMatch(inFlightText, /Ask a grounded question about ep-410 saved articles\./);
  assert.ok(inFlightText.includes(chipQuestion), 'Live user question bubble must appear immediately');
  assert.match(inFlightText, /Searching saved sources\.\.\./);

  const thinkingNodes = findNodes(chatMessages, (n) => String(n.className || '').includes('tp-chat-thinking'));
  assert.equal(thinkingNodes.length, 1);
  assert.equal(thinkingNodes[0].getAttribute('role'), 'status');
  const dotNodes = findNodes(
    thinkingNodes[0],
    (n) => String(n.className || '').split(/\s+/).includes('tp-thinking-dot')
  );
  assert.equal(dotNodes.length, 3);

  // Resolve in-flight request -> thinking bubble replaced by grounded turn, send re-enabled
  resolveChatPost();
  await new Promise((resolve) => setImmediate(resolve));

  assert.equal(sendBtn.disabled, false);
  assert.equal(sendBtn.getAttribute('aria-busy'), 'false');
  assert.equal(stopBtn.classList.contains('hidden'), true);
  assert.equal(findNodes(chatMessages, (n) => String(n.className || '').includes('tp-chat-thinking')).length, 0);
  assert.match(collectText(chatMessages), /Grounded answer after live search/);
  assert.deepEqual(r.innerHtmlViolations, []);

  // Verify 401 session expiry restores cleared question back into #chat-input (TP40 contract)
  return401 = true;
  chatInput.value = 'Preserve me across 401';
  r.context.handleChatSubmit();
  assert.equal(chatInput.value, '', 'Cleared immediately while in flight');
  resolveChatPost();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(chatInput.value, 'Preserve me across 401', 'Restored into #chat-input on 401');
});

test('PR #74 polish: Markdown headings (#..####), quoted italic *"..."*, chip disabled + data-sending, Send<->Stop swap & stopChatRequest reset, and scrollIntoView({ block: "start" })', async () => {
  const html = fs.readFileSync(path.join(REPO_ROOT, 'static', 'index.html'), 'utf8');
  const stylesCss = fs.readFileSync(path.join(REPO_ROOT, 'static', 'styles.css'), 'utf8');

  // Verify #chat-stop-btn sits inside <form id="chat-form"> next to #chat-send-btn, and single crisp focus-within ring
  assert.match(html, /<form id="chat-form"[\s\S]*?id="chat-send-btn"[\s\S]*?id="chat-stop-btn"[\s\S]*?<\/form>/);
  assert.match(stylesCss, /\.tp-md-h\{/);
  assert.match(stylesCss, /#chat-messages \.me-2\.tp-chat-thinking/);
  assert.match(stylesCss, /\.bc-p-inp:focus-within\{[^}]*outline:none/);

  const ep = buildMultiSourceEpisode();
  let resolvePost = null;

  const r = createChatRuntime(async (url, options = {}) => {
    if (url === '/api/episodes') return jsonReply(200, { episodes: [ep] });
    if (url === '/api/episodes/ep-410/chat') {
      return jsonReply(200, {
        episode_id: 'ep-410',
        history_complete: true,
        completed_turns: [
          {
            turn_id: 'turn-seed',
            attempt_id: 'att-seed',
            episode_id: 'ep-410',
            question: 'Initial overview?',
            answer: 'Overview complete.',
            citations: [],
            follow_up_questions: ['How does coalescing affect p99?'],
          },
        ],
        open_attempts: [],
        attempts: [{ attempt_id: 'att-seed', episode_id: 'ep-410', question: 'Initial overview?', state: 'complete' }],
        events_by_attempt: {},
      });
    }
    if (url === '/api/chat' && options.method === 'POST') {
      return new Promise((resolve) => {
        resolvePost = () => resolve(jsonReply(200, {
          status: 'validated',
          turn_id: 'turn-polished-2',
          attempt_id: 'turn-polished-2',
          answer: [
            'Intro paragraph before heading.',
            '### 1. Strategic Architecture [1]',
            'The paper frames this as *"An agent-run software company"* operating at edge scale.',
          ].join('\n'),
          citations: [
            {
              article_id: 'art-cf-edge',
              version_id: 'a'.repeat(64),
              passage_id: `${'a'.repeat(64)}:b1:0:64`,
              title: 'Zero-RTT Edge Routing Architecture',
              publisher: 'Cloudflare Blog',
              source_url: 'https://blog.cloudflare.com/zero-rtt-edge-routing',
            },
          ],
          follow_up_questions: ['What happens on fallback?'],
        }));
      });
    }
    return jsonReply(404, {});
  });

  r.context.TechPulse.chat.initChat();
  await r.context.loadEpisodesFromBackend();
  await new Promise((resolve) => setImmediate(resolve));

  const sendBtn = r.elements.get('chat-send-btn');
  const stopBtn = r.elements.get('chat-stop-btn');
  const chatMessages = r.elements.get('chat-messages');
  chatMessages.scrollHeight = 640;

  const starterBtns = findNodes(
    r.elements.get('chat-starter-chips'),
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-starter-chip')
  );
  const initialFollowUps = findNodes(
    chatMessages,
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-followup-chip')
  );
  assert.equal(starterBtns[0].disabled, false);
  assert.equal(initialFollowUps[0].disabled, false);

  // 1. Click starterBtns[0] -> Send hides in-place, Stop appears, chips disable + active chip marked data-sending="true"
  starterBtns[0].click();

  assert.equal(sendBtn.classList.contains('hidden'), true, '#chat-send-btn hides in-place while in flight');
  assert.equal(sendBtn.disabled, true);
  assert.equal(stopBtn.classList.contains('hidden'), false, '#chat-stop-btn swaps in while in flight');
  assert.equal(chatMessages.scrollTop, 640, 'In-flight render scrolls #chat-messages to bottom');

  assert.equal(starterBtns[0].disabled, true);
  assert.equal(starterBtns[0].getAttribute('aria-disabled'), 'true');
  assert.equal(starterBtns[0].getAttribute('data-sending'), 'true');
  assert.equal(starterBtns[1].disabled, true);
  assert.equal(starterBtns[1].getAttribute('data-sending'), null);

  const inFlightFollowUps = findNodes(
    chatMessages,
    (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-followup-chip')
  );
  assert.equal(inFlightFollowUps[0].disabled, true);
  assert.equal(inFlightFollowUps[0].getAttribute('aria-disabled'), 'true');

  // 2. Test stopChatRequest() -> clears .tp-chat-thinking, restores Send, hides Stop, and re-enables chips
  r.context.TechPulse.chat.stopChatRequest();
  assert.equal(findNodes(chatMessages, (n) => String(n.className || '').includes('tp-chat-thinking')).length, 0);
  assert.equal(sendBtn.classList.contains('hidden'), false);
  assert.equal(sendBtn.disabled, false);
  assert.equal(stopBtn.classList.contains('hidden'), true);
  assert.equal(starterBtns[0].disabled, false);
  assert.equal(starterBtns[0].getAttribute('aria-disabled'), 'false');
  assert.equal(starterBtns[0].getAttribute('data-sending'), null);

  // 3. Start a second request and let it complete -> verifies headings, *"..."* italics, and scrollIntoView({ block: 'start' })
  r.scrollIntoViewCalls.length = 0;
  starterBtns[1].click();
  assert.equal(starterBtns[1].getAttribute('data-sending'), 'true');
  resolvePost();
  await new Promise((resolve) => setImmediate(resolve));

  // Smart scroll scrolled the start of the newly completed turn into view
  assert.equal(r.scrollIntoViewCalls.length, 1);
  assert.equal(r.scrollIntoViewCalls[0].opts.block, 'start');
  assert.equal(r.scrollIntoViewCalls[0].opts.behavior, 'smooth');
  assert.equal(r.scrollIntoViewCalls[0].node.getAttribute('data-attempt-id'), 'turn-polished-2');

  // Heading ### 1. Strategic Architecture [1] rendered as <h4> separate from paragraphs, with inline [1] badge inside!
  const headings = findNodes(chatMessages, (n) => n.tagName === 'H4' && String(n.className || '').includes('tp-md-h'));
  assert.equal(headings.length, 1);
  assert.match(collectText(headings[0]), /1\. Strategic Architecture/);
  const headingBadges = findNodes(headings[0], (n) => n.tagName === 'BUTTON' && String(n.className || '').includes('tp-inline-citation'));
  assert.equal(headingBadges.length, 1);

  // Paragraphs stayed separate from heading (no glued "### 1. Strategic Architecture" inside <p>)
  const paragraphs = findNodes(chatMessages, (n) => n.tagName === 'P' && String(n.className || '').includes('tp-md-p'));
  assert.ok(paragraphs.every((p) => !collectText(p).includes('###')));

  // Quoted italic *"An agent-run software company"* rendered as <em> with zero raw '*' characters
  const emNodes = findNodes(chatMessages, (n) => n.tagName === 'EM');
  assert.equal(emNodes.length, 1);
  assert.equal(emNodes[0].textContent, '"An agent-run software company"');
  assert.doesNotMatch(collectText(r.scrollIntoViewCalls[0].node), /\*/);
  assert.deepEqual(r.innerHtmlViolations, []);
});
