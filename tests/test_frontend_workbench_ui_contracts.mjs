import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const REPO_ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cls) => cls.forEach((c) => c && set.add(c)),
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

function matchesSimpleSelector(el, selector) {
  if (!el || !selector) return false;
  return selector.split(',').map((s) => s.trim()).some((sel) => {
    if (sel.startsWith('#')) return el.id === sel.slice(1);
    if (sel.startsWith('.')) return el.classList && el.classList.contains(sel.slice(1));
    const attrMatch = sel.match(/^([a-z0-9_-]+)?\[([a-z0-9_-]+)(?:="([^"]*)")?\]$/i);
    if (attrMatch) {
      const [, tagPart, attrName, attrVal] = attrMatch;
      if (tagPart && el.tagName !== tagPart.toUpperCase()) return false;
      const got = el.getAttribute ? el.getAttribute(attrName) : null;
      if (got === null) return false;
      return attrVal === undefined ? true : got === attrVal;
    }
    return el.tagName === sel.toUpperCase();
  });
}

function makeNode(tag = 'div', id = '') {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  const node = {
    id,
    tagName: String(tag || 'div').toUpperCase(),
    textContent: '',
    innerHTML: '',
    className: '',
    value: '',
    title: '',
    href: '',
    type: '',
    disabled: false,
    inert: false,
    tabIndex: 0,
    parentNode: null,
    options: [],
    dataset: {},
    style: { width: '0%', setProperty() {} },
    classList: makeClassList(),
    children,
    setAttribute(k, v) {
      const sv = String(v);
      attrs.set(k, sv);
      if (k === 'id') this.id = sv;
      if (k === 'class') this.className = sv;
      if (k === 'title') this.title = sv;
      if (k === 'tabindex') this.tabIndex = Number(sv);
      if (k === 'inert') this.inert = true;
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = sv;
      }
    },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) {
      attrs.delete(k);
      if (k === 'inert') this.inert = false;
    },
    hasAttribute(k) { return attrs.has(k); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners.has(type)) return;
      listeners.set(type, listeners.get(type).filter((f) => f !== fn));
    },
    dispatch(type, evt = {}) {
      const eventObj = {
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
        ...evt,
      };
      (listeners.get(type) || []).forEach((fn) => fn(eventObj));
      return eventObj;
    },
    appendChild(child) {
      if (child && typeof child === 'object') {
        child.parentNode = this;
        if (this.tagName === 'SELECT' && child.tagName === 'OPTION') {
          this.options.push(child);
        }
      }
      children.push(child);
      return child;
    },
    replaceChildren(...items) {
      children.length = 0;
      if (this.tagName === 'SELECT') this.options.length = 0;
      items.forEach((item) => this.appendChild(item));
    },
    focus() {
      if (this._ownerDoc) this._ownerDoc.activeElement = this;
    },
    click() {
      this.dispatch('click');
    },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode || null;
      }
      return false;
    },
    closest(selector) {
      let cur = this;
      while (cur) {
        if (matchesSimpleSelector(cur, selector)) return cur;
        cur = cur.parentNode || null;
      }
      return null;
    },
    querySelectorAll(selector) {
      const results = [];
      function walk(parent) {
        for (const ch of parent.children || []) {
          if (!ch || typeof ch !== 'object') continue;
          if (matchesSimpleSelector(ch, selector)) results.push(ch);
          walk(ch);
        }
      }
      walk(this);
      return results;
    },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    },
  };
  return node;
}

function collectText(node) {
  if (!node) return '';
  let out = node.textContent || '';
  for (const ch of node.children || []) {
    out += collectText(ch);
  }
  return out;
}

function makeHarness() {
  const byId = new Map();
  const docListeners = new Map();
  const documentElement = makeNode('html', 'html-root');
  const body = makeNode('body', 'body-root');

  const doc = {
    documentElement,
    body,
    activeElement: null,
    createElement(tag) {
      const el = makeNode(tag);
      el._ownerDoc = doc;
      return el;
    },
    getElementById(id) {
      return byId.get(id) || null;
    },
    register(id, tag = 'div', classes = []) {
      const el = makeNode(tag, id);
      el._ownerDoc = doc;
      classes.forEach((c) => el.classList.add(c));
      byId.set(id, el);
      body.appendChild(el);
      return el;
    },
    querySelectorAll(sel) {
      return body.querySelectorAll(sel);
    },
    querySelector(sel) {
      return body.querySelector(sel);
    },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!docListeners.has(type)) return;
      docListeners.set(type, docListeners.get(type).filter((f) => f !== fn));
    },
    dispatch(type, evt = {}) {
      const e = {
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
        ...evt,
      };
      (docListeners.get(type) || []).forEach((fn) => fn(e));
      return e;
    },
  };
  documentElement._ownerDoc = doc;
  body._ownerDoc = doc;
  return { doc, byId };
}

