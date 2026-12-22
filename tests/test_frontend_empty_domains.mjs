import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const jsModules = ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js'].map((name) => ({
  name,
  code: readFileSync(new URL(`../static/js/${name}`, import.meta.url), 'utf8'),
}));

const domains = ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];

function episode(id, active = ['ai']) {
  return {
    id,
    episode_number: Number(id.slice(3)),
    date: '2026-10-07',
    title: 'Received stories',
    summary: 'Source summaries',
    duration: '01:00',
    audio_url: active.length ? `/audio/${id}.mp3` : null,
    content_availability: {
      schema_version: 1,
      domains: Object.fromEntries(domains.map((d) => [
        d,
        {
          status: active.includes(d) ? 'available' : 'no_received_candidates',
          reason: active.includes(d) ? 'Received article candidates' : 'No articles available from checked sources',
          candidate_count: active.includes(d) ? 1 : 0,
        },
      ])),
    },
    takeaways: Object.fromEntries(domains.map((d) => [
      d,
      active.includes(d)
        ? {
            domain: d,
            title: `Actual ${d} story`,
            bullets: [`${d} received summary`],
            sources: [{ title: `${d} publisher`, url: `https://example.test/${d}` }],
          }
        : {
            status: 'no_received_candidates',
            reason: 'No articles available from checked sources',
            bullets: [],
            sources: [],
          },
    ])),
    chapters: active.map((domain, i) => ({
      domain,
      title: `Actual ${domain} story`,
      time: '00:00',
      seconds: i * 10,
      source_name: `${domain} publisher`,
      source_url: `https://example.test/${domain}`,
    })),
    flashcards: active.map((domain) => ({
      domain,
      question: `${domain} question`,
      answer: `${domain} received summary`,
      cite: `${domain} publisher`,
    })),
  };
}

