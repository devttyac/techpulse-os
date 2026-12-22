import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const jsModules = ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js'].map((name) => ({
  name,
  code: readFileSync(new URL(`../static/js/${name}`, import.meta.url), 'utf8'),
}));

function managedEpisode(id = 'ep-200', overrides = {}) {
  const ver1 = 'a'.repeat(64);
  const ver2 = 'b'.repeat(64);
  return {
    schema: 'techpulse-managed-episode-v1',
    id,
    episode_number: Number(id.slice(3)),
    date: '2026-12-16',
    title: 'Managed Grounded Episode',
    presenter: 'Alex',
    voice_id: 'en-US-JennyNeural',
    timezone_id: 'Asia/Singapore',
    window: {
      local_date: '2026-12-16',
      lower_date: '2026-12-10',
      lower_utc: '2026-12-09T16:00:00Z',
      upper_utc: '2026-12-16T06:00:00Z',
    },
    duration: '12:30',
    total_seconds: 750,
    audio_url: `/audio/${id}.mp3`,
    cue_alignment_status: 'measured_aligned',
    audio_availability: {
      podcast: { status: 'available', reason: null },
      cue_alignment_status: 'measured_aligned',
    },
    article_version_ids: [ver1, ver2],
    source_units: [
      {
        article_id: 'art-1',
        version_id: ver1,
        source_kind: 'research_paper',
        unit_scope: 'full_paper',
        title: 'Paper <script>alert(1)</script> Title',
        publication: { publisher: 'ArXiv Lab', source_url: 'https://example.test/paper-1' },
        blocks: [
          { block_id: 'b0', kind: 'heading', text: 'Introduction', relations: [] },
          { block_id: 'b1', kind: 'paragraph', text: 'Exact saved passage <img src=x onerror=alert(1)> claim.', relations: [] },
          { block_id: 'b2', kind: 'qualification', text: 'Applies only to isolated non-production benchmarks.', relations: [{ relation: 'qualifies', target_block_id: 'b1' }] },
        ],
        passages: [
          {
            passage_id: `${ver1}:b1:0:49`,
            version_id: ver1,
            block_id: 'b1',
            text: 'Exact saved passage <img src=x onerror=alert(1)> claim.',
            source_locator: { kind: 'pdf', details: { page: 4, region: 'Section 2.1' } },
          },
        ],
      },
      {
        article_id: 'art-2',
        version_id: ver2,
        source_kind: 'repository',
        unit_scope: 'file_at_commit',
        title: 'Repo Config Spec',
        publication: { publisher: 'Example Repo', source_url: 'https://example.test/repo-2' },
        blocks: [
          { block_id: 'r1', kind: 'code', text: 'timeout_ms = 5000', relations: [] },
        ],
        passages: [
          {
            passage_id: `${ver2}:r1:0:17`,
            version_id: ver2,
            block_id: 'r1',
            text: 'timeout_ms = 5000',
            source_locator: { kind: 'repository', details: { commit: 'deadbeef1234', path: 'src/cfg.py', start_line: 10, end_line: 12 } },
          },
        ],
      },
    ],
    briefings_by_domain: {
      ai: [
        {
          job_id: 'job-ai-1',
          attempt_number: 1,
          episode_id: id,
          article_id: 'art-1',
          version_id: ver1,
          primary_domain: 'ai',
          status: 'available',
          article_title: 'Paper <script>alert(1)</script> Title',
          publisher_name: 'ArXiv Lab',
          publisher_url: 'https://example.test/paper-1',
          source_kind: 'research_paper',
          unit_scope: 'full_paper',
          manual_retry_allowed: true,
          briefing: {
            summary: 'Grounded summary of the paper.',
            takeaways: [
              {
                claim_id: 'c1',
                text: 'Deterministic bounds reduce retry drift.',
                attribution_label: 'publisher_claim',
                citations: [{ article_id: 'art-1', version_id: ver1, passage_id: `${ver1}:b1:0:49`, start: 0, end: 15, quoted_span: 'Exact saved passage' }],
                caveats: ['Benchmark-only scope'],
              },
              {
                claim_id: 'c2',
                text: 'Separate verification limits cascade risk.',
                attribution_label: 'techpulse_interpretation',
                citations: [{ article_id: 'art-1', version_id: ver1, passage_id: `${ver1}:b1:0:49`, start: 0, end: 15, quoted_span: 'Exact saved passage' }],
                caveats: [],
              },
            ],
            practical_implication: {
              claim_id: 'c3',
              text: 'Pin model versions before deployment.',
              attribution_label: 'techpulse_interpretation',
              citations: [],
              caveats: ['Requires offline eval first'],
            },
            interview_angle: {
              question: 'How would you bound agentic retries in production?',
              talking_points: ['Cap retries at 3', 'Use separate verification pass'],
              is_hypothetical: true,
              hypothetical_label: 'Hypothetical production scenario',
              citations: [{ article_id: 'art-1', version_id: ver1, passage_id: `${ver1}:b1:0:49`, start: 0, end: 15, quoted_span: 'Exact saved passage' }],
            },
          },
        },
      ],
      sec: [
        {
          job_id: 'job-sec-1',
          attempt_number: 1,
          episode_id: id,
          article_id: 'art-2',
          version_id: ver2,
          primary_domain: 'sec',
          status: 'briefing_unavailable',
          article_title: 'Repo Config Spec',
          publisher_name: 'Example Repo',
          publisher_url: 'https://example.test/repo-2',
          source_kind: 'repository',
          unit_scope: 'file_at_commit',
          failure_reason: 'validator_withheld',
          manual_retry_allowed: true,
          briefing: null,
        },
      ],
    },
    content_availability: {
      schema_version: 1,
      domains: {
        ai: { status: 'available', reason: '1 article', candidate_count: 1 },
        cloud: { status: 'no_received_candidates', reason: 'No articles available from checked sources', candidate_count: 0 },
        data: { status: 'no_received_candidates', reason: 'No articles available from checked sources', candidate_count: 0 },
        sec: { status: 'available', reason: '1 article', candidate_count: 1 },
        devops: { status: 'no_received_candidates', reason: 'No articles available from checked sources', candidate_count: 0 },
        arch: { status: 'no_received_candidates', reason: 'No articles available from checked sources', candidate_count: 0 },
        finops: { status: 'no_received_candidates', reason: 'No articles available from checked sources', candidate_count: 0 },
        gov: { status: 'no_received_candidates', reason: 'No articles available from checked sources', candidate_count: 0 },
      },
    },
    chapters: [
      {
        story_id: 'story-1',
        primary_domain: 'ai',
        chapter_title: 'Bounded Retries & Repo Config',
        measured_start_seconds: 42.5,
        source_name: 'ArXiv Lab',
        source_url: 'https://example.test/paper-1',
        publisher_urls: ['https://example.test/paper-1', 'https://example.test/repo-2'],
        citations: [
          { article_id: 'art-1', version_id: ver1, passage_id: `${ver1}:b1:0:49` },
        ],
      },
    ],
    practice_cards: [
      {
        card_id: 'card-1',
        episode_id: id,
        article_id: 'art-1',
        version_id: ver1,
        primary_domain: 'ai',
        article_title: 'Paper Title',
        front_question: 'How would you bound agentic retries in production?',
        back_talking_points: ['Cap retries at 3', 'Use separate verification pass'],
        citations: [{ article_id: 'art-1', version_id: ver1, passage_id: `${ver1}:b1:0:49` }],
        publisher_url: 'https://example.test/paper-1',
        is_hypothetical: true,
        hypothetical_label: 'Hypothetical production scenario',
      },
    ],
    ...overrides,
  };
}