test('Workbench Design System: DESIGN.md, self-hosted OFL fonts, 5 OKLCH studio themes, and CSS floor guardrails', () => {
  const designMd = fs.readFileSync(path.join(REPO_ROOT, 'DESIGN.md'), 'utf8');
  const criticalCss = fs.readFileSync(path.join(REPO_ROOT, 'static', 'critical.css'), 'utf8');
  const stylesCss = fs.readFileSync(path.join(REPO_ROOT, 'static', 'styles.css'), 'utf8');
  const html = fs.readFileSync(path.join(REPO_ROOT, 'static', 'index.html'), 'utf8');

  assert.match(designMd, /^---\n[\s\S]+?\n---/);
  for (const fontFile of ['newsreader-600.woff2', 'manrope-400.woff2', 'sora-600.woff2', 'google-sans-code-400.woff2']) {
    assert.ok(fs.existsSync(path.join(REPO_ROOT, 'static', 'fonts', fontFile)), `Missing font ${fontFile}`);
    assert.ok(criticalCss.includes(`/static/fonts/${fontFile}`), `critical.css must declare @font-face for ${fontFile}`);
  }

  for (const theme of ['cyberpunk', 'graphite', 'tokyo-night', 'warm-stone', 'nordic']) {
    if (theme !== 'cyberpunk') {
      assert.ok(criticalCss.includes(`:root[data-theme="${theme}"]`), `Missing :root[data-theme="${theme}"]`);
    }
    assert.ok(html.includes(`data-theme-choice="${theme}"`), `Missing theme selector button for ${theme}`);
    assert.ok(html.includes(`id="btn-theme-${theme}"`), `Missing theme button id for ${theme}`);
  }

  assert.doesNotMatch(criticalCss, /body\[data-theme=/);
  assert.doesNotMatch(stylesCss, /body\[data-theme=/);
  assert.doesNotMatch(stylesCss, /backdrop-filter:\s*blur/i);
  assert.doesNotMatch(stylesCss, /overflow-x:\s*hidden/i);
  assert.doesNotMatch(stylesCss, /transition:\s*all\b/i);
  assert.match(html, /class="tp-masthead"/);
  assert.match(html, /class="tp-player-bar"/);
  assert.match(html, /id="left-archive-drawer"/);
  assert.match(html, /id="right-producer-drawer"/);
  assert.match(html, /id="system-provenance-drawer"[^>]*class="[^"]*\bhidden\b/);
  assert.match(html, /id="audio-scrubber"/);
  assert.match(html, /id="regenerate-audio-btn"/);
  assert.match(html, /id="chapter-rundown-list"/);
  assert.doesNotMatch(html, />Re-voice</, 'Mobile-only Re-voice duplicate span must be absent for 1.00 copy parity');
  assert.ok(
    html.indexOf('id="system-provenance-drawer"') < html.indexOf('id="ep-legacy-status"'),
    '#ep-legacy-status must live inside #system-provenance-drawer off the primary canvas'
  );
  assert.match(criticalCss, /details\.theme-dropdown:not\(\[open\]\)/);
  assert.match(criticalCss, /\.hidden\s*\*/);
  for (const dom of ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov']) {
    assert.match(html, new RegExp(`id="tab-btn-${dom}"[^>]*aria-controls="content-${dom}"|<button[^>]*aria-controls="content-${dom}"[^>]*id="tab-btn-${dom}"`));
    assert.match(html, new RegExp(`id="content-${dom}"[^>]*aria-labelledby="tab-btn-${dom}"`));
  }
});

test('Workbench Shell: 5-theme root attribute + legacy aliases, collapsible drawers, scrim sync, and Escape-dismissible Provenance inspector', () => {
  const { doc } = makeHarness();
  const workbench = doc.register('tp-workbench', 'div');
  const leftDrawer = doc.register('left-archive-drawer', 'aside');
  const rightDrawer = doc.register('right-producer-drawer', 'aside');
  const leftBtn = doc.register('toggle-left-drawer-btn', 'button');
  const rightBtn = doc.register('toggle-right-drawer-btn', 'button');
  const scrim = doc.register('workbench-drawer-scrim', 'div');
  scrim.setAttribute('data-open', 'false');
  const provDrawer = doc.register('system-provenance-drawer', 'aside', ['hidden']);
  const provBtn = doc.register('toggle-provenance-drawer-btn', 'button');
  const themeDropdown = doc.register('theme-dropdown', 'details');
  themeDropdown.setAttribute('open', '');

  const store = new Map([['techpulse-theme', 'oled']]);
  const themeSwatch = doc.register('theme-dropdown-swatch', 'span');
  const dropdownLabel = doc.register('theme-dropdown-label', 'span');
  for (const t of ['cyberpunk', 'graphite', 'tokyo-night', 'warm-stone', 'nordic']) {
    const b = doc.register(`btn-theme-${t}`, 'button');
    b.setAttribute('data-theme-choice', t);
  }
  const ctx = vm.createContext({
    console,
    document: doc,
    innerWidth: 1440,
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
    },
    Headers,
    URL,
    setTimeout,
    clearTimeout,
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'api.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'ui-bindings.js'), 'utf8'), ctx);

  // Legacy 'oled' maps to Console Graphite label/swatch & applies root data-theme on <html>
  ctx.TechPulse.api.initTheme();
  assert.equal(doc.documentElement.getAttribute('data-theme'), 'oled');
  assert.equal(dropdownLabel.textContent, 'Console Graphite');
  assert.equal(themeSwatch.className, 'studio-swatch swatch-graphite');
  assert.equal(doc.getElementById('btn-theme-graphite').getAttribute('aria-pressed'), 'true');
  assert.equal(themeDropdown.hasAttribute('open'), false);

  // Switch across all 5 studio themes + 'amber' legacy alias
  ctx.setTheme('warm-stone');
  assert.equal(doc.documentElement.getAttribute('data-theme'), 'warm-stone');
  assert.equal(dropdownLabel.textContent, 'Warm Stone Paper');
  assert.equal(doc.documentElement.classList.contains('dark'), false);
  ctx.setTheme('amber');
  assert.equal(dropdownLabel.textContent, 'Warm Stone Paper');
  assert.equal(themeSwatch.className, 'studio-swatch swatch-warm-stone');
  ctx.setTheme('nordic');
  assert.equal(doc.documentElement.getAttribute('data-theme'), 'nordic');
  assert.equal(dropdownLabel.textContent, 'Nordic Daylight');

  // Drawer collapse + re-open syncs #workbench-drawer-scrim data-open, and closeMobileDrawers resets all state
  ctx.toggleLeftDrawer();
  assert.equal(workbench.getAttribute('data-left-open'), 'false');
  assert.equal(leftBtn.getAttribute('aria-expanded'), 'false');
  ctx.toggleRightDrawer();
  assert.equal(workbench.getAttribute('data-right-open'), 'false');
  assert.equal(rightBtn.getAttribute('aria-expanded'), 'false');
  assert.equal(scrim.getAttribute('data-open'), 'false');

  ctx.toggleLeftDrawer();
  assert.equal(leftDrawer.getAttribute('data-mobile-open'), 'true');
  assert.equal(scrim.getAttribute('data-open'), 'true');
  ctx.closeMobileDrawers();
  assert.equal(scrim.getAttribute('data-open'), 'false');
  assert.equal(workbench.getAttribute('data-left-open'), 'false');
  assert.equal(workbench.getAttribute('data-right-open'), 'false');
  assert.equal(leftBtn.getAttribute('aria-expanded'), 'false');
  assert.equal(rightBtn.getAttribute('aria-expanded'), 'false');

  // Provenance drawer starts hidden, opens on toggle, respects Escape precedence when defaultPrevented, and closes on Escape
  vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'briefings.js'), 'utf8'), ctx);
  ctx.TechPulse.briefings.bindPassageDelegation();
  assert.equal(provDrawer.classList.contains('hidden'), true);
  ctx.toggleProvenanceDrawer();
  assert.equal(provDrawer.classList.contains('hidden'), false);
  assert.equal(provBtn.getAttribute('aria-expanded'), 'true');

  doc.dispatch('keydown', { key: 'Escape', defaultPrevented: true });
  assert.equal(provDrawer.classList.contains('hidden'), false, 'defaultPrevented Escape must not close drawer underneath');

  doc.dispatch('keydown', { key: 'Escape' });
  assert.equal(provDrawer.classList.contains('hidden'), true);
  assert.equal(provBtn.getAttribute('aria-expanded'), 'false');
});

