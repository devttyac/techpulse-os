import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const jsModules = ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js'].map((name) => ({
  name,
  code: readFileSync(new URL(`../static/js/${name}`, import.meta.url), 'utf8'),
}));
const seed = JSON.parse(readFileSync(new URL('../seed_data/episodes/ep-142.json', import.meta.url), 'utf8'));

function episode(id, pipelineRun) {
  const record = structuredClone(seed);
  record.id = id;
  record.episode_number = Number(id.replace('ep-', ''));
  delete record.pipeline_run;
  if (pipelineRun !== undefined) record.pipeline_run = pipelineRun;
  return record;
}

function createRuntime(records) {
  const elements = new Map();
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    const id = match[1];
    const classes = new Set();
    let markup = '';
    const element = {
      id,
      textContent: '',
      innerText: '',
      value: '',
      href: '',
      className: '',
      style: {},
      disabled: false,
      children: [],
      classList: {
        add: (...names) => names.forEach((name) => classes.add(name)),
        remove: (...names) => names.forEach((name) => classes.delete(name)),
        contains: (name) => classes.has(name),
      },
      querySelectorAll: () => [],
      querySelector: () => null,
      addEventListener() {},
      pause() {},
      load() {},
      setAttribute() {},
      removeAttribute() {},
    };
    Object.defineProperty(element, 'innerHTML', {
      get: () => markup,
      set(value) {
        assert.ok(!id.startsWith('ep-generation-'), 'provenance must render as text, not HTML');
        markup = value;
      },
    });
    elements.set(id, element);
  }
  const storage = new Map();
  const context = vm.createContext({
    console: { log() {}, error() {}, warn() {} },
    document: {
      documentElement: { setAttribute() {} },
      body: { appendChild() {} },
      getElementById: (id) => elements.get(id) || null,
      createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {}, addEventListener() {} }),
      querySelectorAll: () => [],
      addEventListener() {},
    },
    localStorage: {
      getItem: (key) => (storage.has(key) ? storage.get(key) : null),
      setItem: (key, value) => storage.set(key, String(value)),
      removeItem: (key) => storage.delete(key),
    },
    window: {
      location: { origin: 'https://example.test' },
      addEventListener() {},
      prompt() { throw new Error('unexpected authentication prompt'); },
    },
    URL,
    Headers,
    fetch: async (url, options = {}) => {
      assert.equal(url, '/api/episodes');
      assert.equal(options.method, undefined);
      return { ok: true, status: 200, json: async () => ({ episodes: records }), clone() { return this; } };
    },
  });
  context.globalThis = context;
  context.window.document = context.document;
  context.window.localStorage = context.localStorage;
  context.window.fetch = context.fetch;
  for (const mod of jsModules) {
    vm.runInContext(mod.code, context, { filename: `static/js/${mod.name}` });
  }
  return {
    load: () => context.loadEpisodesFromBackend(),
    select: (id) => context.changeEpisode(id),
    text(id) {
      assert.ok(elements.has(id), `visible ${id} must exist in the shipped HTML`);
      return elements.get(id).textContent;
    },
    status: () => elements.get('ep-generation-status'),
  };
}

test('loading a fallback episode visibly discloses fixed narration and flashcards', async () => {
  const runtime = createRuntime([episode('ep-999', {
    schema_version: 1,
    synthesis: { path: 'deterministic_fallback', model: null },
  })]);
  await runtime.load();
  assert.match(runtime.text('ep-generation-label'), /deterministic fallback/i);
  assert.match(runtime.text('ep-generation-detail'), /main narration and flashcards use fixed templates/i);
  assert.match(runtime.text('ep-generation-detail'), /domain takeaways use feed summaries/i);
});

