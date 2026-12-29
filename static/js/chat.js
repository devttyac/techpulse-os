/**
 * TechPulse OS — Selected-Episode Grounded Chat & Strict DOM-Only Markdown Renderer
 * (TP18, TP19, TP20, TP39, TP46)
 * CRITICAL INVARIANT: 100% document.createElement + .textContent — ZERO .innerHTML anywhere!
 */
(function (global) {
  'use strict';

  const NON_ANSWER_STATUSES = new Set([
    'grounding_unavailable',
    'insufficient_support',
    'clarification_required',
    'input_budget_exceeded',
    'dispatch_blocked',
    'invalid_request',
    'validation_failed',
    'failed',
    'cancelled',
    'timeout',
    'interrupted',
    'incomplete_stream',
    'transport_failure',
    'protocol_failure',
    'abnormal_finish',
    'output_cap_reached',
    'cap_breached',
    'model_mismatch',
    'auth_failure',
    'quota_failure',
    'provider_failure',
    'preflight_refused',
  ]);

  const conversationsByEpisode = new Map();
  let idCounter = 0;
  let handlersBound = false;
  let micListening = false;

  function el(id) {
    return global.document ? global.document.getElementById(id) : null;
  }

  function apiFetchFn() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.apiFetch === 'function') return tp.api.apiFetch;
    return global.apiFetch;
  }

  function safeUrlFn() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.safeUrl === 'function') return tp.api.safeUrl;
    if (typeof global.safeUrl === 'function') return global.safeUrl;
    return () => '#';
  }

  function currentEpisodeId() {
    const tp = global.TechPulse || {};
    if (tp.state && typeof tp.state.getCurrentEpisodeId === 'function') {
      return tp.state.getCurrentEpisodeId() || '';
    }
    return '';
  }

  function currentEpisode(epId) {
    const tp = global.TechPulse || {};
    if (tp.state && typeof tp.state.getEpisode === 'function') {
      return tp.state.getEpisode(epId) || null;
    }
    return null;
  }

  function nextId(prefix) {
    idCounter += 1;
    const cryptoObj = global.crypto;
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      return prefix + '-' + cryptoObj.randomUUID();
    }
    return prefix + '-' + Date.now().toString(36) + '-' + idCounter;
  }

  function ensureConversation(epId) {
    if (!conversationsByEpisode.has(epId)) {
      conversationsByEpisode.set(epId, {
        episodeId: epId,
        episode: null,
        turns: [],
        attempts: [],
        openAttempts: [],
        eventsByAttempt: {},
        activeAttemptId: '',
        activityExpanded: false,
        historyComplete: true,
        historyLoaded: false,
        historyLoading: false,
        inFlight: null,
        pendingScrollTurnId: '',
        lastRetryable: null,
        statusBanner: null,
        draftInput: '',
      });
    }
    return conversationsByEpisode.get(epId);
  }

  function clearChildren(node) {
    if (!node) return;
    node.textContent = '';
    if (typeof node.replaceChildren === 'function') {
      node.replaceChildren();
      return;
    }
    while (node.firstChild && typeof node.removeChild === 'function') {
      node.removeChild(node.firstChild);
    }
    node.textContent = '';
  }

  function setStatusBanner(text, tone) {
    const banner = el('chat-status-banner');
    if (!banner) return;
    if (!text) {
      banner.textContent = '';
      if (banner.classList) banner.classList.add('hidden');
      return;
    }
    banner.textContent = String(text);
    if (banner.classList) banner.classList.remove('hidden');
    banner.className = 'tp-status-box text-[11px] tp-wrap';
    if (typeof banner.setAttribute === 'function') {
      if (tone === 'error') banner.setAttribute('data-tone', 'err');
      else if (tone === 'info') banner.setAttribute('data-tone', 'info');
      else banner.setAttribute('data-tone', 'warn');
    }
  }

  function resolvePublisherLink(turn, ep) {
    const safe = safeUrlFn();
    if (turn && turn.publisher_link) {
      const checked = safe(turn.publisher_link);
      if (checked !== '#') return checked;
    }
    const citations = Array.isArray(turn && turn.citations) ? turn.citations : [];
    const units = ep && Array.isArray(ep.source_units) ? ep.source_units : [];
    for (const cit of citations) {
      if (!cit || typeof cit !== 'object') continue;
      if (cit.publisher_link || cit.source_url) {
        const checked = safe(cit.publisher_link || cit.source_url);
        if (checked !== '#') return checked;
      }
      const unit = units.find((u) => u && u.article_id === cit.article_id && (!cit.version_id || u.version_id === cit.version_id));
      if (unit && unit.publication && unit.publication.source_url) {
        const checked = safe(unit.publication.source_url);
        if (checked !== '#') return checked;
      }
    }
    return '#';
  }

  function renderActivityPanel(state) {
    const toggleBtn = el('chat-activity-toggle');
    const panel = el('chat-activity-panel');
    const timelineEl = el('chat-activity-timeline');
    const summaryEl = el('chat-provider-summary');

    const expanded = Boolean(state && state.activityExpanded);
    if (toggleBtn && typeof toggleBtn.setAttribute === 'function') {
      toggleBtn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    }
    if (panel && panel.classList) {
      if (expanded) panel.classList.remove('hidden');
      else panel.classList.add('hidden');
    }

    const activeId = state ? state.activeAttemptId : '';
    const rawEvents = state && activeId && Array.isArray(state.eventsByAttempt[activeId])
      ? state.eventsByAttempt[activeId].slice()
      : [];
    rawEvents.sort((a, b) => Number(a.sequence || 0) - Number(b.sequence || 0));

    if (timelineEl) {
      clearChildren(timelineEl);
      const doc = global.document;
      if (!rawEvents.length) {
        if (doc && typeof doc.createElement === 'function') {
          const li = doc.createElement('li');
          li.className = 'text-[var(--fg-muted)]';
          li.textContent = state ? 'No activity events recorded for this attempt.' : 'No episode selected.';
          timelineEl.appendChild(li);
        } else {
          timelineEl.textContent = state ? 'No activity events recorded for this attempt.' : 'No episode selected.';
        }
      } else {
        rawEvents.forEach((ev) => {
          if (!ev || typeof ev !== 'object') return;
          const label = '#' + (ev.sequence != null ? ev.sequence : '?') +
            ' [' + (ev.stage || ev.kind || 'event') + '] ' +
            (ev.status || 'ok') +
            (ev.reason ? ' — ' + ev.reason : '') +
            (ev.observed_at_utc ? ' (' + ev.observed_at_utc + ')' : '');
          if (doc && typeof doc.createElement === 'function') {
            const li = doc.createElement('li');
            li.className = 'tp-wrap';
            li.textContent = label;
            timelineEl.appendChild(li);
          }
        });
      }
    }

    if (summaryEl) {
      let summaryText = '';
      for (const ev of rawEvents) {
        if (ev && ev.kind === 'provider_summary' && typeof ev.text === 'string' && ev.text.trim()) {
          summaryText = ev.text.trim();
        }
      }
      if (!summaryText && state) {
        const activeTurn = state.turns.find((t) => t && t.attempt_id === activeId);
        if (activeTurn && typeof activeTurn.provider_summary === 'string' && activeTurn.provider_summary.trim()) {
          summaryText = activeTurn.provider_summary.trim();
        }
      }
      summaryEl.textContent = summaryText || 'No provider summary available.';
    }
  }

  function resolveCitationMeta(cit, ep) {
    if (!cit || typeof cit !== 'object') {
      return { title: '', publisher: '', sourceUrl: '', quotedSpan: '' };
    }
    const units = ep && Array.isArray(ep.source_units) ? ep.source_units : [];
    const unit = cit.article_id
      ? units.find((u) => u && u.article_id === cit.article_id && (!cit.version_id || !u.version_id || u.version_id === cit.version_id)) || null
      : null;
    const title = String(
      cit.title ||
      cit.article_title ||
      (unit && (unit.title || unit.article_title)) ||
      ''
    );
    const publisher = String(
      cit.publisher ||
      cit.publisher_name ||
      (unit && unit.publication && unit.publication.publisher) ||
      ''
    );
    const rawUrl = String(
      cit.source_url ||
      cit.publisher_link ||
      (unit && unit.publication && unit.publication.source_url) ||
      ''
    ).trim();
    const safe = safeUrlFn();
    const checkedUrl = rawUrl ? safe(rawUrl) : '#';
    const sourceUrl = checkedUrl !== '#' ? checkedUrl : '';
    const quotedSpan = String(cit.quoted_span || '');
    return { title, publisher, sourceUrl, quotedSpan };
  }

  function cleanStarterTopicTitle(raw) {
    return String(raw || '')
      .replace(/^\d+\.\s*/, '')
      .replace(/^[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\uFE0F]+\s*/u, '')
      .replace(/\s+(?:\||-|–|—)\s+[^|\-–—]{1,40}$/, '')
      .trim();
  }

  function extractGroundedEpisodeTopics(ep) {
    if (!ep || typeof ep !== 'object') return [];
    const seen = new Set();
    const topics = [];
    const addTopic = (raw) => {
      const cleaned = cleanStarterTopicTitle(raw);
      if (!cleaned) return;
      const key = cleaned.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      topics.push(cleaned);
    };

    if (Array.isArray(ep.source_units)) {
      ep.source_units.forEach((u) => {
        if (u && typeof u === 'object') addTopic(u.title || u.article_title);
      });
    }

    const tp = global.TechPulse || {};
    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    if (ep.briefings_by_domain && typeof ep.briefings_by_domain === 'object') {
      for (const dom of domainIds) {
        const jobs = ep.briefings_by_domain[dom];
        if (Array.isArray(jobs)) {
          jobs.forEach((j) => {
            if (j && typeof j === 'object') {
              addTopic((j.briefing && j.briefing.article_title) || j.article_title);
            }
          });
        }
      }
    }

    if (Array.isArray(ep.chapters)) {
      ep.chapters.forEach((ch) => {
        if (ch && typeof ch === 'object') addTopic(ch._title || ch.chapter_title || ch.title);
      });
    }

    if (ep.takeaways && typeof ep.takeaways === 'object') {
      for (const dom of domainIds) {
        const item = ep.takeaways[dom];
        if (item && typeof item.title === 'string') addTopic(item.title);
      }
    }

    return topics.slice(0, 3);
  }

  function submitChipQuestion(questionText) {
    const cleanQ = typeof questionText === 'string' ? questionText.trim() : '';
    if (!cleanQ) return false;
    const epId = currentEpisodeId();
    if (!epId || epId.toLowerCase() === 'unknown') return false;
    const state = ensureConversation(epId);
    if (state.inFlight && !state.inFlight.terminal) {
      setStatusBanner('Wait for the current response to finish before sending another question.', 'warn');
      return false;
    }
    const input = el('chat-input');
    if (input) input.value = cleanQ;
    dispatchChatRequest(epId, cleanQ, null);
    return true;
  }

  function renderStarterChips(ep) {
    const chipsEl = el('chat-starter-chips');
    if (!chipsEl) return;
    clearChildren(chipsEl);
    if (!ep || typeof ep !== 'object' || !global.document) return;

    const topics = extractGroundedEpisodeTopics(ep);
    const templates = [
      (t) => 'What saved evidence supports ' + t + '?',
      (t) => 'What are the key technical tradeoffs in ' + t + '?',
      (t) => 'Summarize the saved source findings on ' + t + '.',
    ];
    const prompts = topics.map((topic, idx) => templates[idx % templates.length](topic));

    prompts.forEach((promptText) => {
      const btn = global.document.createElement('button');
      btn.type = 'button';
      btn.className = 'tp-starter-chip';
      btn.textContent = promptText;
      if (typeof btn.addEventListener === 'function') {
        btn.addEventListener('click', () => {
          submitChipQuestion(promptText);
        });
      }
      chipsEl.appendChild(btn);
    });

    const epId = currentEpisodeId();
    const state = epId ? conversationsByEpisode.get(epId) : null;
    const hasInFlight = Boolean(state && state.inFlight && !state.inFlight.terminal);
    syncChipInFlightStates(hasInFlight, hasInFlight && state.inFlight ? state.inFlight.question : '');
  }

  function syncChipInFlightStates(hasInFlight, activeQuestion) {
    const normActive = hasInFlight && typeof activeQuestion === 'string' ? activeQuestion.trim() : '';
    const visit = (root) => {
      if (!root) return;
      if (root.tagName === 'BUTTON') {
        const cls = String(root.className || '');
        if (cls.includes('tp-starter-chip') || cls.includes('tp-followup-chip')) {
          root.disabled = Boolean(hasInFlight);
          if (typeof root.setAttribute === 'function') {
            root.setAttribute('aria-disabled', hasInFlight ? 'true' : 'false');
            const isSendingThis = Boolean(normActive && String(root.textContent || '').trim() === normActive);
            if (isSendingThis) {
              root.setAttribute('data-sending', 'true');
            } else if (typeof root.removeAttribute === 'function') {
              root.removeAttribute('data-sending');
            } else {
              root.setAttribute('data-sending', 'false');
            }
          }
        }
      }
      if (root.children && typeof root.children.length === 'number') {
        Array.from(root.children).forEach(visit);
      }
    };
    visit(el('chat-starter-chips'));
    visit(el('chat-messages'));
  }

  function createInlineCitationBadge(doc, cit, index1Based, ep) {
    const meta = resolveCitationMeta(cit, ep);
    const btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = 'tp-inline-citation tp-inspect-passage';
    btn.textContent = '[' + index1Based + ']';
    const ariaTitle = meta.title || meta.publisher || String(cit.article_id);
    btn.setAttribute(
      'aria-label',
      'Inspect cited passage ' + index1Based + (ariaTitle ? ': ' + ariaTitle : '')
    );
    const tooltip = [meta.publisher, meta.title].filter(Boolean).join(' \u2014 ') || ('Cited passage #' + index1Based);
    btn.title = tooltip;
    btn.setAttribute('title', tooltip);
    btn.setAttribute('data-citation-index', String(index1Based));
    btn.setAttribute('data-passage-article', String(cit.article_id));
    btn.setAttribute('data-passage-version', String(cit.version_id));
    btn.setAttribute('data-passage-id', String(cit.passage_id));
    btn.setAttribute('data-passage-title', meta.title);
    btn.setAttribute('data-passage-pub', meta.publisher);
    btn.setAttribute('data-passage-url', meta.sourceUrl);
    btn.setAttribute('data-passage-quote', meta.quotedSpan);
    return btn;
  }

  // Strict DOM-Only Inline Markdown & [N] Citation Tokenizer (`code`, **bold**, *italic*, [1])
  const INLINE_MD_RE = /(`[^`\n]+`|\*\*[^*\n]+\*\*|(?<=^|[\s(["'\u2018\u201c\u2013\u2014:-])\*\S(?:[^*\n]*\S)?\*(?=$|[\s).,!?:;"'\u2019\u201d\]\u2013\u2014-])|\[\d{1,4}\])/g;

  function appendInlineMarkdown(doc, targetEl, text, citations, ep) {
    const str = String(text == null ? '' : text);
    const inlineRe = new RegExp(INLINE_MD_RE.source, 'g');
    if (!inlineRe.test(str)) {
      targetEl.textContent = str;
      return;
    }
    inlineRe.lastIndex = 0;
    const validCits = Array.isArray(citations) ? citations : [];
    let lastIndex = 0;
    let match;
    while ((match = inlineRe.exec(str)) !== null) {
      if (match.index > lastIndex) {
        const plainSpan = doc.createElement('span');
        plainSpan.textContent = str.slice(lastIndex, match.index);
        targetEl.appendChild(plainSpan);
      }
      const token = match[0];
      if (token.startsWith('`') && token.endsWith('`')) {
        const codeEl = doc.createElement('code');
        codeEl.className = 'tp-md-code';
        codeEl.textContent = token.slice(1, -1);
        targetEl.appendChild(codeEl);
      } else if (token.startsWith('**') && token.endsWith('**')) {
        const strongEl = doc.createElement('strong');
        appendInlineMarkdown(doc, strongEl, token.slice(2, -2), validCits, ep);
        targetEl.appendChild(strongEl);
      } else if (token.startsWith('*') && token.endsWith('*')) {
        const emEl = doc.createElement('em');
        appendInlineMarkdown(doc, emEl, token.slice(1, -1), validCits, ep);
        targetEl.appendChild(emEl);
      } else if (token.startsWith('[') && token.endsWith(']')) {
        const num = Number(token.slice(1, -1));
        const cit = (Number.isInteger(num) && num >= 1 && num <= validCits.length)
          ? validCits[num - 1]
          : null;
        if (cit && cit.article_id && cit.version_id && cit.passage_id) {
          targetEl.appendChild(createInlineCitationBadge(doc, cit, num, ep));
        } else {
          const plainBracket = doc.createElement('span');
          plainBracket.textContent = token;
          targetEl.appendChild(plainBracket);
        }
      }
      lastIndex = match.index + token.length;
    }
    if (lastIndex < str.length) {
      const tailSpan = doc.createElement('span');
      tailSpan.textContent = str.slice(lastIndex);
      targetEl.appendChild(tailSpan);
    }
  }

  // Strict DOM-Only Block Markdown Renderer (<p>, <ul>, <ol>, <li>, <pre><code>, inline [N] badges)
  function renderMarkdownBlocks(doc, parent, rawText, citations, ep) {
    const body = doc.createElement('div');
    body.className = 'tp-md-body tp-wrap';
    const text = String(rawText == null ? '' : rawText);
    if (!text.trim()) {
      parent.appendChild(body);
      return;
    }
    const validCits = Array.isArray(citations) ? citations : [];

    const lines = text.split(/\r?\n/);
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        i += 1;
        continue;
      }

      // Fenced code block ```
      if (trimmed.startsWith('```')) {
        const codeLines = [];
        i += 1;
        while (i < lines.length && !lines[i].trim().startsWith('```')) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        const pre = doc.createElement('pre');
        pre.className = 'tp-md-pre';
        const code = doc.createElement('code');
        code.textContent = codeLines.join('\n');
        pre.appendChild(code);
        body.appendChild(pre);
        continue;
      }

      // Markdown heading (# .. ####)
      const headingMatch = trimmed.match(/^#{1,4}\s+(.+)$/);
      if (headingMatch) {
        const hEl = doc.createElement('h4');
        hEl.className = 'tp-md-h tp-wrap';
        appendInlineMarkdown(doc, hEl, headingMatch[1].trim(), validCits, ep);
        body.appendChild(hEl);
        i += 1;
        continue;
      }

      // Unordered list (- / * / •)
      if (/^\s*(?:[-*•])\s+\S/.test(line)) {
        const ul = doc.createElement('ul');
        ul.className = 'tp-md-ul';
        while (i < lines.length && /^\s*(?:[-*•])\s+\S/.test(lines[i])) {
          const li = doc.createElement('li');
          li.className = 'tp-wrap';
          appendInlineMarkdown(doc, li, lines[i].replace(/^\s*(?:[-*•])\s+/, ''), validCits, ep);
          ul.appendChild(li);
          i += 1;
        }
        body.appendChild(ul);
        continue;
      }

      // Ordered list (1. / 2.)
      if (/^\s*\d+\.\s+\S/.test(line)) {
        const ol = doc.createElement('ol');
        ol.className = 'tp-md-ol';
        while (i < lines.length && /^\s*\d+\.\s+\S/.test(lines[i])) {
          const li = doc.createElement('li');
          li.className = 'tp-wrap';
          appendInlineMarkdown(doc, li, lines[i].replace(/^\s*\d+\.\s+/, ''), validCits, ep);
          ol.appendChild(li);
          i += 1;
        }
        body.appendChild(ol);
        continue;
      }

      // Standard paragraph (collect consecutive plain lines)
      const paraLines = [trimmed];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() &&
        !lines[i].trim().startsWith('```') &&
        !/^#{1,4}\s+/.test(lines[i].trim()) &&
        !/^\s*(?:[-*•]|\d+\.)\s+\S/.test(lines[i])
      ) {
        paraLines.push(lines[i].trim());
        i += 1;
      }
      const p = doc.createElement('p');
      p.className = 'tp-md-p leading-relaxed tp-wrap';
      appendInlineMarkdown(doc, p, paraLines.join(' '), validCits, ep);
      body.appendChild(p);
    }

    parent.appendChild(body);
  }

  function isPlaceholderText(value) {
    if (typeof value !== 'string') return true;
    const norm = value.trim().toLowerCase();
    if (!norm) return true;
    return (
      norm.startsWith('no saved evidence') ||
      norm.startsWith('no separate techpulse interpretation') ||
      norm.startsWith('no additional uncertainty')
    );
  }

  function appendExplanationSection(doc, parent, title, bodyText, items) {
    const sec = doc.createElement('div');
    sec.className = 'tp-chat-exp-card space-y-1';
    const heading = doc.createElement('p');
    heading.className = 'text-[10px] font-mono font-bold uppercase theme-accent-text';
    heading.textContent = title;
    sec.appendChild(heading);

    if (Array.isArray(items) && items.length) {
      const ul = doc.createElement('ul');
      ul.className = 'list-disc ml-4 space-y-0.5 text-[11px] text-[var(--fg-secondary)]';
      items.forEach((line) => {
        const li = doc.createElement('li');
        li.className = 'tp-wrap';
        li.textContent = String(line);
        ul.appendChild(li);
      });
      sec.appendChild(ul);
    } else {
      const p = doc.createElement('p');
      p.className = 'text-[11px] text-[var(--fg-secondary)] tp-wrap';
      p.textContent = bodyText;
      sec.appendChild(p);
    }
    parent.appendChild(sec);
  }

  function renderTurnNode(doc, turn, ep) {
    const wrapper = doc.createElement('div');
    wrapper.className = 'space-y-2';
    wrapper.setAttribute('data-attempt-id', turn.attempt_id || turn.turn_id || '');
    wrapper.setAttribute('data-episode-id', turn.episode_id || '');

    const userBox = doc.createElement('div');
    userBox.className = 'ms-6 text-xs tp-wrap';
    userBox.textContent = turn.question || '';
    wrapper.appendChild(userBox);

    const botBox = doc.createElement('div');
    botBox.className = 'me-2 text-xs space-y-2';

    if (typeof turn.disclosure === 'string' && turn.disclosure.trim()) {
      const discP = doc.createElement('p');
      discP.className = 'tp-status-box text-[10px] font-mono tp-wrap';
      discP.setAttribute('data-tone', 'warn');
      discP.setAttribute('data-chat-disclosure', 'true');
      discP.textContent = turn.disclosure.trim();
      botBox.appendChild(discP);
    }

    const citations = Array.isArray(turn.citations) ? turn.citations : [];
    renderMarkdownBlocks(doc, botBox, turn.answer || '', citations, ep);

    const exp = turn.answer_explanation || turn.explanation || {};
    const evidenceItems = Array.isArray(exp.evidence_support)
      ? exp.evidence_support.filter((item) => typeof item === 'string' && !isPlaceholderText(item))
      : [];
    const hasInterpretation = !isPlaceholderText(exp.interpretation);
    const hasUncertainty = !isPlaceholderText(exp.uncertainty);
    const pubHref = resolvePublisherLink(turn, ep);
    const hasCitations = citations.length > 0 || pubHref !== '#';

    if (evidenceItems.length || hasInterpretation || hasUncertainty || hasCitations) {
      const expContainer = doc.createElement('div');
      expContainer.className = 'space-y-1.5 pt-2 border-t border-[var(--border-subtle)]';
      expContainer.setAttribute('data-answer-explanation', 'true');

      if (evidenceItems.length) {
        appendExplanationSection(doc, expContainer, 'Saved evidence', '', evidenceItems);
      }

      if (hasCitations) {
        const citBar = doc.createElement('div');
        citBar.className = 'flex flex-wrap items-center gap-1.5 pt-0.5';
        citations.forEach((cit, idx) => {
          if (!cit || !cit.article_id) return;
          const meta = resolveCitationMeta(cit, ep);
          if (cit.version_id && cit.passage_id) {
            const btn = doc.createElement('button');
            btn.type = 'button';
            btn.className = 'tp-inspect-passage bc-tbtn bc-tbtn-accent py-0.5 px-2 text-[10px] font-mono';
            btn.textContent = 'Inspect saved passage #' + (idx + 1);
            btn.setAttribute('data-passage-article', String(cit.article_id));
            btn.setAttribute('data-passage-version', String(cit.version_id));
            btn.setAttribute('data-passage-id', String(cit.passage_id));
            btn.setAttribute('data-passage-quote', meta.quotedSpan);
            btn.setAttribute('data-passage-title', meta.title);
            btn.setAttribute('data-passage-pub', meta.publisher);
            btn.setAttribute('data-passage-url', meta.sourceUrl);
            citBar.appendChild(btn);
            return;
          }
          const artBtn = doc.createElement('button');
          artBtn.type = 'button';
          artBtn.className = 'tp-open-cited-article bc-tbtn bc-tbtn-accent py-0.5 px-2 text-[10px] font-mono';
          artBtn.textContent = 'Read: ' + String(meta.publisher || meta.title || 'source');
          artBtn.setAttribute('data-article-id', String(cit.article_id));
          if (typeof artBtn.addEventListener === 'function') {
            artBtn.addEventListener('click', () => {
              const tpNow = global.TechPulse || {};
              if (tpNow.briefings && typeof tpNow.briefings.openArticleReader === 'function') {
                tpNow.briefings.openArticleReader({
                  episodeId: turn.episode_id || (ep && ep.id) || '',
                  articleId: String(cit.article_id),
                  title: meta.title,
                  publisher: meta.publisher,
                  sourceUrl: meta.sourceUrl,
                  triggerEl: artBtn,
                });
              }
            });
          }
          citBar.appendChild(artBtn);
        });
        if (pubHref !== '#') {
          const link = doc.createElement('a');
          link.href = pubHref;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.className = 'bc-tbtn py-0.5 px-2 text-[10px] font-mono';
          link.textContent = 'Read at publisher';
          citBar.appendChild(link);
        }
        expContainer.appendChild(citBar);
      }

      if (hasInterpretation) {
        appendExplanationSection(doc, expContainer, 'TechPulse interpretation', exp.interpretation.trim());
      }

      if (hasUncertainty) {
        const uncNote = doc.createElement('p');
        uncNote.className = 'tp-chat-uncertainty tp-wrap';
        uncNote.textContent = 'Uncertainty: ' + exp.uncertainty.trim();
        expContainer.appendChild(uncNote);
      }

      botBox.appendChild(expContainer);
    }

    const followUps = Array.isArray(turn.follow_up_questions)
      ? turn.follow_up_questions.filter((q) => typeof q === 'string' && q.trim()).map((q) => q.trim())
      : [];
    if (followUps.length) {
      const followWrap = doc.createElement('div');
      followWrap.className = 'tp-followup-chips';
      followWrap.setAttribute('role', 'group');
      followWrap.setAttribute('aria-label', 'Suggested follow-up questions');
      followUps.forEach((fq) => {
        const fBtn = doc.createElement('button');
        fBtn.type = 'button';
        fBtn.className = 'tp-followup-chip';
        fBtn.textContent = fq;
        if (typeof fBtn.addEventListener === 'function') {
          fBtn.addEventListener('click', () => {
            submitChipQuestion(fq);
          });
        }
        followWrap.appendChild(fBtn);
      });
      botBox.appendChild(followWrap);
    }

    const metaParts = [];
    if (turn.actual_provider) metaParts.push(turn.actual_provider);
    if (turn.actual_model) metaParts.push(turn.actual_model);
    if (turn.finish_reason) metaParts.push('finish=' + turn.finish_reason);
    if (turn.actual_cost_usd != null) metaParts.push('US$' + turn.actual_cost_usd);
    if (metaParts.length) {
      const metaP = doc.createElement('p');
      metaP.className = 'text-[10px] font-mono text-[var(--fg-dim)] pt-1';
      metaP.textContent = metaParts.join(' · ');
      botBox.appendChild(metaP);
    }

    wrapper.appendChild(botBox);
    return wrapper;
  }

  function renderAttemptNode(doc, attempt) {
    const card = doc.createElement('div');
    card.className = 'tp-status-box text-[11px] space-y-1';
    card.setAttribute('data-tone', 'warn');
    card.setAttribute('data-attempt-id', attempt.attempt_id || '');
    card.setAttribute('data-attempt-state', attempt.state || 'unknown');

    const title = doc.createElement('p');
    title.className = 'font-mono font-bold';
    title.textContent = 'Attempt ' + (attempt.state || 'unknown') +
      (attempt.terminal_reason ? ' (' + attempt.terminal_reason + ')' : '');
    card.appendChild(title);

    if (attempt.question) {
      const q = doc.createElement('p');
      q.className = 'text-[var(--fg-primary)] tp-wrap';
      q.textContent = 'Question: ' + attempt.question;
      card.appendChild(q);
    }
    if (attempt.detail_message) {
      const d = doc.createElement('p');
      d.className = 'text-[var(--fg-secondary)] tp-wrap';
      d.textContent = attempt.detail_message;
      card.appendChild(d);
    }
    return card;
  }

  function renderPendingTurnNode(doc, attemptMeta) {
    const wrapper = doc.createElement('div');
    wrapper.className = 'space-y-2';
    wrapper.setAttribute('data-attempt-id', (attemptMeta && attemptMeta.attemptId) || '');
    wrapper.setAttribute('data-episode-id', (attemptMeta && attemptMeta.episodeId) || '');
    wrapper.setAttribute('data-pending-turn', 'true');

    const userBox = doc.createElement('div');
    userBox.className = 'ms-6 text-xs tp-wrap';
    userBox.textContent = (attemptMeta && attemptMeta.question) || '';
    wrapper.appendChild(userBox);

    const botBox = doc.createElement('div');
    botBox.className = 'me-2 text-xs tp-chat-thinking';
    botBox.setAttribute('role', 'status');
    botBox.setAttribute('aria-live', 'polite');

    const dots = doc.createElement('span');
    dots.className = 'tp-thinking-dots';
    dots.setAttribute('aria-hidden', 'true');
    for (let d = 0; d < 3; d += 1) {
      const dot = doc.createElement('span');
      dot.className = 'tp-thinking-dot';
      dots.appendChild(dot);
    }
    botBox.appendChild(dots);

    const label = doc.createElement('span');
    label.className = 'tp-thinking-label';
    label.textContent = 'Searching saved sources...';
    botBox.appendChild(label);

    wrapper.appendChild(botBox);
    return wrapper;
  }

  function renderConversation(epId) {
    const threadEl = el('chat-messages');
    const sendBtn = el('chat-send-btn');
    const stopBtn = el('chat-stop-btn');
    const retryBtn = el('chat-retry-btn');
    const retryRow = el('chat-retry-row');

    if (!epId) {
      setStatusBanner('', 'info');
      if (sendBtn) {
        sendBtn.disabled = false;
        if (sendBtn.classList) sendBtn.classList.remove('hidden');
        if (typeof sendBtn.setAttribute === 'function') sendBtn.setAttribute('aria-busy', 'false');
      }
      if (stopBtn && stopBtn.classList) stopBtn.classList.add('hidden');
      if (retryBtn && retryBtn.classList) retryBtn.classList.add('hidden');
      if (retryRow && retryRow.classList) retryRow.classList.add('hidden');
      syncChipInFlightStates(false, '');
      renderActivityPanel(null);
      if (threadEl) {
        clearChildren(threadEl);
        threadEl.textContent = 'No episode selected. Select an episode to ask grounded questions.';
      }
      return;
    }

    const state = ensureConversation(epId);
    const ep = state.episode || currentEpisode(epId);
    const hasInFlight = Boolean(state.inFlight && !state.inFlight.terminal);
    const activeQuestion = hasInFlight && state.inFlight ? state.inFlight.question : '';

    if (sendBtn) {
      sendBtn.disabled = hasInFlight;
      if (sendBtn.classList) {
        if (hasInFlight) sendBtn.classList.add('hidden');
        else sendBtn.classList.remove('hidden');
      }
      if (typeof sendBtn.setAttribute === 'function') {
        sendBtn.setAttribute('aria-busy', hasInFlight ? 'true' : 'false');
      }
    }

    const bannerObj = state.statusBanner;
    const showBanner = Boolean(bannerObj && bannerObj.text && !(hasInFlight && bannerObj.tone === 'info'));
    setStatusBanner(showBanner ? bannerObj.text : '', bannerObj ? bannerObj.tone : 'warn');

    if (stopBtn && stopBtn.classList) {
      if (hasInFlight) stopBtn.classList.remove('hidden');
      else stopBtn.classList.add('hidden');
    }
    const showRetry = Boolean(!hasInFlight && state.lastRetryable && state.lastRetryable.episodeId === epId);
    if (retryBtn && retryBtn.classList) {
      if (showRetry) retryBtn.classList.remove('hidden');
      else retryBtn.classList.add('hidden');
    }
    if (retryRow && retryRow.classList) {
      if (showRetry) retryRow.classList.remove('hidden');
      else retryRow.classList.add('hidden');
    }

    renderActivityPanel(state);

    if (!threadEl) {
      syncChipInFlightStates(hasInFlight, activeQuestion);
      return;
    }
    clearChildren(threadEl);
    const doc = global.document;

    const nonCompleteAttempts = state.attempts.filter((a) => a && a.state && a.state !== 'complete');
    if (!state.turns.length && !nonCompleteAttempts.length && !hasInFlight) {
      const promptText = 'Ask a grounded question about ' + epId + ' saved articles.';
      if (doc && typeof doc.createElement === 'function') {
        const emptyP = doc.createElement('p');
        emptyP.className = 'text-xs text-[var(--fg-muted)] tp-wrap';
        emptyP.textContent = promptText;
        threadEl.appendChild(emptyP);
      } else {
        threadEl.textContent = promptText;
      }
      syncChipInFlightStates(false, '');
      return;
    }

    if (doc && typeof doc.createElement === 'function') {
      let newlyCompletedTurnEl = null;
      state.turns.forEach((turn) => {
        const turnEl = renderTurnNode(doc, turn, ep);
        threadEl.appendChild(turnEl);
        const tid = String((turn && (turn.turn_id || turn.attempt_id)) || '');
        if (state.pendingScrollTurnId && tid && tid === state.pendingScrollTurnId) {
          newlyCompletedTurnEl = turnEl;
        }
      });
      nonCompleteAttempts.forEach((att) => {
        threadEl.appendChild(renderAttemptNode(doc, att));
      });
      if (hasInFlight) {
        threadEl.appendChild(renderPendingTurnNode(doc, state.inFlight));
      }

      syncChipInFlightStates(hasInFlight, activeQuestion);

      if (hasInFlight) {
        if (typeof threadEl.scrollHeight === 'number') {
          threadEl.scrollTop = threadEl.scrollHeight;
        }
      } else if (newlyCompletedTurnEl) {
        state.pendingScrollTurnId = '';
        if (typeof newlyCompletedTurnEl.scrollIntoView === 'function') {
          newlyCompletedTurnEl.scrollIntoView({ block: 'start', behavior: 'smooth' });
        } else if (typeof newlyCompletedTurnEl.offsetTop === 'number') {
          threadEl.scrollTop = newlyCompletedTurnEl.offsetTop;
        } else if (typeof threadEl.scrollHeight === 'number') {
          threadEl.scrollTop = threadEl.scrollHeight;
        }
      }
    } else {
      syncChipInFlightStates(hasInFlight, activeQuestion);
    }
  }

  function mergeRestoredHistory(state, data) {
    state.historyComplete = data.history_complete !== false;
    state.historyLoaded = true;

    const restoredTurns = Array.isArray(data.completed_turns) ? data.completed_turns : [];
    const byTurnId = new Map();
    restoredTurns.forEach((t) => {
      if (t && (t.turn_id || t.attempt_id)) byTurnId.set(t.turn_id || t.attempt_id, t);
    });
    state.turns.forEach((t) => {
      const key = t && (t.turn_id || t.attempt_id);
      if (key && !byTurnId.has(key)) byTurnId.set(key, t);
    });
    state.turns = Array.from(byTurnId.values());

    const restoredAttempts = Array.isArray(data.attempts) ? data.attempts : [];
    const openAttempts = Array.isArray(data.open_attempts) ? data.open_attempts : [];
    const byAttId = new Map();
    restoredAttempts.forEach((a) => { if (a && a.attempt_id) byAttId.set(a.attempt_id, a); });
    openAttempts.forEach((a) => { if (a && a.attempt_id && !byAttId.has(a.attempt_id)) byAttId.set(a.attempt_id, a); });
    state.attempts.forEach((a) => { if (a && a.attempt_id && !byAttId.has(a.attempt_id)) byAttId.set(a.attempt_id, a); });
    state.attempts = Array.from(byAttId.values());
    state.openAttempts = openAttempts;

    const evMap = data.events_by_attempt && typeof data.events_by_attempt === 'object' ? data.events_by_attempt : {};
    for (const [aid, list] of Object.entries(evMap)) {
      if (Array.isArray(list)) state.eventsByAttempt[aid] = list.slice();
    }

    if (!state.activeAttemptId) {
      if (state.attempts.length) state.activeAttemptId = state.attempts[state.attempts.length - 1].attempt_id || '';
      else if (state.turns.length) state.activeAttemptId = state.turns[state.turns.length - 1].attempt_id || '';
    }

    if (!state.lastRetryable && state.attempts.length) {
      const latest = state.attempts[state.attempts.length - 1];
      if (
        latest &&
        latest.state &&
        latest.state !== 'complete' &&
        latest.state !== 'running' &&
        latest.state !== 'started' &&
        latest.question
      ) {
        state.lastRetryable = {
          episodeId: state.episodeId,
          question: latest.question,
          requestId: latest.request_id || nextId('req'),
          reason: latest.terminal_reason || latest.state,
        };
      }
    }

    if (!state.historyComplete) {
      state.statusBanner = {
        text: 'Chat history incomplete: one or more prior turns could not be verified against current saved evidence.',
        tone: 'warn',
      };
    }
  }

  async function loadEpisodeChatHistory(epId) {
    const state = ensureConversation(epId);
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function' || state.historyLoading) return;
    state.historyLoading = true;
    try {
      const res = await fetchApi('/api/episodes/' + encodeURIComponent(epId) + '/chat', {
        suppressErrorBanner: true,
        skipKeyPrompt: true,
        skipUnauthorizedHandler: true,
      });
      if (!res.ok) {
        state.historyLoaded = true;
        if (res.status === 409) {
          state.statusBanner = {
            text: 'Saved chat history or episode evidence is unavailable or corrupt.',
            tone: 'error',
          };
        } else if (res.status !== 404) {
          state.statusBanner = {
            text: 'Unable to load chat history (HTTP ' + res.status + ').',
            tone: 'warn',
          };
        }
        if (currentEpisodeId() === epId) renderConversation(epId);
        return;
      }
      const data = await res.json();
      if (data && typeof data === 'object') {
        mergeRestoredHistory(state, data);
      }
    } catch (e) {
      state.statusBanner = {
        text: 'Unable to load selected-episode chat history.',
        tone: 'warn',
      };
    } finally {
      state.historyLoading = false;
      if (currentEpisodeId() === epId) renderConversation(epId);
    }
  }

  function onEpisodeSelected(ep, epId) {
    if (!epId) {
      onEpisodeCleared('No episode selected.');
      return;
    }

    const input = el('chat-input');
    const prevEpId = Array.from(conversationsByEpisode.keys()).find((k) => {
      const c = conversationsByEpisode.get(k);
      return c && c.isCurrentView;
    });
    if (prevEpId && prevEpId !== epId && input) {
      const prevState = conversationsByEpisode.get(prevEpId);
      if (prevState) {
        prevState.draftInput = input.value || '';
        prevState.isCurrentView = false;
      }
    }

    const state = ensureConversation(epId);
    state.episode = ep || state.episode;
    state.isCurrentView = true;

    if (input && prevEpId && prevEpId !== epId) {
      input.value = state.draftInput || '';
    }

    const badge = el('chat-ep-badge');
    if (badge) {
      const epNum = ep && ep.episode_number ? ep.episode_number : epId.replace('ep-', '');
      badge.textContent = 'Episode #' + epNum + ' (' + epId + ')';
    }

    renderStarterChips(ep);
    renderConversation(epId);

    if (!state.historyLoaded && !state.historyLoading) {
      loadEpisodeChatHistory(epId);
    }
  }

  function onEpisodeCleared(message) {
    const badge = el('chat-ep-badge');
    if (badge) badge.textContent = 'No episode selected';
    clearChildren(el('chat-starter-chips'));
    renderConversation('');
    if (message && el('chat-messages') && !currentEpisodeId()) {
      const trimmed = String(message).trim();
      if (/^no episode selected\.?$/i.test(trimmed)) {
        el('chat-messages').textContent = 'No episode selected. Select an episode to ask grounded questions.';
      } else if (/^no episode selected\b/i.test(trimmed)) {
        el('chat-messages').textContent = trimmed;
      } else {
        el('chat-messages').textContent = 'No episode selected. ' + trimmed;
      }
    }
  }

  function recordLocalEvent(state, attemptId, stage, status, reason) {
    const list = state.eventsByAttempt[attemptId] || [];
    const nextSeq = list.length ? Math.max(...list.map((e) => Number(e.sequence || 0))) + 1 : 1;
    list.push({
      attempt_id: attemptId,
      sequence: nextSeq,
      kind: 'application_event',
      stage,
      status,
      reason: reason || '',
      observed_at_utc: new Date().toISOString(),
      text: null,
    });
    state.eventsByAttempt[attemptId] = list;
  }

  function recordFailedAttempt(state, attemptMeta, status, reason, detailMessage) {
    state.attempts.push({
      attempt_id: attemptMeta.attemptId,
      request_id: attemptMeta.requestId,
      episode_id: attemptMeta.episodeId,
      client_idempotency_key: attemptMeta.clientIdempotencyKey,
      question: attemptMeta.question,
      state: status,
      terminal_reason: reason,
      detail_message: detailMessage,
    });
    state.lastRetryable = {
      episodeId: attemptMeta.episodeId,
      question: attemptMeta.question,
      requestId: attemptMeta.requestId,
      reason,
    };
    state.statusBanner = { text: detailMessage, tone: status === 'cancelled' ? 'warn' : 'error' };
  }

  async function dispatchChatRequest(epId, question, retryMeta) {
    const state = ensureConversation(epId);
    if (state.inFlight && !state.inFlight.terminal) {
      setStatusBanner('A request for this episode is already in flight. Click Stop to cancel it first.', 'warn');
      return { ok: false, reason: 'request_in_flight' };
    }

    const requestEpisodeId = epId;
    const requestId = retryMeta && retryMeta.requestId ? retryMeta.requestId : nextId('req');
    const attemptId = nextId('att');
    const clientIdempotencyKey = nextId('idem');
    const controller = typeof global.AbortController === 'function' ? new global.AbortController() : null;

    const attemptMeta = {
      episodeId: requestEpisodeId,
      requestEpisodeId,
      requestId,
      attemptId,
      clientIdempotencyKey,
      question,
      controller,
      cancelled: false,
      terminal: false,
    };

    state.inFlight = attemptMeta;
    state.activeAttemptId = attemptId;
    state.statusBanner = null;
    state.draftInput = '';
    const liveInput = el('chat-input');
    if (
      liveInput &&
      currentEpisodeId() === requestEpisodeId &&
      String(liveInput.value || '').trim() === String(question || '').trim()
    ) {
      liveInput.value = '';
    }
    recordLocalEvent(state, attemptId, 'request_saved', 'ok', 'client_submitted');
    if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);

    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') {
      attemptMeta.terminal = true;
      state.inFlight = null;
      recordFailedAttempt(state, attemptMeta, 'failed', 'fetch_unavailable', 'Chat API client is unavailable.');
      if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
      return { ok: false, reason: 'fetch_unavailable' };
    }

    try {
      const res = await fetchApi('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          episode_id: requestEpisodeId,
          query: question,
          request_id: requestId,
          attempt_id: attemptId,
          client_idempotency_key: clientIdempotencyKey,
        }),
        signal: controller ? controller.signal : undefined,
        suppressErrorBanner: true,
      });

      if (attemptMeta.cancelled || attemptMeta.terminal) {
        return { ok: false, cancelled: true, ignoredLateReply: true };
      }

      let body = null;
      try { body = await res.json(); } catch (e) { body = null; }

      if (attemptMeta.cancelled || attemptMeta.terminal) {
        return { ok: false, cancelled: true, ignoredLateReply: true };
      }

      attemptMeta.terminal = true;
      state.inFlight = null;

      if (res.status === 401) {
        state.draftInput = question;
        const inputAfter401 = el('chat-input');
        if (inputAfter401 && currentEpisodeId() === requestEpisodeId && !String(inputAfter401.value || '').trim()) {
          inputAfter401.value = question;
        }
        recordLocalEvent(state, attemptId, 'terminal', 'failed', 'unauthorized_401');
        recordFailedAttempt(
          state,
          attemptMeta,
          'failed',
          'unauthorized',
          'Session expired or unauthorized (401). Your question has been preserved.'
        );
        if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
        return { ok: false, status: 401 };
      }

      if (res.status === 503) {
        const msg = 'AI chat disabled pending model & adapter approval';
        recordLocalEvent(state, attemptId, 'terminal', 'failed', 'chat_model_and_adapter_unapproved');
        recordFailedAttempt(state, attemptMeta, 'failed', 'adapter_unapproved', msg);
        if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
        return { ok: false, status: 503, detail: msg };
      }

      if (!res.ok) {
        const detail = body && typeof body.detail === 'string'
          ? body.detail
          : ('Chat request failed (HTTP ' + res.status + ').');
        recordLocalEvent(state, attemptId, 'terminal', 'failed', 'http_' + res.status);
        recordFailedAttempt(state, attemptMeta, 'failed', 'http_' + res.status, detail);
        if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
        return { ok: false, status: res.status, detail };
      }

      if (!body || typeof body !== 'object') {
        recordLocalEvent(state, attemptId, 'terminal', 'failed', 'invalid_response_payload');
        recordFailedAttempt(state, attemptMeta, 'failed', 'broken_stream', 'Invalid chat response payload.');
        if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
        return { ok: false, reason: 'invalid_response_payload' };
      }

      if (Array.isArray(body.events)) {
        state.eventsByAttempt[attemptId] = body.events.slice();
      } else {
        recordLocalEvent(state, attemptId, 'terminal', body.status || 'ok', body.terminal_reason || '');
      }
      if (typeof body.provider_summary === 'string' && body.provider_summary.trim()) {
        const evList = state.eventsByAttempt[attemptId] || [];
        if (!evList.some((ev) => ev && ev.kind === 'provider_summary')) {
          const nextSeq = evList.length ? Math.max(...evList.map((e) => Number(e.sequence || 0))) + 1 : 1;
          evList.push({
            attempt_id: attemptId,
            sequence: nextSeq,
            kind: 'provider_summary',
            stage: 'provider_summary',
            status: 'ok',
            reason: '',
            observed_at_utc: new Date().toISOString(),
            text: body.provider_summary.trim(),
          });
          state.eventsByAttempt[attemptId] = evList;
        }
      }

      const status = body.status || body.outcome || '';
      if (status === 'grounding_unavailable') {
        recordFailedAttempt(
          state,
          attemptMeta,
          'grounding_unavailable',
          body.reason || 'grounding_unavailable',
          body.message || 'Grounding unavailable: saved full-article evidence for this episode could not be loaded.'
        );
      } else if (status === 'insufficient_support') {
        recordFailedAttempt(
          state,
          attemptMeta,
          'insufficient_support',
          body.reason || 'insufficient_support',
          body.message || 'Insufficient support: saved episode passages do not support a verified answer.'
        );
      } else if (status === 'clarification_required') {
        recordFailedAttempt(
          state,
          attemptMeta,
          'clarification_required',
          body.reason || 'clarification_required',
          body.clarification_prompt || 'Clarification required: specify which topic or saved article in this episode you mean.'
        );
      } else if (status === 'input_budget_exceeded') {
        recordFailedAttempt(
          state,
          attemptMeta,
          'input_budget_exceeded',
          body.reason || 'input_budget_exceeded',
          body.message || 'Input budget exceeded: request exceeds the 20,000-token single-call limit.'
        );
      } else if (NON_ANSWER_STATUSES.has(status)) {
        const reason = body.terminal_reason || body.failure_reason || body.reason || status;
        recordFailedAttempt(
          state,
          attemptMeta,
          status === 'timeout' ? 'timeout' : 'failed',
          reason,
          body.message || ('Chat attempt ended (' + status + ': ' + reason + '). No partial draft was accepted.')
        );
      } else {
        const turnObj = {
          turn_id: body.turn_id || attemptId,
          attempt_id: body.attempt_id || attemptId,
          request_id: body.request_id || requestId,
          episode_id: requestEpisodeId,
          question,
          answer: body.answer || body.answer_text || '',
          answer_explanation: body.answer_explanation || body.explanation || null,
          claims: Array.isArray(body.claims) ? body.claims : [],
          citations: Array.isArray(body.citations) ? body.citations : [],
          cited_passages: Array.isArray(body.cited_passages) ? body.cited_passages : [],
          follow_up_questions: Array.isArray(body.follow_up_questions)
            ? body.follow_up_questions.filter((q) => typeof q === 'string' && q.trim()).map((q) => q.trim())
            : [],
          publisher_link: body.publisher_link || '',
          actual_provider: body.actual_provider || null,
          actual_model: body.actual_model || null,
          finish_reason: body.finish_reason || null,
          usage: body.usage || null,
          actual_cost_usd: body.actual_cost_usd != null ? body.actual_cost_usd : null,
          provider_summary: body.provider_summary || '',
          disclosure: typeof body.disclosure === 'string' ? body.disclosure : '',
        };
        state.turns.push(turnObj);
        state.pendingScrollTurnId = String(turnObj.turn_id || turnObj.attempt_id || '');
        state.attempts.push({
          attempt_id: turnObj.attempt_id,
          request_id: turnObj.request_id,
          episode_id: requestEpisodeId,
          question,
          state: 'complete',
          terminal_reason: 'validated',
        });
        state.lastRetryable = null;
        state.statusBanner = null;
        state.draftInput = '';
        const input = el('chat-input');
        if (input && currentEpisodeId() === requestEpisodeId && input.value.trim() === question.trim()) {
          input.value = '';
        }
      }

      if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
      return { ok: true, data: body };
    } catch (err) {
      if (attemptMeta.cancelled || attemptMeta.terminal) {
        return { ok: false, cancelled: true, ignoredLateReply: true };
      }
      attemptMeta.terminal = true;
      state.inFlight = null;
      const isTimeout = err && err.name === 'TimeoutError';
      const terminalState = isTimeout ? 'timeout' : 'failed';
      const reason = isTimeout ? 'provider_timeout' : 'transport_or_stream_error';
      recordLocalEvent(state, attemptId, 'terminal', terminalState, reason);
      recordFailedAttempt(
        state,
        attemptMeta,
        terminalState,
        reason,
        isTimeout
          ? 'Chat request timed out. Click Retry to resend the same question.'
          : 'Chat request failed due to network or broken stream error.'
      );
      if (currentEpisodeId() === requestEpisodeId) renderConversation(requestEpisodeId);
      return { ok: false, reason };
    }
  }

  function handleChatSubmit(event) {
    if (event && typeof event.preventDefault === 'function') event.preventDefault();
    const epId = currentEpisodeId();
    if (!epId || epId.toLowerCase() === 'unknown') {
      setStatusBanner('Select an episode before sending a chat question.', 'error');
      return false;
    }
    const input = el('chat-input');
    const question = input ? String(input.value || '').trim() : '';
    if (!question) {
      setStatusBanner('Enter a question to ask about the selected episode.', 'warn');
      return false;
    }
    dispatchChatRequest(epId, question, null);
    return false;
  }

  function stopChatRequest() {
    const epId = currentEpisodeId();
    if (!epId) return;
    const state = ensureConversation(epId);
    const active = state.inFlight;
    if (!active || active.terminal) return;

    active.cancelled = true;
    active.terminal = true;
    state.inFlight = null;
    if (active.controller && typeof active.controller.abort === 'function') {
      try { active.controller.abort(); } catch (e) { /* ignore */ }
    }
    recordLocalEvent(state, active.attemptId, 'terminal', 'cancelled', 'cancel_requested');
    recordFailedAttempt(
      state,
      active,
      'cancelled',
      'cancel_requested',
      'Cancelled by user. Late responses for this attempt will be ignored.'
    );
    renderConversation(epId);
  }

  function retryLastChat() {
    const epId = currentEpisodeId();
    if (!epId) {
      setStatusBanner('Select an episode before retrying.', 'error');
      return Promise.resolve({ ok: false, reason: 'no_episode_selected' });
    }
    const state = ensureConversation(epId);
    if (!state.lastRetryable || state.lastRetryable.episodeId !== epId || !state.lastRetryable.question) {
      setStatusBanner('No retryable chat question is bound to this episode.', 'warn');
      return Promise.resolve({ ok: false, reason: 'nothing_to_retry' });
    }
    return dispatchChatRequest(epId, state.lastRetryable.question, state.lastRetryable);
  }

  function toggleActivityPanel() {
    const epId = currentEpisodeId();
    if (!epId) {
      const panel = el('chat-activity-panel');
      const toggleBtn = el('chat-activity-toggle');
      if (panel && panel.classList) {
        const willExpand = panel.classList.contains('hidden');
        if (willExpand) panel.classList.remove('hidden');
        else panel.classList.add('hidden');
        if (toggleBtn && typeof toggleBtn.setAttribute === 'function') {
          toggleBtn.setAttribute('aria-expanded', willExpand ? 'true' : 'false');
        }
      }
      return;
    }
    const state = ensureConversation(epId);
    state.activityExpanded = !state.activityExpanded;
    renderActivityPanel(state);
  }

  function clearChat() {
    const epId = currentEpisodeId();
    if (!epId) {
      onEpisodeCleared('No episode selected.');
      return;
    }
    const state = ensureConversation(epId);
    if (state.inFlight && !state.inFlight.terminal) {
      stopChatRequest();
    }
    state.turns = [];
    state.attempts = [];
    state.openAttempts = [];
    state.eventsByAttempt = {};
    state.activeAttemptId = '';
    state.activityExpanded = false;
    state.lastRetryable = null;
    state.statusBanner = { text: 'Cleared current view for ' + epId + '.', tone: 'info' };
    renderConversation(epId);
  }

  function toggleChatMic() {
    const SpeechRec = global.SpeechRecognition || global.webkitSpeechRecognition;
    if (!SpeechRec) {
      setStatusBanner('Browser voice input is unavailable; type your question instead.', 'warn');
      return;
    }
    if (micListening) {
      micListening = false;
      return;
    }
    try {
      const recognition = new SpeechRec();
      recognition.lang = 'en-US';
      recognition.interimResults = false;
      micListening = true;
      recognition.onresult = (evt) => {
        micListening = false;
        const transcript = evt && evt.results && evt.results[0] && evt.results[0][0] && evt.results[0][0].transcript;
        const input = el('chat-input');
        if (input && transcript) input.value = transcript;
      };
      recognition.onerror = () => { micListening = false; };
      recognition.onend = () => { micListening = false; };
      recognition.start();
    } catch (e) {
      micListening = false;
      setStatusBanner('Voice input could not start.', 'warn');
    }
  }

  function bindHandlers() {
    if (handlersBound || !global.document) return;
    handlersBound = true;

    const form = el('chat-form');
    if (form) {
      form.onsubmit = null;
      if (typeof form.addEventListener === 'function') {
        form.addEventListener('submit', handleChatSubmit);
      }
    }

    const activityBtn = el('chat-activity-toggle');
    if (activityBtn && typeof activityBtn.addEventListener === 'function') {
      activityBtn.addEventListener('click', toggleActivityPanel);
    }

    const stopBtn = el('chat-stop-btn');
    if (stopBtn && typeof stopBtn.addEventListener === 'function') {
      stopBtn.addEventListener('click', stopChatRequest);
    }

    const retryBtn = el('chat-retry-btn');
    if (retryBtn && typeof retryBtn.addEventListener === 'function') {
      retryBtn.addEventListener('click', retryLastChat);
    }
  }

  function initChat() {
    bindHandlers();
    const epId = currentEpisodeId();
    if (epId) {
      onEpisodeSelected(currentEpisode(epId), epId);
    } else {
      onEpisodeCleared('No episode selected.');
    }
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.chat = {
    initChat,
    onEpisodeSelected,
    onEpisodeCleared,
    handleChatSubmit,
    stopChatRequest,
    retryLastChat,
    clearChat,
    toggleActivityPanel,
    appendInlineMarkdown,
    renderMarkdownBlocks,
    renderStarterChips,
    renderTurnNode,
    getEpisodeConversation: (epId) => conversationsByEpisode.get(epId) || null,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), chat: true };
  global.TechPulse = TechPulse;

  global.handleChatSubmit = handleChatSubmit;
  global.clearChat = clearChat;
  global.toggleChatMic = toggleChatMic;
})(typeof globalThis !== 'undefined' ? globalThis : window);