test('Unified 1..N Chapter Rundown, Next Chapter wrap, Article Reader full_articles fallback, Practice Card jump, and roving tabindex', async () => {
  const { doc } = makeHarness();
  for (const id of [
    'episode-select', 'tape-shelf-list', 'remove-demo-episodes-btn', 'ep-title', 'ep-demo-badge',
    'ep-hosts', 'ep-duration-badge', 'ep-captured-date', 'ep-captured-timezone', 'ep-captured-window',
    'ep-legacy-status', 'ep-generation-status', 'ep-generation-label', 'ep-generation-detail',
    'ep-lifecycle-status', 'chat-ep-badge', 'chat-starter-chips',
    'chapter-rundown-section', 'chapter-rundown-list', 'chapter-rundown-count',
    'synced-story-kicker', 'synced-story-title', 'synced-story-summary', 'synced-story-points',
    'synced-story-actions', 'synced-story-source', 'next-chapter-btn', 'next-chapter-btn-label',
    'console-ch-counter', 'player-active-chapter', 'current-time', 'total-time', 'progress-bar',
    'audio-scrubber', 'play-btn', 'play-icon', 'pause-icon', 'equalizer', 'audio-voice-info',
    'regenerate-audio-btn', 'revoice-spinner', 'revoice-status-badge', 'chapters-list',
    'chapters-cue-status', 'saved-passages-list', 'saved-passages-count', 'up-next-card',
    'up-next-title', 'up-next-meta', 'up-next-jump-btn', 'synced-episode-feed', 'synced-feed-count',
    'synced-feed-list', 'article-reader-modal', 'article-reader-title', 'article-reader-meta',
    'article-reader-link', 'article-reader-body', 'article-reader-close-btn',
    'synced-briefing-section', 'all-domains-section', 'practice-deck-section', 'saved-passages-section',
    'fc-domain-badge', 'card-index-badge', 'fc-question', 'fc-answer', 'fc-source-cite', 'fc-publisher-link',
    'fc-inspect-passage-btn', 'fc-front-face', 'fc-back-face', 'flashcard-inner', 'fc-flip', 'fc-flip-back',
  ]) {
    const tag = id === 'episode-select' ? 'select' : (id === 'fc-answer' ? 'ul' : (id.endsWith('-btn') ? 'button' : 'div'));
    doc.register(id, tag);
  }
  for (const dom of ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov']) {
    doc.register(`content-${dom}`, 'div');
  }
  const consoleTablist = doc.register('console-tablist', 'div');
  consoleTablist.setAttribute('role', 'tablist');
  for (const key of ['synced', 'domains', 'practice', 'passages']) {
    const tab = doc.register(`console-tab-${key}`, 'button', ['bc-nav-btn']);
    tab.setAttribute('data-console-view', key);
    tab.setAttribute('role', 'tab');
    consoleTablist.appendChild(tab);
    if (key !== 'practice') doc.register(`console-view-${key}`, 'div');
  }
  const domainTablist = doc.register('domain-filter-tablist', 'div');
  domainTablist.setAttribute('role', 'tablist');
  for (const d of ['all', 'ai', 'cloud', 'sec']) {
    const tab = doc.register(`tab-btn-${d}`, 'button', ['tab-btn']);
    tab.setAttribute('data-domain-tab', d);
    tab.setAttribute('role', 'tab');
    domainTablist.appendChild(tab);
  }

  const audioEl = doc.register('native-audio', 'audio');
  audioEl.src = '/audio/ep-142.mp3';
  audioEl.paused = true;
  audioEl.currentTime = 0;
  audioEl.duration = 240;
  audioEl.readyState = 4;
  audioEl.pause = function () { this.paused = true; };
  audioEl.load = function () {};
  audioEl.play = function () { this.paused = false; return Promise.resolve(); };

  const demoEp = {
    id: 'ep-142',
    is_seed_demo: true,
    detail_loaded: true,
    title: 'Editorial Workbench Demo Episode',
    audio_url: '/audio/ep-142.mp3',
    cue_alignment_status: 'measured_aligned',
    total_seconds: 240,
    chapters: [
      { title: '1. 🤖 Agentic Guardrails in Production', domain: 'ai', seconds: 0, time: '00:00', source_url: 'https://example.com/ai', source_name: 'AI Engineering' },
      { title: 'Regional Cloud Egress Controls', domain: 'cloud', seconds: 90, time: '01:30', source_url: 'https://example.com/cloud', source_name: 'Cloud Weekly' },
      { title: 'Zero-Secret Keygate Isolation', domain: 'sec', seconds: 165, time: '02:45', source_url: 'https://example.com/sec', source_name: 'SecOps Digest' },
    ],
    takeaways: {
      ai: { title: 'Agentic Guardrails in Production', bullets: ['Deterministic policy gates enforce output contracts.'] },
      cloud: { title: 'Regional Cloud Egress Controls', bullets: ['Private VPC endpoints eliminate public NAT spend.'] },
      sec: { title: 'Zero-Secret Keygate Isolation', bullets: ['Host-level proxy keeps API secrets out of app containers.'] },
    },
    full_articles: {
      cloud: 'Paragraph one of full cloud article.\n\nParagraph two detailing private VPC endpoint routing.',
    },
    cards: [
      { domain: 'ai', question: 'Why pair agent loops with deterministic V1 gates?', answer: 'Point one on V1 gates.\nPoint two on StruQ boundaries.' },
    ],
  };

  const ctx = vm.createContext({
    console,
    document: doc,
    localStorage: { getItem: () => null, setItem: () => {} },
    Headers,
    URL,
    Promise,
    setTimeout,
    clearTimeout,
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  for (const mod of ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js']) {
    vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', mod), 'utf8'), ctx);
  }
  ctx.episodes['ep-142'] = demoEp;
  doc.register('audio-status-msg', 'div', ['hidden']);
  ctx.TechPulse.audio.bindAudioEvents();
  ctx.TechPulse.briefings.bindPassageDelegation();
  ctx.TechPulse.practice.bindPracticeEvents();
  await ctx.changeEpisode('ep-142');

  // Verify Round 2 player metadata cleanups: stripped leading number+emoji, demo hosts label, and idle error suppression
  assert.equal(doc.getElementById('player-active-chapter').textContent, 'Ch 01 · Agentic Guardrails in Production');
  assert.equal(doc.getElementById('ep-hosts').textContent, 'Marcus & Elena · Demo Briefing');
  assert.equal(doc.getElementById('audio-voice-info').textContent, 'Gemini Studio TTS');
  audioEl.dispatch('error');
  assert.equal(doc.getElementById('audio-status-msg').classList.contains('hidden'), true, 'Idle pre-play audio error must stay hidden');

  // 1. Unified 1..N rundown renders all 3 chapters in fixed 01..03 order with PLAYING badge on active row
  const rundownHtml = doc.getElementById('chapter-rundown-list').innerHTML;
  assert.equal(doc.getElementById('chapter-rundown-count').textContent, '3 chapters · Ordered 01–03');
  assert.match(rundownHtml, /PLAYING/);
  assert.match(rundownHtml, /Agentic Guardrails in Production/);
  assert.match(rundownHtml, /Regional Cloud Egress Controls/);
  assert.match(rundownHtml, /Zero-Secret Keygate Isolation/);

  // 2. Next Chapter steps 1 -> 2 -> 3 reliably and wraps Back to Ch 1
  ctx.stepNextChapter();
  await Promise.resolve();
  assert.equal(doc.getElementById('console-ch-counter').textContent, 'Ch 2 of 3');
  assert.equal(audioEl.currentTime, 90);
  assert.match(doc.getElementById('chapter-rundown-list').innerHTML, /Agentic Guardrails in Production/, 'Chapter 1 remains visible in place');

  ctx.stepNextChapter();
  await Promise.resolve();
  assert.equal(doc.getElementById('console-ch-counter').textContent, 'Ch 3 of 3');
  assert.match(doc.getElementById('next-chapter-btn-label').textContent || doc.getElementById('next-chapter-btn').textContent, /Back to Ch 1/);

  ctx.stepNextChapter();
  await Promise.resolve();
  assert.equal(doc.getElementById('console-ch-counter').textContent, 'Ch 1 of 3');
  assert.equal(audioEl.currentTime, 0);

  // 3. Demo Article Reader reads ep.full_articles['cloud'] and falls back to ep.takeaways['sec']
  await ctx.TechPulse.briefings.openArticleReader({
    episodeId: 'ep-142',
    title: 'Regional Cloud Egress Controls',
    publisherName: 'Cloud Weekly',
    publisherUrl: 'https://example.com/cloud',
    fallbackParagraphs: ['Paragraph one of full cloud article.', 'Paragraph two detailing private VPC endpoint routing.'],
  });
  assert.equal(doc.getElementById('article-reader-title').textContent, 'Regional Cloud Egress Controls');
  assert.match(collectText(doc.getElementById('article-reader-body')), /private VPC endpoint routing/);

  // 4. Practice Card jump selects the matching synthesized domain card ('sec')
  const jumped = ctx.TechPulse.practice.selectCardByDomain('sec');
  assert.equal(jumped, true);
  assert.equal(doc.getElementById('card-index-badge').textContent, 'Card 3/3', 'Synthesized 2 missing domain cards alongside 1 explicit card');

  // 5. Roving tabindex on Console View tabs (0 on active, -1 on siblings + ArrowRight focus/activation)
  ctx.switchConsoleView('synced');
  assert.equal(doc.getElementById('console-tab-synced').getAttribute('tabindex'), '0');
  assert.equal(doc.getElementById('console-tab-domains').getAttribute('tabindex'), '-1');
  assert.equal(doc.getElementById('console-tab-practice').getAttribute('tabindex'), '-1');

  doc.activeElement = doc.getElementById('console-tab-synced');
  doc.dispatch('keydown', { key: 'ArrowRight', target: doc.getElementById('console-tab-synced') });
  assert.equal(doc.getElementById('console-tab-domains').getAttribute('tabindex'), '0');
  assert.equal(doc.activeElement, doc.getElementById('console-tab-domains'));
});

test('3D Tactile Practice Flip Cards: 8-domain synthesis, preserve-3d aria-hidden/inert faces without .hidden, bullet list, and Space flip', () => {
  const { doc } = makeHarness();
  const practiceSection = doc.register('practice-deck-section', 'div');
  const inner = doc.register('flashcard-inner', 'div');
  practiceSection.appendChild(inner);
  for (const id of [
    'fc-domain-badge', 'card-index-badge', 'fc-question', 'fc-source-cite', 'fc-publisher-link',
    'fc-inspect-passage-btn', 'fc-front-face', 'fc-back-face', 'fc-flip', 'fc-flip-back',
  ]) {
    doc.register(id, id.startsWith('fc-flip') ? 'button' : 'div');
  }
  const fcAnswer = doc.register('fc-answer', 'ul');

  const domains = ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
  const takeaways = {};
  domains.forEach((d, idx) => {
    takeaways[d] = {
      title: `Domain ${idx + 1} Architecture Signal`,
      bullets: [`First grounded point for ${d}.`, `Second grounded talking point for ${d}.`],
    };
  });
  const ep8 = {
    id: 'ep-142',
    is_seed_demo: true,
    takeaways,
    flashcards: [
      { domain: 'ai', question: 'How do V1 perception probes prevent visual regressions?', answer: '- Computed contrast probe\n- Focus outline probe\n- Element occlusion check' },
    ],
  };

  const ctx = vm.createContext({ console, document: doc, Headers, URL });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'api.js'), 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', 'practice.js'), 'utf8'), ctx);
  ctx.TechPulse.practice.bindPracticeEvents();
  ctx.TechPulse.practice.setEpisodeCards(ep8);

  assert.equal(doc.getElementById('card-index-badge').textContent, 'Card 1/8');
  assert.equal(fcAnswer.children.length, 3, 'Talking points split cleanly into 3 <li> items');
  assert.equal(fcAnswer.children[0].tagName, 'LI');
  assert.equal(fcAnswer.children[0].textContent, 'Computed contrast probe');

  const front = doc.getElementById('fc-front-face');
  const back = doc.getElementById('fc-back-face');

  assert.equal(front.classList.contains('hidden'), false);
  assert.equal(back.classList.contains('hidden'), false);
  assert.equal(front.getAttribute('aria-hidden'), 'false');
  assert.equal(back.getAttribute('aria-hidden'), 'true');
  assert.equal(back.inert, true);

  // Flip via Space key inside practice deck section
  doc.activeElement = inner;
  doc.dispatch('keydown', { key: ' ', code: 'Space', target: inner });
  assert.equal(inner.classList.contains('is-flipped'), true);
  assert.equal(front.getAttribute('aria-hidden'), 'true');
  assert.equal(front.inert, true);
  assert.equal(back.getAttribute('aria-hidden'), 'false');
  assert.equal(back.inert, false);
  assert.equal(front.classList.contains('hidden'), false, 'Front face never uses display:none .hidden during 3D flip');
});

test('Producer AI Chat: 100% DOM-only Markdown renderer (innerHTML === ""), hides empty evidence/interpretation, renders Uncertainty footer', async () => {
  const { doc } = makeHarness();
  const chatMessages = doc.register('chat-messages', 'div');
  for (const id of [
    'chat-form', 'chat-input', 'chat-send-btn', 'chat-stop-btn', 'chat-retry-btn',
    'chat-clear-btn', 'chat-status-banner', 'chat-activity-timeline', 'chat-activity-panel',
    'chat-activity-toggle', 'chat-ep-badge',
  ]) {
    doc.register(id, id === 'chat-input' ? 'input' : (id === 'chat-form' ? 'form' : 'div'));
  }

  let postChatCalls = 0;
  const turnReply = {
    episode_id: 'ep-143',
    completed_turns: [{
      turn_id: 't-1',
      question: 'Summarize the keygate architecture.',
      status: 'completed',
      answer: 'Here is the **Zero-Secret** breakdown:\n\n- Host daemon owns `GEMINI_API_KEY`\n- App container calls *loopback* proxy\n\n```bash\ncurl http://127.0.0.1:4190/health\n```',
      answer_explanation: {
        evidence_support: [],
        interpretation: '',
        uncertainty: 'Latency under burst load was not measured in this episode.',
      },
      citations: [],
    }],
    attempts: [],
    events: [],
  };

  const ctx = vm.createContext({
    console,
    document: doc,
    localStorage: { getItem: (k) => (k === 'techpulse_api_key' ? 'test-key' : null), setItem: () => {} },
    fetch: async (url, init = {}) => {
      if (String(url).endsWith('/api/chat') && (init.method || 'GET').toUpperCase() === 'POST') {
        postChatCalls += 1;
        const postPayload = {
          outcome: 'complete',
          turn: {
            turn_id: 't-2',
            question: 'Follow-up check',
            answer: 'Single submit verified.',
            answer_explanation: { evidence_support: [], interpretation: '', uncertainty: '' },
            citations: [],
          },
        };
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          text: async () => JSON.stringify(postPayload),
          json: async () => postPayload,
        };
      }
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'application/json' }),
        text: async () => JSON.stringify(turnReply),
        json: async () => turnReply,
      };
    },
    AbortController,
    Headers,
    URL,
    crypto: { randomUUID: () => 'uuid-1' },
    Promise,
    setTimeout,
    clearTimeout,
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  for (const mod of ['api.js', 'episodes.js', 'chat.js', 'ui-bindings.js']) {
    vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', mod), 'utf8'), ctx);
  }
  ctx.TechPulse.chat.initChat();
  ctx.episodes['ep-143'] = { id: 'ep-143', detail_loaded: true, title: 'Managed Episode', chapters: [] };
  await ctx.changeEpisode('ep-143');
  await new Promise((r) => setTimeout(r, 15));

  function collectInnerHtml(node) {
    let acc = node.innerHTML || '';
    for (const ch of node.children || []) acc += collectInnerHtml(ch);
    return acc;
  }
  assert.equal(collectInnerHtml(chatMessages).trim(), '');

  assert.ok(chatMessages.querySelector('strong'), 'Expected <strong> element');
  assert.equal(chatMessages.querySelector('strong').textContent, 'Zero-Secret');
  assert.ok(chatMessages.querySelector('ul'), 'Expected <ul> element');
  assert.ok(chatMessages.querySelector('pre'), 'Expected <pre> fenced code block');

  const renderedText = collectText(chatMessages);
  assert.doesNotMatch(renderedText, /Saved evidence:/, 'Empty saved_evidence block must stay hidden');
  assert.doesNotMatch(renderedText, /TechPulse interpretation:/, 'Empty interpretation block must stay hidden');
  assert.match(renderedText, /Uncertainty: Latency under burst load was not measured/);

  // Verify single #chat-form submit listener (no duplicate ui-bindings.js firing or false "already in flight" banner)
  doc.getElementById('chat-input').value = 'Follow-up check';
  doc.getElementById('chat-form').dispatch('submit');
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(postChatCalls, 1, 'chat-form submit must fire POST /api/chat exactly once');
  assert.doesNotMatch(doc.getElementById('chat-status-banner').textContent, /already in flight/i);
});

