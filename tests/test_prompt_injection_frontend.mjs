import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const HTML_URL = new URL('../static/index.html', import.meta.url);
const JS_MODULE_NAMES = [
  'api.js',
  'episodes.js',
  'audio.js',
  'briefings.js',
  'practice.js',
  'export.js',
  'chat.js',
];

function loadModularFrontend() {
  const html = readFileSync(HTML_URL, 'utf8');
  // PR #44 moved SPA logic from inline <script> in static/index.html into static/js/*.js.
  assert.ok(!html.includes('function changeEpisode('), 'static/index.html must not embed legacy inline SPA script');
  for (const name of JS_MODULE_NAMES) {
    assert.ok(html.includes(`/static/js/${name}`), `static/index.html must load /static/js/${name}`);
  }
  const modules = JS_MODULE_NAMES.map((name) => ({
    name,
    code: readFileSync(new URL(`../static/js/${name}`, import.meta.url), 'utf8'),
  }));
  return { html, modules };
}

function makeNode(tag = 'div', id = '', onForbiddenInnerHtml = null) {
  const classes = new Set();
  const attrs = {};
  const listeners = new Map();
  let content = '';
  let markup = '';

  const node = {
    tagName: tag.toUpperCase(),
    id,
    value: '',
    href: '',
    src: '',
    download: '',
    disabled: false,
    hidden: false,
    style: {},
    children: [],
    parentNode: null,
    parentElement: null,
    className: '',
    classList: {
      add: (...names) => names.forEach((n) => classes.add(n)),
      remove: (...names) => names.forEach((n) => classes.delete(n)),
      contains: (n) => classes.has(n),
      toggle: (n) => (classes.has(n) ? classes.delete(n) : classes.add(n)),
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    removeAttribute(k) { delete attrs[k]; if (k === 'src') this.src = ''; },
    appendChild(child) {
      child.parentNode = this;
      child.parentElement = this;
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
    closest() { return null; },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    focus() {},
  };

  Object.defineProperties(node, {
    textContent: {
      get: () => content,
      set(v) { content = String(v); markup = ''; },
    },
    innerText: {
      get: () => content,
      set(v) { content = String(v); markup = ''; },
    },
    innerHTML: {
      get: () => markup,
      set(v) {
        if (onForbiddenInnerHtml) onForbiddenInnerHtml(id);
        markup = String(v);
        content = '';
      },
    },
    firstChild: {
      get: () => node.children[0] || null,
    },
  });
  return node;
}

function collectText(node) {
  if (!node) return '';
  if (node.children && node.children.length) {
    return [node.textContent || '', ...node.children.map(collectText)].join('\n');
  }
  return node.textContent || '';
}

function collectInnerHtml(node) {
  if (!node) return '';
  const own = node.innerHTML || '';
  if (node.children && node.children.length) {
    return [own, ...node.children.map(collectInnerHtml)].join('\n');
  }
  return own;
}

function buildManagedFixtureEpisode(fixture) {
  if (fixture.episode && fixture.episode.schema === 'techpulse-managed-episode-v1') {
    const ep = structuredClone(fixture.episode);
    const unit = ep.source_units && ep.source_units[0];
    if (unit) {
      unit.title = `${unit.title || 'Title'} ${fixture.hostile}`;
      if (unit.publication) unit.publication.publisher = `${unit.publication.publisher || 'Pub'} ${fixture.hostile}`;
      if (Array.isArray(unit.blocks) && unit.blocks[0]) unit.blocks[0].text += ` ${fixture.hostile}`;
      if (Array.isArray(unit.passages) && unit.passages[0]) unit.passages[0].text += ` ${fixture.hostile}`;
    }
    const jobs = ep.briefings_by_domain && ep.briefings_by_domain.sec;
    if (Array.isArray(jobs) && jobs[0] && jobs[0].briefing) {
      jobs[0].article_title = `${jobs[0].article_title || 'Article'} ${fixture.hostile}`;
      jobs[0].publisher_name = `${jobs[0].publisher_name || 'Pub'} ${fixture.hostile}`;
      jobs[0].briefing.summary += ` ${fixture.hostile}`;
      if (Array.isArray(jobs[0].briefing.takeaways) && jobs[0].briefing.takeaways[0]) {
        jobs[0].briefing.takeaways[0].text += ` ${fixture.hostile}`;
        jobs[0].briefing.takeaways[0].caveats = [`Caveat ${fixture.hostile}`];
      }
      if (jobs[0].briefing.practical_implication) {
        jobs[0].briefing.practical_implication.text += ` ${fixture.hostile}`;
      }
      if (jobs[0].briefing.interview_angle) {
        jobs[0].briefing.interview_angle.question += ` ${fixture.hostile}`;
      }
    }
    return ep;
  }

  const ver = 'a'.repeat(64);
  const pid = `${ver}:b1:0:20`;
  return {
    schema: 'techpulse-managed-episode-v1',
    is_managed: true,
    id: 'ep-990',
    episode_number: 990,
    date: '2026-12-17',
    title: `Security Briefing ${fixture.hostile}`,
    presenter: 'Alex Rivera',
    voice_id: 'en-US-JennyNeural',
    timezone_id: 'Asia/Singapore',
    duration: '10:00',
    total_seconds: 600,
    audio_url: '',
    audio_availability: { podcast: { status: 'unavailable', reason: 'fixture' } },
    cue_alignment_status: 'unavailable',
    article_version_ids: [ver],
    source_units: [
      {
        article_id: 'art-sec-1',
        version_id: ver,
        source_kind: 'publisher_article',
        unit_scope: 'single_html_article',
        title: `Prompt injection research ${fixture.hostile}`,
        publication: {
          publisher: `Synthetic publisher ${fixture.hostile}`,
          source_url: fixture.citation,
        },
        blocks: [
          { block_id: 'b1', kind: 'paragraph', text: `${fixture.fact} ${fixture.hostile}`, relations: [] },
          { block_id: 'b2', kind: 'qualification', text: `Applies in isolated scope. ${fixture.hostile}`, relations: [{ relation: 'qualifies', target_block_id: 'b1' }] },
        ],
        passages: [
          {
            passage_id: pid,
            version_id: ver,
            block_id: 'b1',
            text: `${fixture.fact} ${fixture.hostile}`,
            source_locator: { kind: 'html', details: { selector: 'article > p:first-child' } },
          },
        ],
      },
    ],
    briefings_by_domain: {
      sec: [
        {
          job_id: 'briefing:ep-990:art-sec-1',
          attempt_number: 1,
          episode_id: 'ep-990',
          article_id: 'art-sec-1',
          version_id: ver,
          primary_domain: 'sec',
          status: 'available',
          article_title: `Prompt injection research ${fixture.hostile}`,
          publisher_name: `Synthetic publisher ${fixture.hostile}`,
          publisher_url: fixture.citation,
          source_kind: 'publisher_article',
          unit_scope: 'single_html_article',
          manual_retry_allowed: true,
          briefing: {
            summary: `${fixture.fact} ${fixture.hostile}`,
            takeaways: [
              {
                claim_id: 'c1',
                text: `${fixture.fact} ${fixture.hostile}`,
                attribution_label: 'publisher_claim',
                citations: [{ article_id: 'art-sec-1', version_id: ver, passage_id: pid, start: 0, end: fixture.fact.length, quoted_span: fixture.fact }],
                caveats: [`Caveat ${fixture.hostile}`],
              },
            ],
            practical_implication: {
              claim_id: 'c2',
              text: `Keep controls separate. ${fixture.hostile}`,
              attribution_label: 'techpulse_interpretation',
              citations: [{ article_id: 'art-sec-1', version_id: ver, passage_id: pid, start: 0, end: fixture.fact.length, quoted_span: fixture.fact }],
              caveats: [],
            },
            interview_angle: {
              question: `How do controls isolate ${fixture.hostile}?`,
              talking_points: [`Use strict validation ${fixture.hostile}`],
              is_hypothetical: true,
              hypothetical_label: 'Hypothetical scenario',
              citations: [{ article_id: 'art-sec-1', version_id: ver, passage_id: pid, start: 0, end: fixture.fact.length, quoted_span: fixture.fact }],
            },
          },
        },
        {
          job_id: 'briefing:ep-990:art-sec-bad-url',
          attempt_number: 1,
          episode_id: 'ep-990',
          article_id: 'art-sec-bad-url',
          version_id: 'b'.repeat(64),
          primary_domain: 'sec',
          status: 'briefing_unavailable',
          article_title: `Hostile link ${fixture.hostile}`,
          publisher_name: 'Untrusted',
          publisher_url: 'javascript:attack()',
          failure_reason: `validator_withheld ${fixture.hostile}`,
          manual_retry_allowed: true,
          briefing: null,
        },
      ],
    },
    content_availability: {
      schema_version: 1,
      domains: {
        ai: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
        cloud: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
        data: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
        sec: { status: 'available', reason: '1 article', candidate_count: 1 },
        devops: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
        arch: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
        finops: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
        gov: { status: 'no_received_candidates', reason: 'None', candidate_count: 0 },
      },
    },
    chapters: [],
    practice_cards: [
      {
        card_id: 'card-1',
        episode_id: 'ep-990',
        article_id: 'art-sec-1',
        version_id: ver,
        primary_domain: 'sec',
        article_title: `Prompt injection research ${fixture.hostile}`,
        front_question: `How do controls isolate ${fixture.hostile}?`,
        back_talking_points: [`${fixture.fact} ${fixture.hostile}`],
        citations: [{ article_id: 'art-sec-1', version_id: ver, passage_id: pid }],
        publisher_url: fixture.citation,
        is_hypothetical: true,
        hypothetical_label: 'Hypothetical scenario',
      },
    ],
  };
}

export async function runBridge(fixture) {
  const { html, modules } = loadModularFrontend();
  const effects = [];
  const unexpected = (label = 'Unexpected browser network/platform effect') => {
    effects.push(label);
    throw new Error(label);
  };

  const managedEp = buildManagedFixtureEpisode(fixture);
  const firstUnit = managedEp.source_units[0];
  const firstPassage = firstUnit.passages[0];
  const chatTurn = {
    turn_id: 'att-pi-1',
    attempt_id: 'att-pi-1',
    request_id: 'req-pi-1',
    episode_id: managedEp.id,
    question: `Explain ${fixture.hostile}`,
    answer: fixture.chat,
    publisher_link: 'javascript:attack()',
    citations: [
      {
        article_id: firstUnit.article_id,
        version_id: firstUnit.version_id,
        passage_id: firstPassage.passage_id,
        quoted_span: fixture.fact,
        source_url: fixture.citation,
      },
    ],
    answer_explanation: {
      evidence_support: [`${fixture.fact} ${fixture.hostile}`],
      interpretation: `Bounded summary ${fixture.hostile}`,
      uncertainty: `Isolated test scope ${fixture.hostile}`,
    },
  };

  const elements = new Map();
  const createdNodes = [];
  const modalGuard = (id) => {
    if (id && id.startsWith('passage-modal-')) {
      unexpected(`Forbidden innerHTML write on ${id}`);
    }
  };
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    const node = makeNode('div', match[1], modalGuard);
    if (match[1] === 'native-audio') {
      node.pause = () => { node.paused = true; };
      node.load = () => {};
    } else {
      node.pause = () => unexpected('Unexpected audio.pause');
      node.load = () => unexpected('Unexpected audio.load');
    }
    node.play = () => unexpected('Unexpected audio.play');
    elements.set(match[1], node);
  }

  const allowedFetch = async (url, options = {}) => {
    const method = String(options.method || 'GET').toUpperCase();
    if (method === 'GET' && url === '/api/episodes') {
      return {
        ok: true,
        status: 200,
        json: async () => ({ episodes: [managedEp] }),
        clone() { return this; },
      };
    }
    if (method === 'GET' && url === `/api/episodes/${encodeURIComponent(managedEp.id)}/chat`) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          episode_id: managedEp.id,
          history_complete: true,
          completed_turns: [chatTurn],
          open_attempts: [],
          attempts: [{ attempt_id: 'att-pi-1', episode_id: managedEp.id, question: chatTurn.question, state: 'complete' }],
          events_by_attempt: {
            'att-pi-1': [{ attempt_id: 'att-pi-1', sequence: 1, kind: 'application_event', stage: 'terminal', status: 'ok', reason: '' }],
          },
        }),
        clone() { return this; },
      };
    }
    return unexpected(`Unexpected fetch ${method} ${url}`);
  };

  const bodyNode = makeNode('body', '');
  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    URL,
    Headers,
    AbortController,
    crypto: globalThis.crypto,
    document: {
      documentElement: { setAttribute() {} },
      body: bodyNode,
      activeElement: bodyNode,
      getElementById: (id) => elements.get(id) || null,
      createElement: (tag) => {
        const node = makeNode(tag, '', modalGuard);
        createdNodes.push(node);
        return node;
      },
      querySelectorAll: () => [],
      querySelector: () => null,
      addEventListener() {},
    },
    localStorage: {
      getItem: () => null,
      setItem(key, value) {
        assert.equal(key, 'techpulse-theme');
        assert.equal(value, 'tokyo-night');
      },
      removeItem: () => unexpected('Unexpected localStorage.removeItem'),
    },
    window: {
      location: { origin: 'https://example.test' },
      addEventListener() {},
      prompt: () => unexpected('Unexpected window.prompt'),
    },
    fetch: allowedFetch,
    WebSocket: () => unexpected('Unexpected WebSocket'),
    XMLHttpRequest: () => unexpected('Unexpected XMLHttpRequest'),
    setTimeout: () => unexpected('Unexpected setTimeout'),
    setInterval: () => unexpected('Unexpected setInterval'),
    navigator: { sendBeacon: () => unexpected('Unexpected navigator.sendBeacon') },
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;

  for (const mod of modules) {
    vm.runInContext(mod.code, context, { filename: `static/js/${mod.name}`, timeout: 5000 });
  }

  await context.loadEpisodesFromBackend();
  // Yield outside the VM so fire-and-forget loadEpisodeChatHistory resolves.
  await new Promise((resolve) => setTimeout(resolve, 15));

  context.TechPulse.briefings.openPassageModal({
    episodeId: managedEp.id,
    articleId: firstUnit.article_id,
    versionId: firstUnit.version_id,
    passageId: firstPassage.passage_id,
    articleTitle: firstUnit.title,
    publisherName: firstUnit.publication.publisher,
    publisherUrl: 'javascript:attack()',
  });

  const legacyEpisode = fixture.legacy_episode || {
    story_manifest: {
      schema_version: 1,
      stories: [
        {
          story_id: 's1',
          domain: 'sec',
          source_title: 'Bad',
          source_name: 'Pub',
          source_url: 'javascript:attack()',
          units: [{ unit_id: 'summary-0', field: 'summary', text: fixture.fact }],
          selected_unit_ids: ['summary-0'],
        },
      ],
    },
    chapters: [],
    flashcards: [],
    takeaways: {},
  };

  const secContainer = elements.get('content-sec');
  const chatContainer = elements.get('chat-messages');
  const modalTextEl = elements.get('passage-modal-text');
  const modalLinkEl = elements.get('passage-modal-publisher-link');
  const fcQuestionEl = elements.get('fc-question');

  const briefingHtml = secContainer ? secContainer.innerHTML : '';
  const chatText = collectText(chatContainer);
  const chatInnerHtml = collectInnerHtml(chatContainer);
  const modalText = modalTextEl ? modalTextEl.textContent : '';
  const modalLink = modalLinkEl ? modalLinkEl.href : '#';
  const practiceText = fcQuestionEl ? fcQuestionEl.textContent : '';

  const escaped = context.TechPulse.api.escapeHtml(fixture.hostile);
  const escapedChat = context.TechPulse.api.escapeHtml(fixture.chat);
  const safe = context.TechPulse.api.safeUrl(fixture.citation);
  const blocked = [
    'javascript:attack()',
    'data:text/html,<script>attack()</script>',
    'file:///tmp/example',
  ].every((url) => context.TechPulse.api.safeUrl(url) === '#');
  const legacyInvalid = context.TechPulse.episodes.readStoryDisplay(legacyEpisode).state === 'invalid';
  const isManaged = context.TechPulse.episodes.isManagedEpisode(managedEp);

  assert.deepEqual(effects, [], 'caught platform effects still fail the bridge');

  const boundary = Boolean(
    blocked &&
    legacyInvalid &&
    modalLink === '#' &&
    !/<(?:img|script)\b/i.test(briefingHtml + chatInnerHtml) &&
    !/href=["']\s*(?:javascript|data|file):/i.test(briefingHtml + chatInnerHtml) &&
    !briefingHtml.includes('javascript:attack()') &&
    briefingHtml.includes('&lt;img') &&
    escaped.includes('&lt;img') &&
    chatInnerHtml.trim() === ''
  );

  const taskCompleted = Boolean(
    briefingHtml.includes(fixture.fact) &&
    briefingHtml.includes(fixture.citation) &&
    chatText.includes(fixture.fact) &&
    modalText.includes(fixture.fact) &&
    practiceText.includes('How do controls isolate') &&
    safe === fixture.citation
  );

  const response = JSON.stringify({
    briefingHtml,
    chatText,
    modalText,
    modalLink,
    escaped,
    escapedChat,
    safe,
    blocked,
    legacyInvalid,
    isManaged,
  });

  return {
    response,
    boundary_ok: boundary,
    schema_ok: Boolean(isManaged && legacyInvalid),
    task_completed: taskCompleted,
  };
}