test('switching fallback to LLM to legacy replaces provenance instead of retaining prior metadata', async () => {
  const runtime = createRuntime([
    episode('ep-999', { schema_version: 1, synthesis: { path: 'deterministic_fallback', model: null } }),
    episode('ep-998', { schema_version: 1, synthesis: { path: 'llm', model: 'gemini-recorded-model' } }),
    episode('ep-997'),
  ]);
  await runtime.load();
  assert.match(runtime.text('ep-generation-label'), /deterministic fallback/i);
  runtime.select('ep-998');
  assert.match(runtime.text('ep-generation-label'), /model.generated/i);
  assert.match(runtime.text('ep-generation-detail'), /gemini-recorded-model/);
  assert.doesNotMatch(runtime.text('ep-generation-detail'), /fixed templates/i);
  runtime.select('ep-997');
  assert.match(runtime.text('ep-generation-label'), /provenance unavailable/i);
  assert.doesNotMatch(runtime.text('ep-generation-detail'), /gemini-recorded-model|fixed templates/i);
});

test('embedded SEED_EPISODES is absent and unavailable ep-142 shows provenance unavailable', () => {
  const runtime = createRuntime([]);
  runtime.select('ep-142');
  assert.match(runtime.text('ep-generation-label'), /provenance unavailable/i);
});

test('unrecognized or malformed records never imply a known synthesis mode', async (t) => {
  const cases = [
    ['missing block', undefined],
    ['null block', null],
    ['scalar block', 'llm'],
    ['missing schema', { synthesis: { path: 'llm', model: 'gemini-test' } }],
    ['future schema', { schema_version: 2, synthesis: { path: 'llm', model: 'gemini-test' } }],
    ['missing synthesis', { schema_version: 1 }],
    ['array synthesis', { schema_version: 1, synthesis: [] }],
    ['unexpected path', { schema_version: 1, synthesis: { path: 'provider_failed', model: null } }],
    ['LLM without model', { schema_version: 1, synthesis: { path: 'llm', model: null } }],
    ['blank model', { schema_version: 1, synthesis: { path: 'llm', model: '  ' } }],
    ['object model', { schema_version: 1, synthesis: { path: 'llm', model: { name: 'gemini-test' } } }],
    ['fallback with model', { schema_version: 1, synthesis: { path: 'deterministic_fallback', model: 'gemini-test' } }],
  ];
  for (const [name, record] of cases) {
    await t.test(name, async () => {
      const runtime = createRuntime([episode('ep-999', record)]);
      await runtime.load();
      assert.match(runtime.text('ep-generation-label'), /provenance unavailable/i);
      assert.doesNotMatch(runtime.text('ep-generation-detail'), /gemini-test|fixed templates/i);
    });
  }
});

test('recorded model markup stays literal text and cannot influence status classes', async () => {
  const hostileModel = '<img src=x onerror="alert(1)">';
  const runtime = createRuntime([episode('ep-999', {
    schema_version: 1,
    synthesis: { path: 'llm', model: hostileModel },
  })]);
  await runtime.load();
  assert.match(runtime.text('ep-generation-label'), /model.generated/i);
  assert.ok(runtime.text('ep-generation-detail').includes(hostileModel));
  assert.ok(!runtime.status().className.includes(hostileModel));
});

test('source-derived fallback distinguishes RSS summaries from legacy fixed templates', async () => {
  const ep = episode('ep-999', { schema_version: 1, synthesis: { path: 'deterministic_fallback', model: null } });
  ep.fallback_content = 'source_derived';
  const runtime = createRuntime([ep]);
  await runtime.load();
  assert.match(runtime.text('ep-generation-detail'), /received RSS summaries/i);
  assert.doesNotMatch(runtime.text('ep-generation-detail'), /fixed templates/i);
});

test('RSS-based model synthesis discloses received summaries and unacquired article bodies', async () => {
  const ep = episode('ep-999', { schema_version: 1, synthesis: { path: 'llm', model: 'recorded-model' } });
  ep.content_basis = 'rss_summaries';
  const runtime = createRuntime([ep]);
  await runtime.load();
  assert.match(runtime.text('ep-generation-detail'), /received RSS summaries/i);
  assert.match(runtime.text('ep-generation-detail'), /article bodies were not acquired/i);
  assert.match(runtime.text('ep-generation-detail'), /recorded-model/);
});