test('Studio Audio Re-Voicing & Demo Purge: mediaUrl ?v=v2, demo guard + purge endpoint, and managed 202 revoice hot-swap', async () => {
  const { doc } = makeHarness();
  for (const id of [
    'episode-select', 'tape-shelf-list', 'remove-demo-episodes-btn', 'ep-demo-badge', 'ep-title',
    'ep-hosts', 'audio-voice-info', 'ep-generation-status', 'ep-generation-label',
    'ep-generation-detail', 'ep-lifecycle-status', 'ep-captured-window', 'regenerate-audio-btn',
    'revoice-spinner', 'revoice-status-badge', 'audio-scrubber', 'progress-bar', 'current-time',
    'total-time', 'play-btn', 'play-icon', 'pause-icon', 'equalizer', 'chapters-list',
    'chapters-cue-status', 'console-ch-counter', 'player-active-chapter', 'next-chapter-btn',
  ]) {
    doc.register(id, id === 'episode-select' ? 'select' : (id.endsWith('-btn') ? 'button' : 'div'));
  }
  const audioEl = doc.register('native-audio', 'audio');
  audioEl.src = '/audio/ep-143.mp3';
  audioEl.paused = false;
  audioEl.currentTime = 42;
  audioEl.duration = 200;
  audioEl.readyState = 4;
  audioEl.pause = function () { this.paused = true; };
  audioEl.load = function () {};
  audioEl.play = function () { this.paused = false; return Promise.resolve(); };

  const calls = [];
  let revoicePolls = 0;
  let failPollNetwork = false;
  let purged = false;
  const demoEp = { id: 'ep-142', is_seed_demo: true, detail_loaded: true, title: 'Seed Demo Briefing', audio_url: '/audio/ep-142.mp3', chapters: [] };
  const liveEp = {
    id: 'ep-143',
    schema: 'techpulse-managed-episode-v1',
    is_managed: true,
    is_seed_demo: false,
    detail_loaded: true,
    title: 'Live Managed Briefing',
    audio_url: '/audio/ep-143.mp3',
    cue_alignment_status: 'measured_aligned',
    total_seconds: 200,
    voiceover: { label: 'Marcus & Elena · Gemini Studio TTS (Puck & Kore)' },
    generation_provenance: { schema_version: 2, episode_mode: 'single_presenter_scripted', evidence_store_used: true },
    chapters: [{ title: 'Live Chapter 1', seconds: 0, time: '00:00' }],
  };

  const jsonResp = (status, obj) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    text: async () => JSON.stringify(obj),
    json: async () => obj,
  });

  const ctx = vm.createContext({
    console,
    document: doc,
    localStorage: { getItem: (k) => (k === 'techpulse_api_key' ? 'test-key' : null), setItem: () => {} },
    fetch: async (url, init = {}) => {
      const u = String(url);
      calls.push({ url: u, method: init.method || 'GET' });
      if (u.endsWith('/api/episodes/demo-seed/purge')) {
        purged = true;
        return jsonResp(200, { purged: ['ep-142'] });
      }
      if (u.endsWith('/api/episodes')) {
        return jsonResp(200, { episodes: purged ? [liveEp] : [demoEp, liveEp] });
      }
      if (u.endsWith('/api/episodes/ep-143') || u.endsWith('/api/episodes/ep-142')) {
        return jsonResp(200, u.endsWith('ep-143') ? liveEp : demoEp);
      }
      if (u.endsWith('/api/episodes/ep-143/revoice')) {
        return jsonResp(202, { status: 'running', version: 'v2' });
      }
      if (u.endsWith('/api/episodes/ep-143/revoice/status')) {
        if (failPollNetwork) throw new Error('network_down');
        revoicePolls += 1;
        return jsonResp(200, {
          status: 'completed',
          version: 'v2',
          audio_url: '/audio/ep-143.mp3?v=v2',
          total_seconds: 215,
          cue_alignment_status: 'measured_aligned',
          voiceover: { label: 'Marcus & Elena · Gemini Studio TTS v2', version: 'v2' },
          chapters: [{ title: 'Live Chapter 1 (v2)', seconds: 0, time: '00:00' }],
        });
      }
      return jsonResp(200, {});
    },
    Headers,
    URL,
    Promise,
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout: () => {},
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  for (const mod of ['api.js', 'audio.js', 'episodes.js']) {
    vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', mod), 'utf8'), ctx);
  }

  // mediaUrl allows versioned ?v=v2 query while rejecting traversal
  assert.equal(ctx.TechPulse.audio.mediaUrl('/audio/ep-143.mp3?v=v2'), '/audio/ep-143.mp3?v=v2');
  assert.equal(ctx.TechPulse.audio.mediaUrl('/audio/../ep-143.mp3?v=v2'), '');

  // Load initial list containing [DEMO] + live episode
  await ctx.loadEpisodesFromBackend();
  assert.equal(doc.getElementById('remove-demo-episodes-btn').classList.contains('hidden'), false);
  assert.match(collectText(doc.getElementById('tape-shelf-list')), /\[DEMO\]/);
  assert.equal(doc.getElementById('regenerate-audio-btn').disabled, true);
  assert.match(doc.getElementById('regenerate-audio-btn').getAttribute('title'), /Demo episode/);
  assert.equal(doc.getElementById('revoice-status-badge').textContent, 'Demo only');

  // Purge demo episodes calls POST /api/episodes/demo-seed/purge and reloads live episode ep-143
  await ctx.purgeDemoEpisodes();
  assert.ok(calls.some((c) => c.method === 'POST' && c.url.endsWith('/api/episodes/demo-seed/purge')));
  assert.equal(doc.getElementById('remove-demo-episodes-btn').classList.contains('hidden'), true);

  // Managed episode enables Regenerate Studio Audio, posts /revoice, polls /revoice/status, and hot-swaps ?v=v2
  await ctx.changeEpisode('ep-143');
  assert.equal(doc.getElementById('regenerate-audio-btn').disabled, false);
  await ctx.regenerateEpisodeAudio();
  await ctx.TechPulse.audio.pollRevoiceStatusOnce('ep-143');
  assert.ok(revoicePolls >= 1);
  assert.equal(audioEl.src, '/audio/ep-143.mp3?v=v2');
  assert.equal(doc.getElementById('audio-voice-info').textContent, 'Marcus & Elena · Gemini Studio TTS v2');

  // Poll network error resets button/spinner with 'Re-voice status unreachable' caption
  failPollNetwork = true;
  await ctx.TechPulse.audio.pollRevoiceStatusOnce('ep-143');
  assert.equal(doc.getElementById('regenerate-audio-btn').disabled, false);
  assert.equal(doc.getElementById('revoice-spinner').classList.contains('hidden'), true);
  assert.equal(doc.getElementById('revoice-status-badge').textContent, 'Re-voice status unreachable');
});