function createRuntime(fetchImpl) {
  const elements = new Map();
  const createdBlobs = [];
  const clickedDownloads = [];
  const storage = new Map();

  function makeEl(id = '') {
    const classes = new Set();
    let content = '';
    let markup = '';
    const el = {
      id,
      style: {},
      className: '',
      value: '',
      href: '',
      download: '',
      disabled: false,
      hidden: false,
      children: [],
      attrs: {},
      paused: true,
      duration: 600,
      currentTime: 0,
      src: '',
      playCount: 0,
      focused: false,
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
      play() { this.playCount++; this.paused = false; return Promise.resolve(); },
      click() { if (this.download) clickedDownloads.push({ download: this.download, href: this.href }); },
      focus() { this.focused = true; },
      addEventListener() {},
      querySelectorAll: () => [],
      querySelector: () => null,
      appendChild(child) { this.children.push(child); },
      removeChild() {},
    };
    Object.defineProperties(el, {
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
          assert.ok(!id.startsWith('passage-modal-'), `${id} must render inert text nodes, never innerHTML`);
          markup = String(v);
          content = '';
        },
      },
    });
    return el;
  }

  for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
    const el = makeEl(m[1]);
    if (html.includes(`id="${m[1]}"`) && /id="[^"]+"\s+[^>]*class="[^"]*\bhidden\b/.test(html.match(new RegExp(`<[^>]+id="${m[1]}"[^>]*>`))?.[0] || '')) {
      el.classList.add('hidden');
    }
    elements.set(m[1], el);
  }

  const FakeURL = class extends URL {};
  FakeURL.createObjectURL = (blob) => {
    createdBlobs.push(blob);
    return `blob:fake/${createdBlobs.length}`;
  };
  FakeURL.revokeObjectURL = () => {};

  class FakeBlob {
    constructor(parts, opts = {}) {
      this.parts = parts;
      this.type = opts.type || '';
    }
  }

  const bodyEl = makeEl('body');
  const context = vm.createContext({
    console: { log() {}, warn() {}, error() {} },
    URL: FakeURL,
    Blob: FakeBlob,
    Headers,
    Date,
    document: {
      documentElement: { setAttribute() {} },
      body: bodyEl,
      activeElement: bodyEl,
      getElementById: (id) => elements.get(id) || null,
      createElement: () => makeEl(),
      querySelectorAll: () => [],
      querySelector: () => null,
      addEventListener() {},
    },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    window: {
      location: { origin: 'https://example.test' },
      addEventListener() {},
      prompt: () => null,
    },
    setTimeout: () => 1,
    clearTimeout() {},
    fetch: fetchImpl,
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;

  for (const mod of jsModules) {
    vm.runInContext(mod.code, context, { filename: `static/js/${mod.name}` });
  }

  return { context, elements, createdBlobs, clickedDownloads, storage };
}

test('TP30/TP42: managed episode renders attribution, caveats, unavailable briefing retry, and practice card', async () => {
  const ep = managedEpisode('ep-200');
  const r = createRuntime(async (url) => ({
    ok: true,
    status: 200,
    json: async () => (url === '/api/episodes' ? { episodes: [ep] } : ep),
    clone() { return this; },
  }));

  await r.context.loadEpisodesFromBackend();
  const aiHtml = r.elements.get('content-ai').innerHTML;
  assert.match(aiHtml, /Publisher claim/);
  assert.match(aiHtml, /TechPulse interpretation/);
  assert.match(aiHtml, /Benchmark-only scope/);
  assert.match(aiHtml, /Paper &lt;script&gt;alert\(1\)&lt;\/script&gt; Title/);
  assert.match(aiHtml, /Inspect passage #1/);
  assert.doesNotMatch(aiHtml, /playArticleAudio|Listen to Domain/);

  const secHtml = r.elements.get('content-sec').innerHTML;
  assert.match(secHtml, /Briefing unavailable/);
  assert.match(secHtml, /validator_withheld/);
  assert.match(secHtml, /Retry Briefing/);
  assert.match(secHtml, /Inspect saved evidence/);

  assert.match(r.elements.get('ep-hosts').textContent, /Presenter: Alex/);
  assert.match(r.elements.get('ep-captured-timezone').textContent, /Asia\/Singapore/);
  assert.match(r.elements.get('ep-captured-window').textContent, /2026-12-10 to 2026-12-16/);

  assert.equal(r.elements.get('fc-question').textContent, 'How would you bound agentic retries in production?');
  assert.equal(r.elements.get('fc-hypothetical-badge').textContent, 'Hypothetical production scenario');
  assert.equal(r.elements.get('fc-hypothetical-badge').classList.contains('hidden'), false);
  assert.equal(r.elements.get('fc-publisher-link').href, 'https://example.test/paper-1');
  assert.equal(r.storage.size, 0);
});

test('TP30/TP42: Saved Passage Viewer renders exact passage, locator, and qualifications strictly as inert text', async () => {
  const ep = managedEpisode('ep-200');
  const r = createRuntime(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ episodes: [ep] }),
    clone() { return this; },
  }));
  await r.context.loadEpisodesFromBackend();

  const ver1 = 'a'.repeat(64);
  r.context.openPassageModal({
    articleId: 'art-1',
    versionId: ver1,
    passageId: `${ver1}:b1:0:49`,
    publisherUrl: 'javascript:alert(1)',
  });
  assert.equal(r.elements.get('passage-viewer-modal').classList.contains('hidden'), false);
  assert.equal(r.elements.get('passage-modal-text').textContent, 'Exact saved passage <img src=x onerror=alert(1)> claim.');
  assert.equal(r.elements.get('passage-modal-text').innerHTML, '');
  assert.match(r.elements.get('passage-modal-locator').textContent, /PDF page 4, region: Section 2\.1/);
  assert.match(r.elements.get('passage-modal-context').textContent, /Applies only to isolated non-production benchmarks/);
  assert.equal(r.elements.get('passage-modal-publisher-link').classList.contains('hidden'), true);

  const ver2 = 'b'.repeat(64);
  r.context.openPassageModal({
    articleId: 'art-2',
    versionId: ver2,
    passageId: `${ver2}:r1:0:17`,
  });
  assert.match(r.elements.get('passage-modal-locator').textContent, /commit deadbeef1234.*src\/cfg\.py:10-12/i);
  assert.equal(r.elements.get('passage-modal-publisher-link').href, 'https://example.test/repo-2');

  r.context.closePassageModal();
  assert.equal(r.elements.get('passage-viewer-modal').classList.contains('hidden'), true);
});

