/**
 * TechPulse OS — Selected-Episode Grounded Chat & Activity Timeline (TP18, TP19, TP20, TP39)
 * Enforces per-episode conversation isolation, AbortController Stop with Cancelled terminal
 * guard, manual Retry bound to the same episode + question with a new idempotency key,
 * ordered Activity timeline, separate Provider Summary, and 3-part Answer explanation.
 * Zero offline keyword fallback and zero ep-142 default.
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
        lastRetryable: null,
        statusBanner: null,
        draftInput: '',
      });
    }
    return conversationsByEpisode.get(epId);
  }

  function clearChildren(node) {
    if (!node) return;
    if (typeof node.replaceChildren === 'function') node.replaceChildren();
    else node.innerHTML = '';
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
    if (tone === 'error') {
      banner.className = 'rounded-xl border border-rose-500/40 bg-rose-500/15 px-3 py-2 text-[11px] text-rose-200 tp-wrap';
    } else if (tone === 'info') {
      banner.className = 'rounded-xl border border-cyan-500/40 bg-cyan-500/10 px-3 py-2 text-[11px] text-cyan-200 tp-wrap';
    } else {
      banner.className = 'rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-200 tp-wrap';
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
          li.className = 'text-slate-400';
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

  function renderStarterChips(ep) {
    const chipsEl = el('chat-starter-chips');
    if (!chipsEl) return;
    clearChildren(chipsEl);
    if (!ep || typeof ep !== 'object' || !global.document) return;

    const prompts = [];
    const tp = global.TechPulse || {};
    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    if (ep.briefings_by_domain && typeof ep.briefings_by_domain === 'object') {
      for (const dom of domainIds) {
        const jobs = ep.briefings_by_domain[dom];
        if (Array.isArray(jobs) && jobs.length && jobs[0] && jobs[0].article_title) {
          prompts.push('What evidence supports ' + jobs[0].article_title + '?');
        }
        if (prompts.length >= 3) break;
      }
    } else if (ep.takeaways && typeof ep.takeaways === 'object') {
      for (const dom of domainIds) {
        const item = ep.takeaways[dom];
        if (item && typeof item.title === 'string' && item.title.trim()) {
          prompts.push('Summarize saved evidence for ' + item.title.trim());
        }
        if (prompts.length >= 3) break;
      }
    }

    prompts.forEach((promptText) => {
      const btn = global.document.createElement('button');
      btn.type = 'button';
      btn.className = 'px-2.5 py-1 rounded-full bg-white/5 hover:bg-white/10 text-slate-300 border border-white/10 text-[10px] whitespace-nowrap transition';
      btn.textContent = promptText;
      if (typeof btn.addEventListener === 'function') {
        btn.addEventListener('click', () => {
          const input = el('chat-input');
          if (input) input.value = promptText;
        });
      }
      chipsEl.appendChild(btn);
    });
  }

  function appendExplanationSection(doc, parent, title, bodyText, items) {
    const sec = doc.createElement('div');
    sec.className = 'rounded-lg bg-black/40 border border-white/10 p-2 space-y-1';
    const heading = doc.createElement('p');
    heading.className = 'text-[10px] font-mono font-bold uppercase text-cyan-300';
    heading.textContent = title;
    sec.appendChild(heading);

    if (Array.isArray(items) && items.length) {
      const ul = doc.createElement('ul');
      ul.className = 'list-disc ml-4 space-y-0.5 text-[11px] text-slate-200';
      items.forEach((line) => {
        const li = doc.createElement('li');
        li.className = 'tp-wrap';
        li.textContent = String(line);
        ul.appendChild(li);
      });
      sec.appendChild(ul);
    } else {
      const p = doc.createElement('p');
      p.className = 'text-[11px] text-slate-200 tp-wrap';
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
    userBox.className = 'ms-6 p-2.5 rounded-xl bg-cyan-500/15 border border-cyan-500/30 text-slate-100 text-xs tp-wrap';
    userBox.textContent = turn.question || '';
    wrapper.appendChild(userBox);

    const botBox = doc.createElement('div');
    botBox.className = 'me-2 p-3 rounded-xl bg-black/40 border border-white/10 text-slate-200 text-xs space-y-2';

    if (typeof turn.disclosure === 'string' && turn.disclosure.trim()) {
      const discP = doc.createElement('p');
      discP.className = 'text-[10px] font-mono text-amber-300 bg-amber-500/10 border border-amber-500/30 rounded-md px-2 py-1 tp-wrap';
      discP.setAttribute('data-chat-disclosure', 'true');
      discP.textContent = turn.disclosure.trim();
      botBox.appendChild(discP);
    }

    const answerP = doc.createElement('p');
    answerP.className = 'text-slate-100 leading-relaxed tp-wrap';
    answerP.textContent = turn.answer || '';
    botBox.appendChild(answerP);

    const exp = turn.answer_explanation || turn.explanation || {};
    const expContainer = doc.createElement('div');
    expContainer.className = 'space-y-1.5 pt-2 border-t border-white/10';
    expContainer.setAttribute('data-answer-explanation', 'true');

    const evidenceItems = Array.isArray(exp.evidence_support) && exp.evidence_support.length
      ? exp.evidence_support
      : [];
    appendExplanationSection(
      doc,
      expContainer,
      'Saved evidence',
      evidenceItems.length ? '' : 'No saved evidence summary recorded.',
      evidenceItems
    );

    const citations = Array.isArray(turn.citations) ? turn.citations : [];
    const pubHref = resolvePublisherLink(turn, ep);
    if (citations.length || pubHref !== '#') {
      const citBar = doc.createElement('div');
      citBar.className = 'flex flex-wrap items-center gap-1.5 pt-1';
      citations.forEach((cit, idx) => {
        if (!cit || !cit.article_id) return;
        if (cit.version_id && cit.passage_id) {
          const btn = doc.createElement('button');
          btn.type = 'button';
          btn.className = 'tp-inspect-passage px-2 py-0.5 rounded bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-300 border border-cyan-500/30 text-[10px] font-mono';
          btn.textContent = 'Inspect saved passage #' + (idx + 1);
          btn.setAttribute('data-passage-article', String(cit.article_id));
          btn.setAttribute('data-passage-version', String(cit.version_id));
          btn.setAttribute('data-passage-id', String(cit.passage_id));
          btn.setAttribute('data-passage-quote', String(cit.quoted_span || ''));
          btn.setAttribute('data-passage-url', pubHref !== '#' ? pubHref : '');
          citBar.appendChild(btn);
          return;
        }
        const artBtn = doc.createElement('button');
        artBtn.type = 'button';
        artBtn.className = 'tp-open-cited-article px-2 py-0.5 rounded bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-300 border border-cyan-500/30 text-[10px] font-mono';
        artBtn.textContent = 'Read: ' + String(cit.publisher || cit.title || 'source');
        artBtn.setAttribute('data-article-id', String(cit.article_id));
        if (typeof artBtn.addEventListener === 'function') {
          artBtn.addEventListener('click', () => {
            const tpNow = global.TechPulse || {};
            if (tpNow.briefings && typeof tpNow.briefings.openArticleReader === 'function') {
              tpNow.briefings.openArticleReader({
                episodeId: turn.episode_id || (ep && ep.id) || '',
                articleId: String(cit.article_id),
                title: String(cit.title || ''),
                publisher: String(cit.publisher || ''),
                sourceUrl: String(cit.source_url || ''),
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
        link.className = 'px-2 py-0.5 rounded bg-white/5 hover:bg-white/10 text-cyan-400 border border-white/10 text-[10px] font-mono';
        link.textContent = 'Read at publisher';
        citBar.appendChild(link);
      }
      expContainer.appendChild(citBar);
    }

    appendExplanationSection(
      doc,
      expContainer,
      'TechPulse interpretation',
      (typeof exp.interpretation === 'string' && exp.interpretation.trim())
        ? exp.interpretation.trim()
        : 'No separate TechPulse interpretation recorded.'
    );
    appendExplanationSection(
      doc,
      expContainer,
      'Uncertainty',
      (typeof exp.uncertainty === 'string' && exp.uncertainty.trim())
        ? exp.uncertainty.trim()
        : 'No additional uncertainty or caveats recorded.'
    );

    botBox.appendChild(expContainer);

    const metaParts = [];
    if (turn.actual_provider) metaParts.push(turn.actual_provider);
    if (turn.actual_model) metaParts.push(turn.actual_model);
    if (turn.finish_reason) metaParts.push('finish=' + turn.finish_reason);
    if (turn.actual_cost_usd != null) metaParts.push('US$' + turn.actual_cost_usd);
    if (metaParts.length) {
      const metaP = doc.createElement('p');
      metaP.className = 'text-[10px] font-mono text-slate-400 pt-1';
      metaP.textContent = metaParts.join(' · ');
      botBox.appendChild(metaP);
    }

    wrapper.appendChild(botBox);
    return wrapper;
  }

  function renderAttemptNode(doc, attempt) {
    const card = doc.createElement('div');
    card.className = 'p-2.5 rounded-xl bg-amber-500/10 border border-amber-500/30 text-[11px] space-y-1';
    card.setAttribute('data-attempt-id', attempt.attempt_id || '');
    card.setAttribute('data-attempt-state', attempt.state || 'unknown');

    const title = doc.createElement('p');
    title.className = 'font-mono font-bold text-amber-300';
    title.textContent = 'Attempt ' + (attempt.state || 'unknown') +
      (attempt.terminal_reason ? ' (' + attempt.terminal_reason + ')' : '');
    card.appendChild(title);

    if (attempt.question) {
      const q = doc.createElement('p');
      q.className = 'text-slate-200 tp-wrap';
      q.textContent = 'Question: ' + attempt.question;
      card.appendChild(q);
    }
    if (attempt.detail_message) {
      const d = doc.createElement('p');
      d.className = 'text-slate-300 tp-wrap';
      d.textContent = attempt.detail_message;
      card.appendChild(d);
    }
    return card;
  }

  function renderConversation(epId) {
    const threadEl = el('chat-messages');
    const stopBtn = el('chat-stop-btn');
    const retryBtn = el('chat-retry-btn');

    if (!epId) {
      setStatusBanner('', 'info');
      if (stopBtn && stopBtn.classList) stopBtn.classList.add('hidden');
      if (retryBtn && retryBtn.classList) retryBtn.classList.add('hidden');
      renderActivityPanel(null);
      if (threadEl) {
        threadEl.textContent = 'No episode selected. Select an episode to ask grounded questions.';
      }
      return;
    }

    const state = ensureConversation(epId);
    const ep = state.episode || currentEpisode(epId);

    setStatusBanner(state.statusBanner ? state.statusBanner.text : '', state.statusBanner ? state.statusBanner.tone : 'warn');

    const hasInFlight = Boolean(state.inFlight && !state.inFlight.terminal);
    if (stopBtn && stopBtn.classList) {
      if (hasInFlight) stopBtn.classList.remove('hidden');
      else stopBtn.classList.add('hidden');
    }
    if (retryBtn && retryBtn.classList) {
      if (!hasInFlight && state.lastRetryable && state.lastRetryable.episodeId === epId) {
        retryBtn.classList.remove('hidden');
      } else {
        retryBtn.classList.add('hidden');
      }
    }

    renderActivityPanel(state);

    if (!threadEl) return;
    clearChildren(threadEl);
    const doc = global.document;

    const nonCompleteAttempts = state.attempts.filter((a) => a && a.state && a.state !== 'complete');
    if (!state.turns.length && !nonCompleteAttempts.length) {
      if (doc && typeof doc.createElement === 'function') {
        const emptyP = doc.createElement('p');
        emptyP.className = 'text-xs text-slate-400 tp-wrap';
        emptyP.textContent = state.historyLoading
          ? 'Loading selected-episode chat history...'
          : 'Ask a grounded question about ' + epId + ' saved articles.';
        threadEl.appendChild(emptyP);
      } else {
        threadEl.textContent = 'Ask a grounded question about ' + epId + ' saved articles.';
      }
      return;
    }

    if (doc && typeof doc.createElement === 'function') {
      state.turns.forEach((turn) => {
        threadEl.appendChild(renderTurnNode(doc, turn, ep));
      });
      nonCompleteAttempts.forEach((att) => {
        threadEl.appendChild(renderAttemptNode(doc, att));
      });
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
      el('chat-messages').textContent = 'No episode selected. ' + String(message);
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
    state.statusBanner = { text: 'Sending grounded chat request for ' + requestEpisodeId + '...', tone: 'info' };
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

      // Terminal guard: late response after Stop/Cancelled must be ignored completely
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
        // Preserve unsent input in #chat-input!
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
    getEpisodeConversation: (epId) => conversationsByEpisode.get(epId) || null,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), chat: true };
  global.TechPulse = TechPulse;

  global.handleChatSubmit = handleChatSubmit;
  global.clearChat = clearChat;
  global.toggleChatMic = toggleChatMic;
})(typeof globalThis !== 'undefined' ? globalThis : window);