test('Dockge-Style Welcome Setup, Keygate Zero-Secret Settings, Host Voices PUT /api/settings, and Asia/Singapore Funnel Readiness', async () => {
  const { doc } = makeHarness();
  for (const id of [
    'auth-modal', 'auth-modal-title', 'auth-modal-status', 'auth-status-btn', 'auth-transport-warning',
    'auth-setup-panel', 'auth-login-panel', 'auth-session-panel', 'auth-setup-bootstrap-row',
    'auth-setup-bootstrap-token', 'auth-setup-username', 'auth-setup-password', 'auth-setup-submit',
    'settings-modal', 'setting-voice-male', 'setting-voice-female', 'setting-retention', 'setting-model',
    'setting-model-status-label', 'settings-model-registry', 'setting-cron', 'setting-timezone',
    'settings-effective-schedule-status', 'setting-init-row', 'setting-initialization',
    'settings-status-msg', 'settings-providers-msg', 'storage-stats-badge', 'storage-stats-detail',
    'storage-bytes-by-class', 'settings-lifecycle-status', 'keygate-managed-card',
    'legacy-provider-keys-container', 'providers-mode-caption', 'keygate-gemini-test-btn',
    'keygate-openrouter-test-btn', 'provider-gemini-status', 'provider-openrouter-status',
    'live-status-badge', 'source-health', 'source-health-stages', 'source-health-latest',
    'source-health-historical', 'latest-check-banner', 'manual-run-btn', 'manual-run-label',
    'manual-run-spinner', 'cancel-run-btn', 'ingestion-funnel-summary',
  ]) {
    const tag = id.startsWith('setting-voice') || id === 'setting-retention' || id === 'setting-model' || id === 'setting-initialization'
      ? 'select'
      : (id.includes('input') || id.includes('username') || id.includes('password') || id.includes('token') || id === 'setting-cron' || id === 'setting-timezone' ? 'input' : 'div');
    const classes = ['auth-modal', 'auth-setup-panel', 'auth-login-panel', 'auth-session-panel', 'keygate-managed-card', 'manual-run-spinner'].includes(id)
      ? ['hidden']
      : [];
    doc.register(id, tag, classes);
  }

  let savedMethod = '';
  let savedBody = null;
  let setupPayload = null;
  let setupDone = false;

  const jsonResp = (status, obj) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    text: async () => JSON.stringify(obj),
    json: async () => obj,
  });

  const ctx = vm.createContext({
    console,
    document: doc,
    localStorage: { getItem: (k) => (k === 'techpulse_api_key' ? 'test-key' : null), setItem: () => {} },
    Intl,
    Date,
    fetch: async (url, init = {}) => {
      const u = String(url);
      const method = init.method || 'GET';
      if (u.endsWith('/auth/status')) {
        return jsonResp(200, setupDone ? {
          auth_ready: true,
          security_acceptance_active: true,
          account_present: true,
          account_configured: true,
          authenticated: true,
          username: 'admin',
          csrf_token: 'csrf-123',
          setup_open: false,
          bootstrap_token_required: false,
        } : {
          auth_ready: true,
          security_acceptance_active: true,
          account_present: false,
          authenticated: false,
          setup_open: true,
          bootstrap_token_required: false,
        });
      }
      if (u.endsWith('/auth/setup') && method === 'POST') {
        setupPayload = JSON.parse(init.body);
        setupDone = true;
        return jsonResp(200, { authenticated: true, account_present: true, username: 'admin', csrf_token: 'csrf-123' });
      }
      if (u.endsWith('/api/settings') && method === 'GET') {
        return jsonResp(200, {
          initialized: true,
          revision: 3,
          available_studio_voices: ['Puck', 'Charon', 'Kore', 'Aoede'],
          config: {
            max_episodes_retained: 14,
            cron_schedule: '0 7 * * *',
            timezone_id: 'Asia/Singapore',
            chat_model: 'gemini-3.6-flash',
            voice_male: 'Puck',
            voice_female: 'Kore',
          },
          providers: {
            keygate_managed: true,
            gemini: { source: 'keygate', state: 'ready', usable: true },
            openrouter: { source: 'keygate', state: 'ready', usable: true },
          },
        });
      }
      if (u.endsWith('/api/settings') && (method === 'PUT' || method === 'POST')) {
        savedMethod = method;
        savedBody = JSON.parse(init.body);
        return jsonResp(200, {
          initialized: true,
          revision: 4,
          available_studio_voices: ['Puck', 'Charon', 'Kore', 'Aoede'],
          config: savedBody.config,
        });
      }
      if (u.endsWith('/api/storage/stats')) {
        return jsonResp(200, { episode_count: 2, total_mb: 12.4 });
      }
      if (u.endsWith('/api/refresh/status')) {
        return jsonResp(200, {
          running: false,
          stage: 'completed',
          completed_at: '2026-12-28T06:00:00Z',
          funnel: { discovered: 42, admitted: 14, synthesized: 8 },
        });
      }
      return jsonResp(200, {});
    },
    Headers,
    URL,
    Promise,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  for (const mod of ['api.js', 'auth.js', 'settings.js', 'health.js']) {
    vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', mod), 'utf8'), ctx);
  }

  // 1. First-boot Welcome Admin Setup auto-opens #auth-modal on #auth-setup-panel and hides bootstrap token row
  await ctx.TechPulse.auth.initAuth();
  assert.equal(doc.getElementById('auth-modal').classList.contains('hidden'), false);
  assert.equal(doc.getElementById('auth-setup-panel').classList.contains('hidden'), false);
  assert.equal(doc.getElementById('auth-setup-bootstrap-row').classList.contains('hidden'), true);
  assert.match(doc.getElementById('auth-modal-title').textContent, /Create Admin Account/i);

  doc.getElementById('auth-setup-username').value = 'admin';
  doc.getElementById('auth-setup-password').value = 'correct-horse-battery-staple';
  await ctx.TechPulse.auth.submitSetup();
  assert.deepEqual(setupPayload, {
    bootstrap_token: '',
    username: 'admin',
    password: 'correct-horse-battery-staple',
  });

  // 2. Settings loads voice dropdowns, displays Keygate Zero-Secret Mode card, hides raw key inputs, and saves via PUT
  await ctx.openSettingsModal();
  assert.equal(doc.getElementById('keygate-managed-card').classList.contains('hidden'), false);
  assert.equal(doc.getElementById('legacy-provider-keys-container').classList.contains('hidden'), true);
  assert.equal(doc.getElementById('setting-voice-male').options.length, 4);
  assert.equal(doc.getElementById('setting-voice-male').value, 'Puck');
  assert.equal(doc.getElementById('setting-voice-female').value, 'Kore');

  doc.getElementById('setting-voice-male').value = 'Charon';
  doc.getElementById('setting-voice-female').value = 'Aoede';
  await ctx.saveSettings();
  assert.equal(savedMethod, 'PUT');
  assert.equal(savedBody.config.voice_male, 'Charon');
  assert.equal(savedBody.config.voice_female, 'Aoede');

  // 3. Health readiness formats Asia/Singapore timestamps and Discovered -> Admitted -> Synthesized funnel
  await ctx.pollRefreshStatus({ skipHealthzRefresh: true });
  assert.equal(doc.getElementById('manual-run-label').textContent, 'Generate Episode · Run');
  assert.equal(
    ctx.TechPulse.health.formatFunnelSummary(null, { funnel: { discovered: 42, admitted: 14, synthesized: 8 } }),
    'Discovered (42) -> Admitted (14) -> Synthesized (8)'
  );
  assert.match(ctx.TechPulse.health.formatSingaporeTimestamp('2026-12-28T06:00:00Z'), /SGT/);
});