test('TP30/T24/T39: unaligned cue_alignment_status allows plain audio while disabling chapter seeks', async () => {
  const ep = managedEpisode('ep-201', {
    cue_alignment_status: 'plain_audio_only',
    audio_availability: { podcast: { status: 'available' }, cue_alignment_status: 'plain_audio_only' },
  });
  const r = createRuntime(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ episodes: [ep] }),
    clone() { return this; },
  }));
  await r.context.loadEpisodesFromBackend();

  assert.equal(r.elements.get('native-audio').src, '/audio/ep-201.mp3');
  assert.equal(r.elements.get('play-btn').disabled, false);
  assert.match(r.elements.get('chapters-list').innerHTML, /Timing unestablished/);
  assert.doesNotMatch(r.elements.get('chapters-list').innerHTML, /onclick="jumpTo/);
  r.context.jumpTo(42.5, '00:42');
  assert.equal(r.elements.get('native-audio').playCount, 0);
});

test('TP27/T71/T72/PR43: export-zip downloads Blob on 200 and surfaces whole-ZIP error + manual retry on 409', async () => {
  const ep = managedEpisode('ep-200');
  let mode = 'fail';
  const calls = [];
  const r = createRuntime(async (url) => {
    calls.push(url);
    if (url === '/api/episodes') {
      return { ok: true, status: 200, json: async () => ({ episodes: [ep] }), clone() { return this; } };
    }
    if (url === '/api/episodes/ep-200/export-zip') {
      if (mode === 'fail') {
        return {
          ok: false,
          status: 409,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({ detail: { code: 'corrupt_unit', detail: 'Saved article corrupt' } }),
          clone() { return this; },
        };
      }
      return {
        ok: true,
        status: 200,
        headers: new Headers({
          'content-type': 'application/zip',
          'content-disposition': 'attachment; filename="techpulse-ep-200-articles.zip"',
        }),
        blob: async () => new r.context.Blob(['PK\x03\x04'], { type: 'application/zip' }),
        clone() { return this; },
      };
    }
    return { ok: false, status: 404, json: async () => ({}), clone() { return this; } };
  });

  await r.context.loadEpisodesFromBackend();
  const failRes = await r.context.exportEpisodeZip();
  assert.equal(failRes.ok, false);
  assert.equal(r.createdBlobs.length, 0);
  assert.equal(r.clickedDownloads.length, 0);
  assert.match(r.elements.get('export-zip-status').textContent, /no partial ZIP delivered.*Saved article corrupt/i);
  assert.equal(r.elements.get('export-zip-retry-btn').classList.contains('hidden'), false);
  assert.equal(r.elements.get('export-zip-retry-btn').getAttribute('data-episode-id'), 'ep-200');

  mode = 'ok';
  const retryRes = await r.context.retryEpisodeZipExport();
  assert.equal(retryRes.ok, true);
  assert.equal(r.createdBlobs.length, 1);
  assert.equal(r.clickedDownloads[0].download, 'techpulse-ep-200-articles.zip');
  assert.equal(r.elements.get('export-zip-retry-btn').classList.contains('hidden'), true);
  assert.deepEqual(calls.filter((u) => u.includes('export-zip')), [
    '/api/episodes/ep-200/export-zip',
    '/api/episodes/ep-200/export-zip',
  ]);
});

