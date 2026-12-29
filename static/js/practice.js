/**
 * TechPulse OS — 3D Tactile Interview Practice Flip Deck (TP30, TP42)
 * Real 3D rotateY(180deg) preserve-3d card with semantic <ul><li> talking points,
 * click/Space flip interaction, and grounded 8-domain synthesis on demo/legacy episodes.
 */
(function (global) {
  'use strict';

  let flashcards = [];
  let currentCardIndex = 0;
  let eventsBound = false;

  function resolveDomainSlug(rawDomain, domainIds) {
    if (typeof rawDomain !== 'string' || !rawDomain.trim()) return '';
    const cleaned = rawDomain.trim().toLowerCase();
    if (domainIds.includes(cleaned)) return cleaned;
    if (cleaned.includes('gov') || cleaned.includes('nist') || cleaned.includes('compliance')) return 'gov';
    if (cleaned.includes('finops') || cleaned.includes('cost') || cleaned.includes('token')) return 'finops';
    if (cleaned.includes('cloud') || cleaned.includes('azure') || cleaned.includes('aws')) return 'cloud';
    if (cleaned.includes('data') || cleaned.includes('lake') || cleaned.includes('fabric')) return 'data';
    if (cleaned.includes('sec') || cleaned.includes('trust') || cleaned.includes('spiffe')) return 'sec';
    if (cleaned.includes('devops') || cleaned.includes('sre') || cleaned.includes('ebpf')) return 'devops';
    if (cleaned.includes('arch') || cleaned.includes('distributed') || cleaned.includes('consensus')) return 'arch';
    if (cleaned.includes('ai') || cleaned.includes('agent')) return 'ai';
    return '';
  }

  function splitTalkingPoints(card) {
    if (!card) return [];
    if (Array.isArray(card.talking_points) && card.talking_points.length > 0) {
      return card.talking_points
        .map((pt) => String(pt == null ? '' : pt).trim())
        .filter(Boolean);
    }
    const raw = typeof card.answer === 'string' ? card.answer.trim() : '';
    if (!raw) return [];
    const lines = raw
      .split(/\r?\n+/)
      .map((line) => line.replace(/^\s*(?:[-*•]|\d+\.)\s*/, '').trim())
      .filter(Boolean);
    if (lines.length > 1) return lines;
    const sentences = raw
      .split(/(?<=[.!?])\s+(?=[A-Z0-9])/)
      .map((s) => s.trim())
      .filter(Boolean);
    return sentences.length > 1 ? sentences : [raw];
  }

  function episodeCards(ep) {
    if (!ep || typeof ep !== 'object') return [];
    const tp = global.TechPulse || {};
    const styles = tp.DOMAIN_STYLES || {};
    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
      ? tp.episodes.isManagedEpisode(ep)
      : ep.schema === 'techpulse-managed-episode-v1';

    if (Array.isArray(ep.practice_cards)) {
      return ep.practice_cards.filter((card) =>
        card && typeof card.front_question === 'string' && card.front_question.trim() &&
        (Array.isArray(card.back_talking_points) ? card.back_talking_points.length > 0 : typeof card.answer === 'string')
      ).map((card) => {
        const dom = resolveDomainSlug(card.primary_domain || card.domain, domainIds) || 'ai';
        const style = styles[dom] || styles.ai || { label: dom.toUpperCase() };
        const pts = Array.isArray(card.back_talking_points)
          ? card.back_talking_points
          : [];
        const citations = Array.isArray(card.citations) ? card.citations : [];
        return {
          card_id: card.card_id || '',
          article_id: card.article_id || '',
          version_id: card.version_id || '',
          domain: dom,
          domainLabel: style.label || dom.toUpperCase(),
          question: card.front_question,
          answer: pts.length ? pts.join('\n') : String(card.answer || ''),
          talking_points: pts,
          cite: (card.article_title ? card.article_title + ' · ' : '') + (card.publisher_url || ''),
          publisher_url: card.publisher_url || '',
          citations,
          is_hypothetical: Boolean(card.is_hypothetical),
          hypothetical_label: card.hypothetical_label || 'Hypothetical scenario',
        };
      });
    }

    if (isManaged) return [];

    const display = tp.episodes && typeof tp.episodes.readStoryDisplay === 'function'
      ? tp.episodes.readStoryDisplay(ep)
      : { state: 'absent', byId: new Map() };
    const cards = Array.isArray(ep.flashcards) ? ep.flashcards : [];
    if (display.state === 'invalid') return [];

    if (display.state === 'absent') {
      const hasContentFn = (d) => (!ep.content_availability ||
        (domainIds.includes(d) && tp.episodes && typeof tp.episodes.hasDomainContent === 'function' && tp.episodes.hasDomainContent(ep, d)));

      const result = [];
      const coveredDomains = new Set();

      cards.forEach((card) => {
        if (!card || typeof card.question !== 'string' || !card.question.trim()) return;
        const resolvedDom = resolveDomainSlug(card.domain, domainIds);
        if (ep.content_availability && (!resolvedDom || !hasContentFn(resolvedDom))) return;
        const domKey = resolvedDom || 'ai';
        const style = styles[domKey] || { label: String(card.domain || domKey.toUpperCase()) };
        const tk = ep.takeaways && typeof ep.takeaways === 'object' ? ep.takeaways[domKey] : null;
        const fallbackUrl = (card.publisher_url) ||
          (tk && Array.isArray(tk.sources) && tk.sources[0] && tk.sources[0].url) || '';
        coveredDomains.add(domKey);
        result.push({
          domain: domKey,
          domainLabel: style.label || String(card.domain || domKey.toUpperCase()),
          question: card.question,
          answer: String(card.answer || ''),
          talking_points: Array.isArray(card.talking_points) ? card.talking_points : [],
          cite: card.cite || '',
          publisher_url: fallbackUrl,
        });
      });

      // Synthesize grounded domain cards from ep.takeaways when ep.flashcards has fewer cards than populated takeaways
      const takeawaysMap = ep.takeaways && typeof ep.takeaways === 'object' ? ep.takeaways : null;
      if (takeawaysMap) {
        domainIds.forEach((dom) => {
          if (coveredDomains.has(dom)) return;
          const tk = takeawaysMap[dom];
          if (!tk || typeof tk !== 'object') return;
          if (tk.status === 'no_received_candidates' || tk.status === 'source_unavailable') return;
          if (ep.content_availability && !hasContentFn(dom)) return;
          const bullets = Array.isArray(tk.bullets)
            ? tk.bullets.filter((b) => typeof b === 'string' && b.trim()).map((b) => b.trim())
            : [];
          const framing = typeof tk.interview_framing === 'string' ? tk.interview_framing.trim() : '';
          const title = typeof tk.title === 'string' ? tk.title.trim() : '';
          if (!bullets.length && !framing && !title) return;

          const style = styles[dom] || { label: dom.toUpperCase() };
          const points = bullets.slice(0, 3);
          if (framing) points.push(framing);
          const firstSource = Array.isArray(tk.sources) && tk.sources[0] ? tk.sources[0] : null;
          const sourceCite = firstSource
            ? [firstSource.title, firstSource.url].filter(Boolean).join(' · ')
            : (tk.badge || style.label || dom.toUpperCase());

          coveredDomains.add(dom);
          result.push({
            domain: dom,
            domainLabel: style.label || dom.toUpperCase(),
            question: title
              ? ('In an enterprise architecture review, how would you evaluate and frame ' + title + '?')
              : ('Summarize the core architectural trade-offs for ' + (style.label || dom.toUpperCase()) + '.'),
            answer: points.join('\n'),
            talking_points: points,
            cite: sourceCite,
            publisher_url: (firstSource && firstSource.url) || '',
          });
        });
      }

      return result;
    }

    return cards.flatMap((card) => {
      const story = card && display.byId.get(card.story_id);
      if (!story || typeof card.question !== 'string' || typeof card.answer !== 'string') return [];
      const style = styles[story.domain] || styles.ai || { label: story.domain.toUpperCase() };
      return [{
        domain: story.domain,
        domainLabel: style.label || story.domain.toUpperCase(),
        story_id: story.story_id,
        question: card.question,
        answer: card.answer,
        cite: story.source_title + ' · ' + story.source_name + ' · ' + story.source_url,
        publisher_url: story.source_url,
      }];
    });
  }

  function setFaceInert(faceEl, isInert) {
    if (!faceEl) return;
    faceEl.inert = Boolean(isInert);
    if (typeof faceEl.setAttribute === 'function' && typeof faceEl.removeAttribute === 'function') {
      if (isInert) faceEl.setAttribute('inert', '');
      else faceEl.removeAttribute('inert');
    }
  }

  function syncFaceState(flipped) {
    const doc = global.document;
    if (!doc) return;
    const inner = doc.getElementById('flashcard-inner');
    const frontFace = doc.getElementById('fc-front-face');
    const backFace = doc.getElementById('fc-back-face');
    const flipBtn = doc.getElementById('fc-flip');
    const flipBackBtn = doc.getElementById('fc-flip-back');
    const inspectBtn = doc.getElementById('fc-inspect-passage-btn');
    const pubLink = doc.getElementById('fc-publisher-link');
    const hasCard = flashcards.length > 0;

    if (inner && inner.classList) {
      if (flipped) {
        inner.classList.add('is-flipped');
        inner.classList.add('flipped');
      } else {
        inner.classList.remove('is-flipped');
        inner.classList.remove('flipped');
      }
    }

    // Both faces stay mounted in the 3D CSS grid (never display:none / .hidden)
    if (frontFace) {
      frontFace.setAttribute('aria-hidden', String(flipped));
      setFaceInert(frontFace, flipped);
    }
    if (backFace) {
      backFace.setAttribute('aria-hidden', String(!flipped));
      setFaceInert(backFace, !flipped);
    }
    if (flipBtn) {
      flipBtn.disabled = !hasCard || flipped;
      flipBtn.setAttribute('aria-disabled', String(!hasCard || flipped));
      flipBtn.setAttribute('aria-pressed', String(flipped));
      flipBtn.setAttribute('tabindex', !flipped && hasCard ? '0' : '-1');
    }
    if (flipBackBtn) {
      flipBackBtn.disabled = !hasCard || !flipped;
      flipBackBtn.setAttribute('tabindex', flipped && hasCard ? '0' : '-1');
    }
    if (inspectBtn) {
      const canInspect = flipped && inspectBtn.classList && !inspectBtn.classList.contains('hidden');
      inspectBtn.setAttribute('tabindex', canInspect ? '0' : '-1');
    }
    if (pubLink) {
      const canRead = flipped && pubLink.classList && !pubLink.classList.contains('hidden');
      pubLink.setAttribute('tabindex', canRead ? '0' : '-1');
    }
  }

  function renderAnswerBullets(doc, answerEl, card) {
    if (!answerEl) return;
    if (typeof answerEl.replaceChildren === 'function') {
      answerEl.replaceChildren();
    } else {
      answerEl.textContent = '';
    }
    if (!card) {
      answerEl.textContent = '';
      return;
    }
    const bullets = splitTalkingPoints(card);
    if (!bullets.length) {
      answerEl.textContent = '';
      return;
    }
    if (doc && typeof doc.createElement === 'function' && typeof answerEl.appendChild === 'function') {
      bullets.forEach((pt) => {
        const li = doc.createElement('li');
        li.className = 'tp-wrap';
        li.textContent = pt;
        answerEl.appendChild(li);
      });
    } else {
      answerEl.textContent = bullets.join(' • ');
    }
  }

  function renderFlashcard() {
    const doc = global.document;
    if (!doc) return;
    const tp = global.TechPulse || {};
    const safe = tp.api ? tp.api.safeUrl : () => '#';
    const card = flashcards[currentCardIndex] || flashcards[0] || null;

    const cardElement = doc.getElementById('flashcard-inner');
    if (cardElement) {
      if (card && card.story_id) cardElement.setAttribute('data-story-id', card.story_id);
      else cardElement.removeAttribute('data-story-id');
      if (card && card.article_id) cardElement.setAttribute('data-article-id', card.article_id);
      else cardElement.removeAttribute('data-article-id');
    }

    for (const id of ['fc-prev', 'fc-next']) {
      const control = doc.getElementById(id);
      if (control) control.disabled = !card || flashcards.length < 2;
    }

    const hypoBadge = doc.getElementById('fc-hypothetical-badge');
    const pubLink = doc.getElementById('fc-publisher-link');
    const inspectBtn = doc.getElementById('fc-inspect-passage-btn');
    const answerEl = doc.getElementById('fc-answer');

    if (!card) {
      currentCardIndex = 0;
      const emptyMap = [
        ['fc-domain-badge', 'No cards'],
        ['fc-question', 'No practice cards available for this episode.'],
        ['fc-source-cite', ''],
        ['card-index-badge', 'Card 0/0']
      ];
      for (const [id, text] of emptyMap) {
        const el = doc.getElementById(id);
        if (el) el.textContent = text;
      }
      renderAnswerBullets(doc, answerEl, null);
      if (hypoBadge) { hypoBadge.textContent = ''; hypoBadge.classList.add('hidden'); }
      if (pubLink) { pubLink.href = '#'; pubLink.classList.add('hidden'); }
      if (inspectBtn) { inspectBtn.classList.add('hidden'); }
      syncFaceState(false);
      return;
    }

    const badge = doc.getElementById('fc-domain-badge');
    if (badge) {
      badge.textContent = card.domainLabel || card.domain;
      badge.className = 'tp-dom-badge';
      if (typeof badge.setAttribute === 'function') {
        badge.setAttribute('data-domain', card.domain || 'ai');
      }
    }

    if (hypoBadge) {
      if (card.is_hypothetical) {
        hypoBadge.textContent = card.hypothetical_label || 'Hypothetical scenario';
        hypoBadge.classList.remove('hidden');
      } else {
        hypoBadge.textContent = '';
        hypoBadge.classList.add('hidden');
      }
    }

    const q = doc.getElementById('fc-question');
    if (q) q.textContent = card.question;

    renderAnswerBullets(doc, answerEl, card);

    const c = doc.getElementById('fc-source-cite');
    if (c) c.textContent = card.cite || '';

    if (pubLink) {
      const safeHref = safe(card.publisher_url);
      if (safeHref !== '#') {
        pubLink.href = safeHref;
        pubLink.classList.remove('hidden');
      } else {
        pubLink.href = '#';
        pubLink.classList.add('hidden');
      }
    }

    if (inspectBtn) {
      const firstCit = Array.isArray(card.citations) && card.citations.find((cit) => cit && cit.passage_id);
      if (firstCit && (card.article_id || firstCit.article_id) && (card.version_id || firstCit.version_id)) {
        inspectBtn.setAttribute('data-passage-article', firstCit.article_id || card.article_id);
        inspectBtn.setAttribute('data-passage-version', firstCit.version_id || card.version_id);
        inspectBtn.setAttribute('data-passage-id', firstCit.passage_id);
        inspectBtn.setAttribute('data-passage-url', card.publisher_url || '');
        inspectBtn.classList.remove('hidden');
      } else {
        inspectBtn.classList.add('hidden');
      }
    }

    const counter = doc.getElementById('card-index-badge');
    if (counter) counter.textContent = 'Card ' + (currentCardIndex + 1) + '/' + flashcards.length;
    syncFaceState(false);
  }

  function flipFlashcard() {
    if (!flashcards.length) return;
    const doc = global.document;
    const inner = doc ? doc.getElementById('flashcard-inner') : null;
    if (!inner || !inner.classList) return;
    const willFlip = !(inner.classList.contains('is-flipped') || inner.classList.contains('flipped'));
    syncFaceState(willFlip);
    const targetBtn = doc.getElementById(willFlip ? 'fc-flip-back' : 'fc-flip');
    if (targetBtn && typeof targetBtn.focus === 'function') targetBtn.focus();
  }

  function nextFlashcard(e) {
    if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
    if (!flashcards.length) return;
    currentCardIndex = (currentCardIndex + 1) % flashcards.length;
    renderFlashcard();
  }

  function prevFlashcard(e) {
    if (e && typeof e.stopPropagation === 'function') e.stopPropagation();
    if (!flashcards.length) return;
    currentCardIndex = (currentCardIndex - 1 + flashcards.length) % flashcards.length;
    renderFlashcard();
  }

  function selectCardByDomain(domainSlug) {
    if (!flashcards.length || !domainSlug) return false;
    const target = String(domainSlug).trim().toLowerCase();
    const foundIdx = flashcards.findIndex((c) => c && String(c.domain || '').toLowerCase() === target);
    if (foundIdx === -1) return false;
    currentCardIndex = foundIdx;
    renderFlashcard();
    return true;
  }

  function setEpisodeCards(ep) {
    flashcards = ep ? episodeCards(ep) : [];
    currentCardIndex = 0;
    renderFlashcard();
  }

  function bindPracticeEvents() {
    const doc = global.document;
    if (!doc || eventsBound) return;
    eventsBound = true;
    const cardInner = doc.getElementById('flashcard-inner');
    if (cardInner && typeof cardInner.addEventListener === 'function') {
      cardInner.addEventListener('click', (event) => {
        if (!flashcards.length) return;
        const interactive = event && event.target && typeof event.target.closest === 'function'
          ? event.target.closest('a, button, input, select, textarea')
          : null;
        if (interactive) return;
        flipFlashcard();
      });
    }
    if (typeof doc.addEventListener === 'function') {
      doc.addEventListener('keydown', (event) => {
        if (!event || (event.key !== ' ' && event.code !== 'Space')) return;
        const practiceSection = doc.getElementById('practice-deck-section');
        if (!practiceSection || (practiceSection.classList && practiceSection.classList.contains('hidden'))) return;
        const active = doc.activeElement;
        const tag = active && active.tagName ? String(active.tagName).toUpperCase() : '';
        if (['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON', 'A'].includes(tag)) return;
        const insidePractice = Boolean(
          active && typeof active.closest === 'function' && active.closest('#practice-deck-section')
        );
        if (!insidePractice) return;
        if (typeof event.preventDefault === 'function') event.preventDefault();
        flipFlashcard();
      });
    }
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.practice = {
    episodeCards,
    renderFlashcard,
    flipFlashcard,
    nextFlashcard,
    prevFlashcard,
    selectCardByDomain,
    setEpisodeCards,
    bindPracticeEvents,
    getCurrentCardIndex: () => currentCardIndex,
    getCards: () => flashcards.slice(),
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), practice: true };
  global.TechPulse = TechPulse;

  global.episodeCards = episodeCards;
  global.renderFlashcard = renderFlashcard;
  global.flipFlashcard = flipFlashcard;
  global.nextFlashcard = nextFlashcard;
  global.prevFlashcard = prevFlashcard;
})(typeof globalThis !== 'undefined' ? globalThis : window);