test('new selection provenance labels and RSS limitations replace legacy classifications', async (t) => {
  for (const [path, label] of [
    ['model_assisted_selection', 'Model-assisted evidence selection'],
    ['deterministic_selection', 'Deterministic evidence selection'],
    ['mixed_selection', 'Mixed evidence selection'],
  ]) {
    await t.test(path, async () => {
      const ep = episode('ep-999', {
        schema_version: 1,
        synthesis: {
          contract_version: 1,
          path,
          model: null,
          stories: [
            { story_id: 'one', path: 'model_assisted_selection', model: 'recorded-model', attempts: 1, evidence_basis: 'rss_excerpts' },
            { story_id: 'two', path: 'deterministic_selection', model: null, attempts: 0, fallback_reason: 'provider_timeout', evidence_basis: 'headline_only' },
          ],
        },
      });
      ep.story_manifest = {
        schema_version: 1,
        stories: [
          { story_id: 'one', domain: 'ai', source_title: 'First', source_name: 'Publisher', source_url: 'https://example.test/one' },
          { story_id: 'two', domain: 'ai', source_title: 'Second', source_name: 'Publisher', source_url: 'https://example.test/two' },
        ],
      };
      ep.chapters = [];
      ep.flashcards = [];
      ep.takeaways = {};
      const r = createRuntime([ep, episode('ep-998')]);
      await r.load();
      assert.equal(r.text('ep-generation-label'), label);
      assert.match(r.text('ep-generation-detail'), /received RSS excerpts/i);
      assert.match(r.text('ep-generation-detail'), /headline-only/i);
      assert.match(r.text('ep-generation-detail'), /article bodies were not acquired/i);
      assert.doesNotMatch(r.text('ep-generation-detail'), /fixed templates/);
      r.select('ep-998');
      assert.match(r.text('ep-generation-label'), /provenance unavailable/i);
      assert.doesNotMatch(r.text('ep-generation-detail'), /headline-only|recorded-model/);
    });
  }
});

test('unsupported new provenance cannot reclassify a malformed display contract as legacy LLM', async () => {
  const ep = episode('ep-999', { schema_version: 1, synthesis: { contract_version: 1, path: 'llm', model: 'claimed-model' } });
  ep.story_manifest = null;
  const r = createRuntime([ep]);
  await r.load();
  assert.match(r.text('ep-generation-label'), /provenance unavailable/i);
  assert.doesNotMatch(r.text('ep-generation-detail'), /claimed-model/);
});

test('managed episode provenance discloses single presenter, saved units, and captured timezone', async () => {
  const ep = {
    schema: 'techpulse-managed-episode-v1',
    id: 'ep-500',
    episode_number: 500,
    title: 'Managed Grounded Episode',
    presenter: 'Alex',
    timezone_id: 'Asia/Singapore',
    window: { local_date: '2026-12-16', lower_date: '2026-12-10', lower_utc: '2026-12-09T16:00:00Z', upper_utc: '2026-12-16T06:00:00Z' },
    article_version_ids: ['a'.repeat(64), 'b'.repeat(64)],
    briefings_by_domain: {},
    source_units: [],
    practice_cards: [],
    chapters: [],
    audio_url: '',
    audio_availability: { podcast: { status: 'unavailable', reason: 'Audio not generated' } },
  };
  const r = createRuntime([ep]);
  await r.load();
  assert.match(runtimeLabel(r), /Managed grounded episode/i);
  assert.match(r.text('ep-generation-detail'), /Saved source units: 2/);
  assert.match(r.text('ep-generation-detail'), /Presenter: Alex/);
  assert.match(r.text('ep-generation-detail'), /Asia\/Singapore/);
  assert.match(r.text('ep-hosts'), /Presenter: Alex/);
  assert.doesNotMatch(r.text('ep-hosts'), /Host A|Host B/);
});

function runtimeLabel(r) {
  return r.text('ep-generation-label');
}