test('T61: stale async episode detail load from A cannot overwrite newly selected episode B', async () => {
  const epASummary = { schema: 'techpulse-managed-episode-v1', id: 'ep-201', episode_number: 201, title: 'Episode A', summary_only: true };
  const epAFull = managedEpisode('ep-201', { title: 'Episode A Full' });
  const epB = managedEpisode('ep-202', { title: 'Episode B Full' });

  let resolveA;
  let signalAStarted;
  const fetchAStarted = new Promise((resolve) => { signalAStarted = resolve; });
  const r = createRuntime(async (url) => {
    if (url === '/api/episodes') {
      return { ok: true, status: 200, json: async () => ({ episodes: [epASummary, epB] }), clone() { return this; } };
    }
    if (url === '/api/episodes/ep-201') {
      signalAStarted();
      return await new Promise((resolve) => { resolveA = resolve; });
    }
    return { ok: true, status: 200, json: async () => epB, clone() { return this; } };
  });

  const loadPromise = r.context.loadEpisodesFromBackend();
  await fetchAStarted;
  await r.context.changeEpisode('ep-202');
  assert.equal(r.elements.get('ep-title').textContent, 'Episode B Full');

  resolveA({ ok: true, status: 200, json: async () => epAFull, clone() { return this; } });
  await loadPromise;
  assert.equal(r.elements.get('ep-title').textContent, 'Episode B Full');
  assert.equal(r.context.TechPulse.state.getCurrentEpisodeId(), 'ep-202');
});

