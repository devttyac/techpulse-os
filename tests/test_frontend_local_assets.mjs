import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const pkg = JSON.parse(readFileSync(new URL('../frontend/package.json', import.meta.url), 'utf8'));
const lock = JSON.parse(readFileSync(new URL('../frontend/package-lock.json', import.meta.url), 'utf8'));
const twConfigRaw = readFileSync(new URL('../frontend/tailwind.config.js', import.meta.url), 'utf8');
const stylesCss = readFileSync(new URL('../static/styles.css', import.meta.url), 'utf8');
const criticalCss = readFileSync(new URL('../static/critical.css', import.meta.url), 'utf8');
const bootstrapJs = readFileSync(new URL('../static/js/bootstrap.js', import.meta.url), 'utf8');
const uiBindingsJs = readFileSync(new URL('../static/js/ui-bindings.js', import.meta.url), 'utf8');
const apiJs = readFileSync(new URL('../static/js/api.js', import.meta.url), 'utf8');

test('TP31: pinned tailwindcss@3.4.x build manifest, lockfile, and compiled local CSS exist', () => {
  assert.match(pkg.devDependencies.tailwindcss, /^3\.4\./);
  assert.ok(lock.packages && lock.packages['node_modules/tailwindcss'], 'package-lock must pin tailwindcss');
  assert.match(lock.packages['node_modules/tailwindcss'].version, /^3\.4\./);
  assert.ok(stylesCss.length > 5000, 'compiled static/styles.css must be populated');
  assert.match(stylesCss, /\.glass-panel/);
  assert.match(stylesCss, /\.theme-card-bg/);
  assert.match(stylesCss, /400px/);
  assert.doesNotMatch(stylesCss, /https:\/\/fonts\.|https:\/\/cdn\.tailwindcss\.com/);
});