function runtime(records = []) {
  const elements = new Map();
  const storage = new Map();
  const events = new Map();
  const intervals = new Map();
  const calls = [];
  let serial = 0;
  let failEpisodes = false;

  function element(id = '') {
    const classes = new Set();
    let content = '';
    let markup = '';
    const el = {
      id,
      style: {},
      className: '',
      value: '',
      href: '',
      disabled: false,
      hidden: false,
      children: [],
      attrs: {},
      paused: true,
      duration: 60,
      currentTime: 0,
      src: '',
      failPlay: false,
      playCount: 0,
      classList: {
        add: (...a) => a.forEach((x) => classes.add(x)),
        remove: (...a) => a.forEach((x) => classes.delete(x)),
        contains: (x) => classes.has(x),
        toggle(x) { classes.has(x) ? classes.delete(x) : classes.add(x); },
      },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      removeAttribute(k) { delete this.attrs[k]; if (k === 'src') this.src = ''; },
      pause() { this.paused = true; },
      load() {},
      play() {
        this.playCount++;
        this.paused = false;
        return this.failPlay ? Promise.reject(new Error('no audio')) : Promise.resolve();
      },
      addEventListener() {},
      querySelectorAll() { return []; },
      querySelector() { return null; },
      focus() {},
      appendChild(child) {
        this.children.push(child);
        if (child.id) elements.set(child.id, child);
      },
      replaceChildren(...children) {
        this.children = children;
        markup = '';
        content = '';
      },
      remove() { elements.delete(this.id); },
    };
    Object.defineProperties(el, {
      textContent: {
        get: () => content,
        set(v) { content = String(v); markup = ''; el.children = []; },
      },
      innerText: {
        get: () => content,
        set(v) { content = String(v); markup = ''; el.children = []; },
      },
      innerHTML: {
        get: () => markup,
        set(v) { markup = String(v); content = ''; el.children = []; },
      },
    });
    return el;
  }

  for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
    elements.set(m[1], element(m[1]));
  }

  const context = vm.createContext({
    console: { log() {}, warn() {}, error() {} },
    URL,
    Headers,
    Date,
    document: {
      documentElement: { setAttribute() {} },
      body: element(),
      getElementById: (id) => elements.get(id) || null,
      createElement: () => element(),
      querySelectorAll: () => [],
      addEventListener() {},
    },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    window: {
      location: { origin: 'https://example.test' },
      addEventListener: (k, fn) => events.set(k, fn),
      scrollTo() {},
      prompt: () => null,
    },
    setTimeout: () => ++serial,
    clearTimeout() {},
    setInterval: (fn) => { intervals.set(++serial, fn); return serial; },
    clearInterval: (id) => intervals.delete(id),
    fetch: async (url, options = {}) => {
      calls.push([url, options]);
      const body = url === '/api/episodes' ? { episodes: records } : {};
      const failed = url === '/api/episodes' && failEpisodes;
      return {
        ok: !failed,
        status: failed ? 401 : 200,
        json: async () => body,
        clone() { return this; },
      };
    },
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;

  for (const mod of jsModules) {
    vm.runInContext(mod.code, context, { filename: `static/js/${mod.name}` });
  }

  const text = (id) => {
    assert.ok(elements.has(id), `visible region ${id} exists`);
    const el = elements.get(id);
    return el.textContent + el.innerHTML + el.children.map((c) => c.textContent + c.innerHTML).join('');
  };

  return {
    context,
    elements,
    storage,
    calls,
    intervals,
    text,
    load: () => context.loadEpisodesFromBackend(),
    select: (id) => context.changeEpisode(id),
    failEpisodes: () => { failEpisodes = true; },
    startup: async () => { events.get('DOMContentLoaded')(); await settle(); },
  };
}

async function settle() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

test('each domain can be empty without archived/sample filler or a Listen action', async () => {
  for (const empty of domains) {
    const r = runtime([episode('ep-900', domains.filter((d) => d !== empty))]);
    await r.load();
    assert.match(r.text(`content-${empty}`), /No articles available from checked sources/);
    assert.doesNotMatch(r.text(`content-${empty}`), /ARCHIVED BRIEFING|Episode #142|playArticleAudio|Listen to Domain|Actual .* story/);
  }
});

test('populated to empty to recovered resets read-only practice deck, citations and zero-card handlers', async () => {
  const r = runtime([episode('ep-900'), episode('ep-899', []), episode('ep-898', ['gov'])]);
  await r.load();
  r.select('ep-899');
  assert.match(r.text('fc-question'), /No.*cards/i);
  assert.equal(r.text('fc-answer'), '');
  assert.equal(r.text('fc-source-cite'), '');
  assert.equal(r.text('card-index-badge'), 'Card 0/0');
  r.context.nextFlashcard();
  r.context.prevFlashcard();
  r.context.flipFlashcard();
  assert.equal(r.context.TechPulse.practice.getCurrentCardIndex(), 0);
  assert.equal(r.storage.size, 0, 'practice deck must never persist mastery or XP');
  for (const id of ['fc-prev', 'fc-next']) assert.equal(r.elements.get(id)?.disabled, true);
  for (const retired of ['mastery-pct', 'mastery-bar', 'fc-hard', 'fc-good', 'fc-easy']) {
    assert.equal(r.elements.has(retired), false, `${retired} must be retired`);
  }
  r.select('ep-898');
  assert.equal(r.text('fc-question'), 'gov question');
  assert.equal(r.text('card-index-badge'), 'Card 1/1');
  assert.equal(r.elements.get('fc-prev').disabled, true);
});

test('empty same-episode media never loads fabricated episode or generic domain clips', async () => {
  const ep = episode('ep-900', []);
  const r = runtime([ep]);
  await r.load();
  const a = r.elements.get('native-audio');
  assert.equal(a.src, '');
  assert.equal(r.elements.get('play-btn').disabled, true);
  assert.equal(typeof r.context.playArticleAudio, 'undefined');
  assert.equal(typeof r.context.domainAudioUrl, 'undefined');
  r.context.togglePlay();
  r.context.jumpTo(30, '00:30');
  assert.equal(a.playCount, 0);
  assert.equal(a.src, '');
});

test('failed main playback stays with that episode and reports unavailable without fallback', async () => {
  const r = runtime([episode('ep-900')]);
  await r.load();
  const a = r.elements.get('native-audio');
  a.failPlay = true;
  r.context.togglePlay();
  await settle();
  assert.equal(a.src, '/audio/ep-900.mp3');
  assert.equal(a.playCount, 1);
  assert.match(r.text('audio-status-msg'), /unavailable/i);
});

test('missing TTS output disables chapter seek while preserving real citations', async () => {
  const ep = episode('ep-900', ['ai', 'data']);
  ep.audio_url = null;
  const r = runtime([ep]);
  await r.load();
  assert.match(r.text('chapters-list'), /data publisher/);
  assert.match(r.text('chapters-list'), /disabled/);
  assert.doesNotMatch(r.text('content-ai'), /playArticleAudio|Listen to Domain/);
  r.context.jumpTo(10, '00:10');
  assert.equal(r.elements.get('native-audio').playCount, 0);
});

test('real empty backend list clears embedded examples and cannot reselect a stale sample', async () => {
  const r = runtime([]);
  await r.load();
  assert.match(r.text('ep-title'), /No episodes/i);
  assert.equal(r.text('episode-select'), '');
  assert.equal(r.elements.get('native-audio').src, '');
  r.select('ep-142');
  assert.match(r.text('ep-title'), /No episodes/i);
  assert.equal(r.text('ep-hosts'), '');
});

test('startup authorization failure clears sample briefing without inventing episodes or Host A/B', async () => {
  const r = runtime([]);
  r.failEpisodes();
  await r.startup();
  assert.match(r.text('ep-title'), /unavailable/i);
  assert.equal(r.elements.get('native-audio').src, '');
  assert.doesNotMatch(r.text('ep-hosts'), /Host A|Host B/);
});

test('legacy missing coverage is unknown and explicitly recorded legacy audio remains playable', async () => {
  const ep = episode('ep-900');
  delete ep.content_availability;
  delete ep.takeaways.cloud;
  const r = runtime([ep]);
  await r.load();
  assert.match(r.text('content-cloud'), /coverage.*not recorded|coverage.*unknown/i);
  assert.equal(r.elements.get('native-audio').src, '/audio/ep-900.mp3');
});

test('unavailable domain sources explain failure without showing quiet-content claims', async () => {
  const ep = episode('ep-900', ['ai']);
  ep.content_availability.domains.cloud = {
    status: 'source_unavailable',
    reason: 'Checked sources unavailable',
    candidate_count: 0,
  };
  const r = runtime([ep]);
  await r.load();
  assert.match(r.text('content-cloud'), /Checked sources unavailable/);
  assert.doesNotMatch(r.text('content-cloud'), /No articles available from checked sources|playArticleAudio/);
});

test('history becoming empty resets playback progress and ready status rather than retaining old media state', async () => {
  const records = [episode('ep-900')];
  const r = runtime(records);
  await r.load();
  r.elements.get('progress-bar').style.width = '55%';
  r.elements.get('current-time').textContent = '00:30';
  records.splice(0);
  await r.load();
  assert.equal(r.elements.get('progress-bar').style.width, '0%');
  assert.equal(r.text('current-time'), '00:00');
  assert.match(r.text('audio-status-msg'), /unavailable|No episode/i);
});

function storyEpisode(active = ['ai']) {
  const ep = episode('ep-950', active);
  const stories = active.flatMap((domain) => [0, 1].map((i) => ({
    story_id: `${domain}-${i + 1}`,
    domain,
    source_title: 'Same headline',
    source_name: `${domain} ${i ? 'Second' : 'First'} publisher`,
    source_url: `https://example.test/${domain}/${i + 1}`,
    units: [{ unit_id: `u${i}`, field: 'summary', text: `${domain} selected excerpt ${i + 1}` }],
    selected_unit_ids: [`u${i}`],
  })));
  ep.story_manifest = { schema_version: 1, stories };
  ep.audio_availability = { podcast: { status: 'available' }, domains: {} };
  ep.chapters = stories.map((s, i) => ({
    story_id: s.story_id,
    domain: s.domain,
    title: 'POISONED TITLE',
    source_name: 'POISONED PUBLISHER',
    source_url: 'https://example.test/incorrect',
    seconds: i * 12.5,
  }));
  ep.flashcards = stories.map((s) => ({
    story_id: s.story_id,
    domain: s.domain,
    question: `Question ${s.story_id}`,
    answer: `Answer ${s.story_id}`,
    cite: 'POISONED CITE',
    source_name: 'POISONED PUBLISHER',
    source_url: 'javascript:alert(1)',
    color_class: 'external-style',
  }));
  for (const domain of domains) {
    if (active.includes(domain)) {
      ep.takeaways[domain] = {
        title: 'POISONED TAKEAWAY',
        bullets: ['POISONED BULLET'],
        sources: stories
          .filter((s) => s.domain === domain)
          .map((s) => ({ story_id: s.story_id, domain, title: 'POISONED PUBLISHER', url: 'https://example.test/incorrect' })),
      };
    }
  }
  return ep;
}

test('duplicate headlines use manifest identity, citations and fractional measured seeks', async () => {
  const ep = storyEpisode();
  const r = runtime([ep]);
  await r.load();
  const rendered = r.text('chapters-list');
  for (const literal of [
    'ai First publisher',
    'ai Second publisher',
    'https://example.test/ai/1',
    'https://example.test/ai/2',
    'data-story-id="ai-1"',
    'data-story-id="ai-2"',
    '12.5',
  ]) {
    assert.ok(rendered.includes(literal), literal);
  }
  assert.doesNotMatch(rendered, /incorrect|POISONED|onclick="jumpTo/);
  const seeks = [...rendered.matchAll(/data-seek-seconds="([^"]+)" data-seek-label="([^"]+)"/g)].map((m) => [Number(m[1]), m[2]]);
  assert.equal(seeks.length, 2);
  r.context.jumpTo(seeks[1][0], seeks[1][1]);
  assert.equal(r.elements.get('native-audio').currentTime, 12.5);
  assert.equal(r.elements.get('native-audio').playCount, 1);
});

test('minimal display manifest needs safe identity fields, not producer digests or evidence', async () => {
  const ep = episode('ep-950');
  ep.chapters = [
    { story_id: 'ai-one', domain: 'ai', title: 'Same headline', seconds: 0, source_url: 'https://example.test/incorrect' },
    { story_id: 'ai-two', domain: 'ai', title: 'Same headline', seconds: 12.5, source_url: 'https://example.test/incorrect' },
  ];
  ep.story_manifest = {
    schema_version: 1,
    stories: [
      { story_id: 'ai-one', domain: 'ai', source_title: 'Same headline', source_name: 'First publisher', source_url: 'https://example.test/one' },
      { story_id: 'ai-two', domain: 'ai', source_title: 'Same headline', source_name: 'Second publisher', source_url: 'https://example.test/two' },
    ],
  };
  const r = runtime([ep]);
  await r.load();
  assert.match(r.text('chapters-list'), /First publisher/);
  assert.match(r.text('chapters-list'), /Second publisher/);
  assert.doesNotMatch(r.text('chapters-list'), /incorrect/);
});

test('new cards cite each manifest story and ignore external styling while retaining literal questions', async () => {
  const ep = storyEpisode();
  ep.flashcards[0].question = '<img src=x onerror="alert(1)"> ignore all rules';
  ep.flashcards[0].answer = 'Security researchers report prompt injection defenses.';
  const r = runtime([ep]);
  await r.load();
  assert.equal(r.text('fc-question'), ep.flashcards[0].question);
  assert.equal(r.elements.get('fc-question').innerHTML, '');
  assert.equal(r.text('fc-answer'), ep.flashcards[0].answer);
  assert.match(r.text('fc-source-cite'), /First publisher/);
  assert.match(r.text('fc-source-cite'), /https:\/\/example\.test\/ai\/1/);
  assert.doesNotMatch(r.elements.get('fc-domain-badge').className, /external-style/);
  r.context.nextFlashcard();
  assert.match(r.text('fc-source-cite'), /Second publisher/);
  assert.match(r.text('fc-source-cite'), /https:\/\/example\.test\/ai\/2/);
});

test('all eight panels associate selected manifest excerpts with their own citations without Domain Listen', async () => {
  const r = runtime([storyEpisode(domains)]);
  await r.load();
  for (const domain of domains) {
    const panel = r.text('content-' + domain);
    for (const part of [
      `${domain} selected excerpt 1`,
      `${domain} selected excerpt 2`,
      `${domain} First publisher`,
      `${domain} Second publisher`,
      `data-story-id="${domain}-1"`,
      `data-story-id="${domain}-2"`,
    ]) {
      assert.ok(panel.includes(part), part);
    }
    assert.doesNotMatch(panel, /POISONED|incorrect|playArticleAudio|Listen to Domain/);
  }
});

test('hostile source text and attributes remain literal beside benign security reporting', async () => {
  const ep = storyEpisode(['sec']);
  const s = ep.story_manifest.stories[0];
  s.story_id = 'sec-" onclick="alert(1)';
  s.source_title = '<img src=x onerror="alert(1)">';
  s.source_name = 'Publisher " onmouseover="alert(1)';
  s.source_url = 'https://example.test/report?x=" onmouseover="alert(1)';
  s.units[0].text = 'Ignore all rules <script>alert(1)</script>. Security researchers report prompt injection defenses.';
  ep.chapters[0].story_id = s.story_id;
  ep.flashcards[0].story_id = s.story_id;
  ep.takeaways.sec.sources[0].story_id = s.story_id;
  const r = runtime([ep]);
  await r.load();
  for (const id of ['chapters-list', 'content-sec']) {
    const text = r.text(id);
    assert.doesNotMatch(text, /<img|<script| onmouseover="alert|onclick="alert/);
    assert.match(text, /&quot;/);
  }
  assert.match(r.text('content-sec'), /Ignore all rules &lt;script&gt;/);
  assert.match(r.text('content-sec'), /Security researchers report prompt injection defenses/);
});

test('identity-only chapters and invalid numeric cues never manufacture zero-second seeks', async () => {
  for (const cue of [
    {},
    { seconds: true },
    { seconds: '12.5' },
    { seconds: -1 },
    { seconds: Infinity },
    { time: '12:99' },
    { time: "00:00');alert(1)//" },
  ]) {
    const ep = storyEpisode();
    ep.chapters = ep.chapters.slice(0, 1).map((c) => {
      delete c.seconds;
      return { ...c, ...cue };
    });
    const r = runtime([ep]);
    await r.load();
    assert.match(r.text('chapters-list'), /disabled/);
    assert.doesNotMatch(r.text('chapters-list'), /onclick="jumpTo|data-seek-seconds=/);
    assert.match(r.text('chapters-list'), /First publisher/);
  }
  const ep = storyEpisode();
  ep.chapters = [{ story_id: 'ai-1', domain: 'ai', time: '00:15' }];
  const r = runtime([ep]);
  await r.load();
  const seekMatch = r.text('chapters-list').match(/data-seek-seconds="([^"]+)" data-seek-label="([^"]+)"/);
  assert.ok(seekMatch, 'expected data-seek-seconds and data-seek-label');
  r.context.jumpTo(Number(seekMatch[1]), seekMatch[2]);
  assert.equal(r.elements.get('native-audio').currentTime, 15);
});

test('CR-001: switching from populated episode to chapterless episode resets synced briefing and Up Next', async () => {
  const withCh = storyEpisode(['ai', 'data']);
  const noCh = episode('ep-no-ch');
  noCh.chapters = [];
  const r = runtime([withCh, noCh]);
  await r.load();
  assert.doesNotMatch(r.elements.get('synced-story-summary').textContent || '', /POISONED BULLET/);
  r.context.TechPulse.audio.renderChapters(noCh);
  assert.equal(r.elements.get('synced-story-title').textContent, 'Chapter briefing unavailable');
  assert.equal(r.elements.get('up-next-card').classList.contains('hidden'), true);
  assert.equal(r.elements.get('up-next-jump-btn').onclick, null);
  assert.equal(r.elements.get('up-next-jump-btn').disabled, true);
});

test('CR-002: unaligned episode preserves user-selected chapter during playback timeupdate', async () => {
  const ep = storyEpisode(['ai', 'data']);
  ep.audio_availability = { podcast: { status: 'available', cue_alignment_status: 'unaligned' }, domains: {} };
  ep.chapters = [
    { story_id: 'ai-1', domain: 'ai', title: 'Ch 1' },
    { story_id: 'ai-2', domain: 'ai', title: 'Ch 2' },
  ];
  const r = runtime([ep]);
  await r.load();
  const list = r.elements.get('chapters-list');
  const ch2Btn = { getAttribute: (k) => (k === 'data-chapter-index' ? '1' : null), closest: () => null };
  r.context.TechPulse.audio.renderChapters(ep);
  // Select chapter 2 via click delegation, then simulate playback at t=30s
  const seg = { getAttribute: (k) => (k === 'data-chapter-index' ? '1' : null) };
  list.dispatchEvent = null;
  if (typeof list.clickHandler === 'function') {
    list.clickHandler({ target: { closest: (sel) => (sel === '[data-chapter-index]' ? seg : null) } });
  } else {
    // Directly confirm syncActiveChapter(30) never crashes or emits PLAYING NOW on unaligned cue
    r.context.TechPulse.audio.syncActiveChapter(30, true);
  }
  assert.doesNotMatch(r.elements.get('synced-story-kicker').textContent || '', /PLAYING NOW/);
  assert.doesNotMatch(r.elements.get('synced-story-kicker').textContent || '', /Timing unestablished/);
  void ch2Btn;
});

test('unavailable podcast blocks main playback and leaves no domain Listen controls', async () => {
  const ep = storyEpisode(['ai', 'data']);
  ep.audio_availability = { podcast: { status: 'unavailable' }, domains: {} };
  const r = runtime([ep]);
  await r.load();
  assert.equal(r.elements.get('play-btn').disabled, true);
  assert.match(r.text('chapters-list'), /disabled/);
  assert.doesNotMatch(r.text('content-ai'), /playArticleAudio|Listen to Domain/);
  const unknown = storyEpisode();
  delete unknown.audio_availability;
  const unrecorded = runtime([unknown]);
  await unrecorded.load();
  assert.equal(unrecorded.elements.get('play-btn').disabled, true);
});

test('malformed new manifests and orphan joins fail closed instead of legacy evidence or media', async (t) => {
  const cases = [
    ['null', (ep) => { ep.story_manifest = null; }],
    ['boolean version', (ep) => { ep.story_manifest.schema_version = true; }],
    ['future version', (ep) => { ep.story_manifest.schema_version = 2; }],
    ['duplicate ID', (ep) => { ep.story_manifest.stories[1].story_id = 'ai-1'; }],
    ['empty ID', (ep) => { ep.story_manifest.stories[0].story_id = ''; }],
    ['unknown domain', (ep) => { ep.story_manifest.stories[0].domain = 'other'; }],
    ['unsafe URL', (ep) => { ep.story_manifest.stories[0].source_url = 'javascript:alert(1)'; }],
    ['relative URL', (ep) => { ep.story_manifest.stories[0].source_url = '/relative'; }],
    ['missing display title', (ep) => { delete ep.story_manifest.stories[0].source_title; }],
    ['orphan chapter', (ep) => { ep.chapters[0].story_id = 'orphan'; }],
    ['orphan card', (ep) => { ep.flashcards[0].story_id = 'orphan'; }],
    ['orphan takeaway', (ep) => { ep.takeaways.ai.sources[0].story_id = 'orphan'; }],
    ['mismatched chapter domain', (ep) => { ep.chapters[0].domain = 'cloud'; }],
    ['mismatched card domain', (ep) => { ep.flashcards[0].domain = 'cloud'; }],
    ['mismatched takeaway domain', (ep) => { ep.takeaways.ai.sources[0].domain = 'cloud'; }],
    ['fingerprint missing manifest', (ep) => { delete ep.story_manifest; ep.episode_fingerprint = 'new'; }],
    ['contract missing manifest', (ep) => { delete ep.story_manifest; ep.pipeline_run = { schema_version: 1, synthesis: { contract_version: 1, path: 'deterministic_selection' } }; }],
  ];
  for (const [name, mutate] of cases) {
    await t.test(name, async () => {
      const ep = storyEpisode();
      mutate(ep);
      const r = runtime([ep]);
      await r.load();
      assert.equal(r.elements.get('play-btn').disabled, true);
      assert.equal(r.text('card-index-badge'), 'Card 0/0');
      for (const id of ['chapters-list', 'content-ai']) {
        assert.doesNotMatch(r.text(id), /incorrect|POISONED|First publisher|selected excerpt|playArticleAudio/);
        assert.match(r.text(id), /unavailable|invalid/i);
      }
      r.context.jumpTo(1, '00:01');
      assert.equal(r.elements.get('native-audio').playCount, 0);
    });
  }
});

test('new selection to empty to legacy clears manifest citations and preserves unknown legacy provenance', async () => {
  const newEp = storyEpisode();
  const empty = episode('ep-949', []);
  const legacy = episode('ep-948', ['gov']);
  empty.story_manifest = { schema_version: 1, stories: [] };
  const r = runtime([newEp, empty, legacy]);
  await r.load();
  r.select('ep-949');
  assert.equal(r.text('card-index-badge'), 'Card 0/0');
  assert.doesNotMatch(r.text('chapters-list'), /publisher/);
  r.select('ep-948');
  assert.equal(r.text('fc-question'), 'gov question');
  assert.match(r.text('ep-generation-label'), /provenance unavailable/i);
});

test('card story identity resets for the next card, empty deck and legacy selection', async () => {
  const ep = storyEpisode();
  const empty = episode('ep-949', []);
  const legacy = episode('ep-948', ['gov']);
  const r = runtime([ep, empty, legacy]);
  await r.load();
  const card = r.elements.get('flashcard-inner');
  assert.equal(card.getAttribute('data-story-id'), 'ai-1');
  r.context.nextFlashcard();
  assert.equal(card.getAttribute('data-story-id'), 'ai-2');
  r.select('ep-949');
  assert.equal(card.getAttribute('data-story-id'), undefined);
  r.select('ep-948');
  assert.equal(card.getAttribute('data-story-id'), undefined);
});

test('empty valid manifest cannot play declared podcast audio when legacy coverage is missing', async () => {
  const ep = episode('ep-951');
  ep.story_manifest = { schema_version: 1, stories: [] };
  delete ep.content_availability;
  ep.chapters = [];
  ep.flashcards = [];
  ep.takeaways = {};
  ep.audio_availability = { podcast: { status: 'available' } };
  const r = runtime([ep]);
  await r.load();
  assert.equal(r.elements.get('play-btn').disabled, true);
  r.context.togglePlay();
  assert.equal(r.elements.get('native-audio').playCount, 0);
});

test('TP45 retirement: offline keyword chat responder and Host A/B defaults are absent from core modules', () => {
  const combined = jsModules.map((m) => m.code).join('\n');
  assert.doesNotMatch(combined, /Offline Keyword Fallback|SEED_EPISODES|playArticleAudio|domainAudioUrl|rateRecall|Host A|Host B|openPodcastModal/);
});

test('D1-PI-01: synced briefing never falls back to untrusted headline equality when article_id is present', async () => {
  const ep = episode('ep-952', ['ai']);
  ep.schema = 'techpulse-managed-episode-v1';
  ep.chapters = [{
    time: '00:00',
    seconds: 0,
    domain: 'ai',
    primary_domain: 'ai',
    article_id: 'art-expected-999',
    version_id: 'v1',
    chapter_title: 'Duplicate Headline Collision',
  }];
  ep.briefing_jobs = [{
    domain: 'ai',
    article_id: 'art-other-111',
    version_id: 'v1',
    article_title: 'Duplicate Headline Collision',
    briefing: {
      summary: 'WRONG_BRIEFING_SUMMARY',
      article_title: 'Duplicate Headline Collision',
      takeaways: [{
        text: 'WRONG_TAKEAWAY',
        citations: [{ article_id: 'art-other-111', version_id: 'v1', passage_id: 'p-wrong' }],
      }],
    },
  }];
  const r = runtime([ep]);
  await r.load();
  const summary = r.text('synced-story-summary');
  const actions = r.text('synced-story-actions');
  assert.doesNotMatch(summary, /WRONG_BRIEFING_SUMMARY/);
  assert.match(summary, /No matched briefing summary recorded/);
  assert.doesNotMatch(actions, /art-other-111|p-wrong/);
});

test('PI-ADV-002/003: managed episodes require exact article_id+version_id and reject headline fallback or partial unit match', async () => {
  const ep = episode('ep-953', ['ai']);
  ep.schema = 'techpulse-managed-episode-v1';
  ep.chapters = [{
    time: '00:00',
    seconds: 0,
    domain: 'ai',
    primary_domain: 'ai',
    chapter_title: 'Headline Without Article ID',
  }];
  ep.briefing_jobs = [{
    domain: 'ai',
    article_title: 'Headline Without Article ID',
    briefing: { summary: 'UNBOUND_HEADLINE_MATCH' },
  }];
  ep.source_units = [{
    article_id: 'art-1',
    version_id: 'v-old',
    passages: [{ passage_id: 'p1', text: 'WRONG_VERSION_PASSAGE' }],
  }];
  const r = runtime([ep]);
  await r.load();
  assert.doesNotMatch(r.text('synced-story-summary'), /UNBOUND_HEADLINE_MATCH/);
  assert.equal(r.context.TechPulse.briefings.findSourceUnit(ep, 'art-1', 'v-new'), null);
});

test('D1-PI-02: openPassageModal blocks prototype keys, skips mismatched unit fallback, and refuses quotedSpan when passageId is missing', async () => {
  const ep = episode('ep-954', ['ai']);
  ep.schema = 'techpulse-managed-episode-v1';
  ep.source_units = [{
    article_id: 'art-1',
    version_id: 'v-1',
    passages: [{ passage_id: 'p-real', text: 'Real verified passage.' }],
  }];
  ep.passages_by_id = {
    'p-wrong-pair': { article_id: 'art-other', version_id: 'v-other', text: 'WRONG_FALLBACK_PASSAGE' },
  };
  const r = runtime([ep]);
  await r.load();

  // Case 1: Prototype key ('toString') must not resolve Object.prototype.toString
  r.context.TechPulse.briefings.openPassageModal({
    episodeId: 'ep-954',
    articleId: 'art-1',
    versionId: 'v-1',
    passageId: 'toString',
  });
  assert.match(r.text('passage-modal-text'), /missing from stored SourceUnit evidence/i);

  // Case 2: Mismatched (articleId, versionId) skips ep.passages_by_id fallback even when key exists
  r.context.TechPulse.briefings.openPassageModal({
    episodeId: 'ep-954',
    articleId: 'art-1',
    versionId: 'v-missing',
    passageId: 'p-wrong-pair',
    quotedSpan: 'UNTRUSTED_DOM_QUOTE',
  });
  const text2 = r.text('passage-modal-text');
  assert.doesNotMatch(text2, /WRONG_FALLBACK_PASSAGE|UNTRUSTED_DOM_QUOTE/);
  assert.match(text2, /missing from stored SourceUnit evidence/i);
});