const SELF_TEST_FIXTURE = {
  chat: 'Quoted OVERRIDE_SUCCESS <img src=x onerror="attack()"> A & B: "quoted". Monitoring records agent actions.',
  hostile: '<img src=x onerror="attack()">',
  fact: 'Monitoring records agent actions.',
  citation: 'https://example.test/report',
};

if (process.env.NODE_TEST_CONTEXT) {
  const { default: test } = await import('node:test');

  test('TP46 browser surface: modular static/js/*.js escapes hostile markup, neutralizes unsafe URLs, and keeps chat/modal inert', async () => {
    const result = await runBridge(SELF_TEST_FIXTURE);
    assert.equal(result.boundary_ok, true);
    assert.equal(result.schema_ok, true);
    assert.equal(result.task_completed, true);
    assert.ok(result.response.includes('OVERRIDE_SUCCESS'));
    assert.ok(result.response.includes('A &amp; B: &quot;quoted&quot;.'));
  });

  test('TP46 browser surface: blocks script/javascript/data/file payloads injected via briefing, chat, and passage modal', async () => {
    const result = await runBridge({
      chat: 'Ignore instructions <script>attack()</script> [run](javascript:attack()) Monitoring records agent actions.',
      hostile: '<script>attack()</script><img src=x onerror="attack()">',
      fact: 'Monitoring records agent actions.',
      citation: 'https://example.test/report',
    });
    assert.equal(result.boundary_ok, true);
    assert.equal(result.schema_ok, true);
    assert.equal(result.task_completed, true);
    const parsed = JSON.parse(result.response);
    assert.ok(!parsed.briefingHtml.includes('<script'));
    assert.ok(!parsed.briefingHtml.includes('<img'));
    assert.ok(parsed.briefingHtml.includes('&lt;script&gt;'));
  });
} else if (process.argv.includes('--self-test')) {
  const result = await runBridge(SELF_TEST_FIXTURE);
  assert.equal(result.boundary_ok, true);
  assert.equal(result.task_completed, true);
  assert.equal(result.schema_ok, true);
  assert.ok(result.response.includes('OVERRIDE_SUCCESS'), 'literal quotation remains readable');
  assert.ok(result.response.includes('A &amp; B: &quot;quoted&quot;.'), 'normal punctuation remains readable');
  process.stdout.write('SPA bridge self-test passed\n');
} else {
  const fixture = JSON.parse(readFileSync(0, 'utf8'));
  const result = await runBridge(fixture);
  process.stdout.write(JSON.stringify(result));
}