test('T77: lifecycle/audit states distinguish pre-effect block from post-unlink incomplete audit', async () => {
  const r = createRuntime(async () => ({ ok: true, status: 200, json: async () => ({ episodes: [] }), clone() { return this; } }));
  r.context.renderLifecycleAuditState({ phase: 'pre_effect', status: 'blocked_pre_effect' });
  assert.match(r.elements.get('ep-lifecycle-status').textContent, /blocked before effect/i);
  assert.match(r.elements.get('ep-lifecycle-status').textContent, /unchanged/i);

  r.context.renderLifecycleAuditState({ phase: 'post_unlink', observed_effect: 'verified_removed', audit_completed: false, pending: 1 });
  assert.match(r.elements.get('ep-lifecycle-status').textContent, /Cleanup incomplete — audit completion failed/i);
  assert.match(r.elements.get('ep-lifecycle-status').textContent, /File removal verified/i);
  assert.doesNotMatch(r.elements.get('ep-lifecycle-status').textContent, /rolled back|cleanup complete/i);

  r.context.renderLifecycleAuditState({ phase: 'post_unlink', observed_effect: 'unknown', audit_completed: false, pending: 1 });
  assert.match(r.elements.get('ep-lifecycle-status').textContent, /File removal outcome unknown/i);
});