test('Round 3 Polish: synchronous Frame-1 hydration from #tp-initial-state, non-duplicated chat empty state, Auth Pending badge, and static mobile player bar', () => {
  const html = fs.readFileSync(path.join(REPO_ROOT, 'static', 'index.html'), 'utf8');
  const stylesCss = fs.readFileSync(path.join(REPO_ROOT, 'static', 'styles.css'), 'utf8');
  assert.match(html, /id="auth-status-badge">Auth Pending</);
  assert.match(stylesCss, /1023\.98px\)\{\.tp-player-bar\{position:static/);
  assert.doesNotMatch(stylesCss, /\.tp-player-bar\{position:sticky/);

  const { doc } = makeHarness();
  for (const id of [
    'live-status-badge', 'live-status-text', 'auth-status-badge', 'auth-modal', 'auth-modal-status', 'auth-setup-panel',
    'auth-login-panel', 'auth-session-panel', 'auth-setup-bootstrap-row', 'episode-select',
    'tape-shelf-list', 'remove-demo-episodes-btn', 'ep-title', 'ep-demo-badge', 'ep-hosts',
    'ep-duration-badge', 'ep-captured-date', 'ep-captured-timezone', 'ep-captured-window',
    'ep-legacy-status', 'ep-generation-status', 'ep-generation-label', 'ep-generation-detail',
    'ep-lifecycle-status', 'chapter-rundown-section', 'chapter-rundown-list', 'chapter-rundown-count',
    'synced-story-kicker', 'synced-story-title', 'synced-story-summary', 'synced-story-points',
    'synced-story-actions', 'synced-story-source', 'next-chapter-btn', 'next-chapter-btn-label',
    'console-ch-counter', 'player-active-chapter', 'audio-voice-info', 'audio-status-msg',
    'current-time', 'total-time', 'progress-bar', 'audio-scrubber', 'play-btn', 'play-icon',
    'pause-icon', 'regenerate-audio-btn', 'revoice-spinner', 'revoice-status-badge', 'chapters-list',
    'chapters-cue-status', 'fc-domain-badge', 'card-index-badge', 'fc-question', 'fc-answer',
    'fc-front-face', 'fc-back-face', 'flashcard-inner', 'fc-flip', 'fc-flip-back',
    'chat-ep-badge', 'chat-starter-chips', 'chat-messages', 'chat-form', 'chat-input',
    'chat-send-btn', 'chat-stop-btn', 'chat-retry-btn', 'chat-clear-btn', 'chat-status-banner',
    'source-health-summary', 'source-health-time', 'source-health-body', 'source-health-note',
    'source-health-stages', 'source-health-latest', 'source-health-historical', 'source-health-details',
    'latest-check-banner',
  ]) {
    const tag = id === 'episode-select' ? 'select' : (id === 'fc-answer' ? 'ul' : (id === 'chat-input' ? 'input' : 'div'));
    const classes = ['auth-modal', 'auth-setup-panel', 'auth-login-panel', 'auth-session-panel', 'audio-status-msg'].includes(id)
      ? ['hidden']
      : [];
    doc.register(id, tag, classes);
  }
  const audioEl = doc.register('native-audio', 'audio');
  audioEl.paused = true;
  audioEl.pause = function () { this.paused = true; };
  audioEl.load = function () {};
  audioEl.play = function () { this.paused = false; return Promise.resolve(); };

  const bootScript = doc.register('tp-initial-state', 'script');
  bootScript.setAttribute('type', 'application/json');
  bootScript.textContent = JSON.stringify({
    health_ready: true,
    auth_status: {
      auth_ready: true,
      security_acceptance_active: true,
      account_present: true,
      account_configured: true,
      authenticated: true,
      username: 'aaron',
      csrf_token: 'csrf-boot',
      setup_open: false,
      bootstrap_token_required: false,
    },
    episodes: [{
      id: 'ep-142',
      episode_number: 142,
      is_seed_demo: true,
      detail_loaded: true,
      title: 'Frame-1 Synchronous Briefing',
      duration: '08:46',
      audio_url: '/audio/ep-142.mp3',
      cue_alignment_status: 'measured_aligned',
      total_seconds: 526,
      chapters: [
        { title: '1. 🤖 AI Routing Contracts', domain: 'ai', seconds: 0, time: '00:00', source_url: 'https://example.com/ai' },
        { title: '2. Zero-Secret Keygate', domain: 'sec', seconds: 120, time: '02:00', source_url: 'https://example.com/sec' },
      ],
      takeaways: {
        ai: { title: 'AI Routing Contracts', bullets: ['Deterministic V1 probes catch layout drift.'] },
        sec: { title: 'Zero-Secret Keygate', bullets: ['Host daemon isolates credentials.'] },
      },
      flashcards: [
        { domain: 'ai', question: 'Why hydrate synchronously on Frame 1?', answer: '- Zero loading flash before window.load' },
      ],
    }],
  });

  // Never-resolving fetch proves 100% of Frame-1 hydration happens synchronously without awaiting network I/O
  const ctx = vm.createContext({
    console,
    document: doc,
    localStorage: { getItem: () => null, setItem: () => {} },
    fetch: () => new Promise(() => {}),
    AbortController,
    Headers,
    URL,
    Promise,
    setTimeout: () => 1,
    clearTimeout: () => {},
  });
  ctx.window = ctx;
  ctx.globalThis = ctx;
  for (const mod of ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'chat.js', 'auth.js', 'settings.js', 'health.js']) {
    vm.runInContext(fs.readFileSync(path.join(REPO_ROOT, 'static', 'js', mod), 'utf8'), ctx);
  }

  // Test non-duplicated empty chat state first
  ctx.TechPulse.chat.onEpisodeCleared('No episode selected.');
  assert.doesNotMatch(collectText(doc.getElementById('chat-messages')), /No episode selected\.\s*No episode selected\./);

  // Invoke initApp() WITHOUT awaiting — inspect DOM immediately on synchronous return!
  ctx.TechPulse.episodes.initApp();

  assert.equal(doc.getElementById('live-status-badge').getAttribute('data-state'), 'ready');
  assert.equal(doc.getElementById('live-status-text').textContent, 'READY');
  assert.match(doc.getElementById('auth-status-badge').textContent, /aaron/i);
  assert.equal(doc.getElementById('ep-title').textContent, 'Frame-1 Synchronous Briefing');
  assert.equal(doc.getElementById('chapter-rundown-count').textContent, '2 chapters · Ordered 01–02');
  assert.equal(doc.getElementById('card-index-badge').textContent, 'Card 1/2');
  assert.equal(doc.getElementById('chat-ep-badge').textContent, 'Episode #142 (ep-142)');
  assert.equal(collectText(doc.getElementById('chat-messages')), 'Ask a grounded question about ep-142 saved articles.');
});