test('TP31: tailwind config keeps darkMode class, xs 400px, system font stacks, and safelist', () => {
  assert.match(twConfigRaw, /darkMode:\s*['"]class['"]/);
  assert.match(twConfigRaw, /xs:\s*['"]400px['"]/);
  assert.match(twConfigRaw, /system-ui/);
  assert.match(twConfigRaw, /ui-monospace/);
  assert.match(twConfigRaw, /safelist:/);
  assert.doesNotMatch(twConfigRaw, /Plus Jakarta Sans|JetBrains Mono/);
});

test('TP31/T83: static/index.html removes remote Tailwind/Google Fonts CDNs and loads local assets under strict CSP', () => {
  assert.doesNotMatch(html, /cdn\.tailwindcss\.com|fonts\.googleapis\.com|fonts\.gstatic\.com|Plus Jakarta Sans|JetBrains Mono/);
  assert.doesNotMatch(html, /\bon[a-z]+=/i, 'static/index.html must contain zero inline event-handler attributes');
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)/i, 'static/index.html must contain zero inline <script> blocks');
  assert.doesNotMatch(html, /<style\b/i, 'static/index.html must contain zero inline <style> blocks');
  assert.match(html, /src="\/static\/js\/bootstrap\.js"/);
  assert.match(html, /href="\/static\/critical\.css"/);
  assert.match(html, /href="\/static\/styles\.css"/);
  assert.match(html, /data-tp-asset-kind="css"/);
  for (const mod of ['api', 'episodes', 'audio', 'briefings', 'practice', 'export', 'chat', 'auth', 'settings', 'health', 'ui-bindings']) {
    assert.match(html, new RegExp(`src="/static/js/${mod}\\.js"`));
    assert.match(html, new RegExp(`data-tp-asset-name="${mod}\\.js"`));
  }
  assert.match(html, /id="asset-error-banner"/);
  assert.match(html, /<noscript>/);
  assert.match(criticalCss, /:focus-visible/);
  assert.match(criticalCss, /overflow-wrap:\s*anywhere/);
  assert.match(criticalCss, /--bg-base:/);
  assert.ok(uiBindingsJs.includes('data-tp-action'));
});

test('TP45: retired RSS, export-vault, Domain Listen, mastery/XP, chapter quota, and seed fallback are absent', () => {
  const coreFiles = [html, apiJs, ...['episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js'].map((f) =>
    readFileSync(new URL(`../static/js/${f}`, import.meta.url), 'utf8')
  )].join('\n');

  for (const forbidden of [
    '/feed.xml',
    'podcast-rss-modal',
    'openPodcastModal',
    'closePodcastModal',
    'copyModalRssLink',
    'apple-podcast-link',
    'pocket-casts-link',
    'podcast://',
    'pktc://',
    '/api/export-vault',
    'export-vault-btn',
    'exportToVault',
    'playArticleAudio',
    'domainAudioUrl',
    'Listen to Domain',
    'Interview Mastery',
    'mastery-pct',
    'mastery-bar',
    'rateRecall',
    'setting-chapters',
    'SEED_EPISODES',
    'Host A',
    'Host B',
    'GuyNeural',
    'AriaNeural',
  ]) {
    assert.ok(!coreFiles.includes(forbidden), `Retired identifier/UI must be absent: ${forbidden}`);
  }
});

test('TP31/T83: missing local CSS or JS activates #asset-error-banner truthfully without offline chat claim', () => {
  const classes = new Set(['hidden']);
  const banner = {
    id: 'asset-error-banner',
    textContent: '',
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
  };
  const context = vm.createContext({
    document: { getElementById: (id) => (id === 'asset-error-banner' ? banner : null) },
    Headers,
    URL,
  });
  context.globalThis = context;
  vm.runInContext(apiJs, context);

  context.__tpAssetError('css', '/static/styles.css');
  assert.equal(classes.has('hidden'), false);
  assert.match(banner.textContent, /stylesheet failed to load/i);

  classes.add('hidden');
  context.__tpAssetError('js', 'chat.js');
  assert.equal(classes.has('hidden'), false);
  assert.match(banner.textContent, /interactive features are unavailable/i);
  assert.doesNotMatch(banner.textContent, /offline chat works|works offline/i);
});

test('TP31/T83: external bootstrap.js activates #asset-error-banner BEFORE api.js loads and handles capture-phase error events', () => {
  const bootstrapPos = html.indexOf('src="/static/js/bootstrap.js"');
  const critCssPos = html.indexOf('href="/static/critical.css"');
  const cssLinkPos = html.indexOf('href="/static/styles.css"');
  const apiScriptPos = html.indexOf('src="/static/js/api.js"');
  assert.ok(bootstrapPos > 0 && bootstrapPos < critCssPos && critCssPos < cssLinkPos && cssLinkPos < apiScriptPos);

  const classes = new Set(['hidden']);
  const banner = {
    id: 'asset-error-banner',
    textContent: '',
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
  };
  let domReadyCb = null;
  let errorCb = null;
  let bannerAvailable = false;
  const doc = {
    getElementById: (id) => (bannerAvailable && id === 'asset-error-banner' ? banner : null),
    addEventListener: (ev, cb) => { if (ev === 'DOMContentLoaded') domReadyCb = cb; },
  };
  const context = vm.createContext({
    document: doc,
    addEventListener: (ev, cb, capture) => { if (ev === 'error' && capture === true) errorCb = cb; },
  });
  context.window = context;
  vm.runInContext(bootstrapJs, context);

  // Capture-phase CSS link error in <head> before #asset-error-banner exists
  assert.equal(typeof errorCb, 'function');
  errorCb({
    target: {
      tagName: 'LINK',
      getAttribute: (name) => ({ 'data-tp-asset-kind': 'css', 'data-tp-asset-name': '/static/styles.css' })[name] || null,
    },
  });
  assert.equal(classes.has('hidden'), true);
  bannerAvailable = true;
  assert.equal(typeof domReadyCb, 'function');
  domReadyCb();
  assert.equal(classes.has('hidden'), false);
  assert.match(banner.textContent, /stylesheet failed to load/i);

  // Capture-phase JS script error triggers banner without api.js present
  classes.add('hidden');
  errorCb({
    target: {
      tagName: 'SCRIPT',
      getAttribute: (name) => ({ 'data-tp-asset-kind': 'js', 'data-tp-asset-name': 'api.js' })[name] || null,
    },
  });
  assert.equal(classes.has('hidden'), false);
  assert.match(banner.textContent, /api\.js/);

  // Compiled styles.css contains --tp-styles-loaded sentinel and episodes.js checks it
  assert.match(stylesCss, /--tp-styles-loaded:\s*1/);
  const episodesJs = readFileSync(new URL('../static/js/episodes.js', import.meta.url), 'utf8');
  assert.match(episodesJs, /--tp-styles-loaded/);
});

test('UX/Security hygiene: accessible labels, <main>, Tab focus trap in TechPulse.dialog, and zero inline retry onclick', () => {
  assert.match(html, /<main\b/);
  assert.doesNotMatch(html, /placeholder:text-slate-500/);
  assert.match(html, /<button[^>]+id="fc-flip"/);
  for (const inputId of [
    'chat-input', 'auth-mfa-enroll-password', 'auth-mfa-enroll-current-code',
    'auth-mfa-verify-code', 'auth-mfa-disable-password', 'auth-mfa-disable-code',
    'provider-gemini-key-input', 'provider-openrouter-key-input', 'provider-rotate-key-version',
  ]) {
    assert.ok(html.includes(`for="${inputId}"`), `index.html must include <label for="${inputId}">`);
  }
  const briefingsJs = readFileSync(new URL('../static/js/briefings.js', import.meta.url), 'utf8');
  assert.doesNotMatch(briefingsJs, /onclick="TechPulse\.briefings\.retryBriefingJob/);
  assert.doesNotMatch(briefingsJs, /querySelector\('\[data-briefing-retry-status="/);

  // Verify TechPulse.dialog focus trap and focus restoration
  const triggerBtn = { id: 'trigger', focusCalls: 0, focus() { this.focusCalls += 1; doc.activeElement = this; } };
  const closeBtn = { id: 'close', disabled: false, classList: { contains: () => false }, getAttribute: () => null, focus() { doc.activeElement = this; } };
  const lastBtn = { id: 'last', disabled: false, classList: { contains: () => false }, getAttribute: () => null, focus() { doc.activeElement = this; } };
  const listeners = new Map();
  const modalClasses = new Set(['hidden']);
  const modalEl = {
    classList: {
      add: (c) => modalClasses.add(c),
      remove: (c) => modalClasses.delete(c),
      contains: (c) => modalClasses.has(c),
    },
    querySelectorAll: () => [closeBtn, lastBtn],
    focus() { doc.activeElement = this; },
  };
  const doc = {
    body: { id: 'body' },
    activeElement: triggerBtn,
    getElementById: () => null,
    addEventListener: (k, fn) => listeners.set(k, fn),
    removeEventListener: (k, fn) => { if (listeners.get(k) === fn) listeners.delete(k); },
  };
  const ctx = vm.createContext({ document: doc, Headers, URL });
  ctx.globalThis = ctx;
  vm.runInContext(apiJs, ctx);
  ctx.TechPulse.dialog.openModal(modalEl, { triggerEl: triggerBtn, initialFocusEl: closeBtn });
  assert.equal(modalClasses.has('hidden'), false);
  assert.equal(doc.activeElement, closeBtn);
  // Shift+Tab on first element wraps to lastBtn
  let prevented = false;
  listeners.get('keydown')({ key: 'Tab', shiftKey: true, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(doc.activeElement, lastBtn);
  // Tab on lastBtn wraps to closeBtn
  prevented = false;
  listeners.get('keydown')({ key: 'Tab', shiftKey: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(doc.activeElement, closeBtn);
  // Escape closes and restores focus to triggerBtn
  listeners.get('keydown')({ key: 'Escape', preventDefault() {} });
  assert.equal(modalClasses.has('hidden'), true);
  assert.equal(doc.activeElement, triggerBtn);
});

test('TP30/TP39/TP40: all core static/js modules exist on disk and all DOM hooks are present in index.html', () => {
  for (const f of ['api.js', 'episodes.js', 'audio.js', 'briefings.js', 'practice.js', 'export.js']) {
    assert.ok(existsSync(new URL(`../static/js/${f}`, import.meta.url)), `${f} must exist`);
  }
  const requiredIds = [
    'asset-error-banner', 'transport-warning-banner', 'diagnostic-warning-banner', 'lifecycle-audit-banner',
    'episode-select', 'ep-title', 'ep-hosts', 'ep-captured-date', 'ep-captured-timezone', 'ep-captured-window',
    'ep-effective-timezone', 'ep-generation-status', 'ep-lifecycle-status', 'native-audio', 'play-btn',
    'chapters-list', 'chapters-cue-status', 'audio-voice-info',
    'passage-viewer-modal', 'passage-modal-title', 'passage-modal-kind', 'passage-modal-version',
    'passage-modal-locator', 'passage-modal-text', 'passage-modal-context', 'passage-modal-publisher-link',
    'export-zip-btn', 'export-zip-retry-btn', 'export-zip-status',
    'chat-ep-badge', 'chat-status-banner', 'chat-activity-toggle', 'chat-activity-panel',
    'chat-activity-timeline', 'chat-provider-summary', 'chat-messages', 'chat-input', 'chat-stop-btn', 'chat-retry-btn',
    'auth-status-btn', 'auth-modal', 'auth-setup-panel', 'auth-login-panel', 'auth-mfa-step', 'auth-session-panel',
    'settings-modal', 'storage-bytes-by-class', 'settings-model-registry', 'settings-providers-section',
    'provider-gemini-status', 'provider-gemini-key-input', 'provider-openrouter-status', 'provider-rotate-key-btn',
    'source-health', 'source-health-stages', 'source-health-latest', 'source-health-historical',
    'fc-flip', 'flashcard-inner', 'fc-hypothetical-badge', 'fc-publisher-link', 'fc-prev', 'fc-next',
  ];
  for (const id of requiredIds) {
    assert.ok(html.includes(`id="${id}"`), `static/index.html must include #${id}`);
  }
});