test('Explicit missing passageId does not silently fall back to unit.passages[0]', async () => {
  const ep = managedEpisode('ep-203');
  const r = createRuntime(async (url) => ({
    ok: true,
    status: 200,
    json: async () => (url === '/api/episodes' ? { episodes: [ep] } : ep),
    clone() { return this; },
  }));
  await r.context.loadEpisodesFromBackend();
  r.context.TechPulse.briefings.openPassageModal({
    articleId: 'art-1',
    versionId: ep.source_units[0].version_id,
    passageId: 'nonexistent-passage',
  });
  assert.equal(r.elements.get('passage-viewer-modal').classList.contains('hidden'), false);
  assert.match(r.elements.get('passage-modal-text').textContent, /missing from stored SourceUnit evidence/i);
  assert.doesNotMatch(r.elements.get('passage-modal-text').textContent, /<script>/);
});

test('Corrupt summary_only episode shows loading while pending and error on 409 detail failure', async () => {
  const corruptSummary = {
    schema: 'techpulse-managed-episode-v1',
    is_managed: true,
    id: 'ep-204',
    episode_number: 204,
    title: 'Corrupt Episode',
    evidence_status: 'unavailable',
    error: 'Managed episode evidence unavailable',
  };
  let resolveDetail;
  let signalStarted;
  const detailStarted = new Promise((res) => { signalStarted = res; });
  const r = createRuntime(async (url) => {
    if (url === '/api/episodes') {
      return { ok: true, status: 200, json: async () => ({ episodes: [corruptSummary] }), clone() { return this; } };
    }
    signalStarted();
    return await new Promise((res) => { resolveDetail = res; });
  });
  const p = r.context.loadEpisodesFromBackend();
  await detailStarted;
  assert.match(r.elements.get('ep-generation-label').textContent, /unavailable/i);
  assert.match(r.elements.get('content-ai').innerHTML, /Loading episode briefings/i);
  resolveDetail({ ok: false, status: 409, json: async () => ({ detail: 'Corrupt' }), clone() { return this; } });
  await p;
  assert.match(r.elements.get('ep-generation-detail').textContent, /HTTP 409/);
  assert.match(r.elements.get('content-ai').textContent, /HTTP 409/);
});

test('initApp awaits initAuth before loadEpisodesFromBackend, initSettings, and initHealth', async () => {
  const order = [];
  const r = createRuntime(async (url) => {
    order.push('fetch:' + url);
    return { ok: true, status: 200, json: async () => ({ episodes: [] }), clone() { return this; } };
  });
  let releaseAuth;
  r.context.TechPulse.auth = {
    initAuth: () => new Promise((res) => { order.push('initAuth:start'); releaseAuth = res; }),
    getCsrfToken: () => '',
    isSessionAuthActive: () => true,
    handleUnauthorized: () => {},
  };
  r.context.TechPulse.settings = { initSettings: () => order.push('initSettings') };
  r.context.TechPulse.health = { initHealth: () => order.push('initHealth') };

  const initPromise = r.context.TechPulse.episodes.initApp();
  await Promise.resolve();
  assert.deepEqual(order, ['initAuth:start']);
  releaseAuth();
  await initPromise;
  assert.equal(order[0], 'initAuth:start');
  assert.ok(order.includes('fetch:/api/episodes'));
  assert.ok(order.includes('initSettings'));
  assert.ok(order.includes('initHealth'));
});
