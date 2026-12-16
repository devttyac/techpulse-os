/**
 * TechPulse OS — Read-Only Interview Practice Flip Deck (TP30, TP42)
 * Reuses validated InterviewAngle / PracticeCard objects only.
 * Mastery %, XP, Freq scoring, and recall persistence are permanently removed.
 */
(function (global) {
  'use strict';

  let flashcards = [];
  let currentCardIndex = 0;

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
        const dom = card.primary_domain || card.domain || 'ai';
        const style = styles[dom] || styles.ai || { badgeBg: 'bg-indigo-500/20 text-indigo-300' };
        const points = Array.isArray(card.back_talking_points)
          ? card.back_talking_points.join(' • ')
          : String(card.answer || '');
        const citations = Array.isArray(card.citations) ? card.citations : [];
        return {
          card_id: card.card_id || '',
          article_id: card.article_id || '',
          version_id: card.version_id || '',
          domain: dom,
          domainLabel: (style.label || dom.toUpperCase()),
          question: card.front_question,
          answer: points,
          talking_points: Array.isArray(card.back_talking_points) ? card.back_talking_points : [],
          cite: (card.article_title ? card.article_title + ' · ' : '') + (card.publisher_url || ''),
          publisher_url: card.publisher_url || '',
          citations,
          is_hypothetical: Boolean(card.is_hypothetical),
          hypothetical_label: card.hypothetical_label || 'Hypothetical scenario',
          color_class: style.badgeBg,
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
      return cards.filter((card) => card && (!ep.content_availability ||
        (domainIds.includes(card.domain) && tp.episodes && tp.episodes.hasDomainContent(ep, card.domain))));
    }
    return cards.flatMap((card) => {
      const story = card && display.byId.get(card.story_id);
      if (!story || typeof card.question !== 'string' || typeof card.answer !== 'string') return [];
      const style = styles[story.domain] || styles.ai || { badgeBg: 'bg-indigo-500/20 text-indigo-300' };
      return [{
        domain: story.domain,
        story_id: story.story_id,
        question: card.question,
        answer: card.answer,
        cite: story.source_title + ' · ' + story.source_name + ' · ' + story.source_url,
        publisher_url: story.source_url,
        color_class: style.badgeBg,
      }];
    });
  }

  function syncFaceState(flipped) {
    const doc = global.document;
    if (!doc) return;
    const frontFace = doc.getElementById('fc-front-face');
    const backFace = doc.getElementById('fc-back-face');
    const flipBtn = doc.getElementById('fc-flip');
    const flipBackBtn = doc.getElementById('fc-flip-back');
    const inspectBtn = doc.getElementById('fc-inspect-passage-btn');
    const pubLink = doc.getElementById('fc-publisher-link');
    const hasCard = flashcards.length > 0;

    if (frontFace) {
      frontFace.setAttribute('aria-hidden', String(flipped));
      if (frontFace.classList) {
        if (flipped) frontFace.classList.add('hidden');
        else frontFace.classList.remove('hidden');
      }
    }
    if (backFace) {
      backFace.setAttribute('aria-hidden', String(!flipped));
      if (backFace.classList) {
        if (flipped) backFace.classList.remove('hidden');
        else backFace.classList.add('hidden');
      }
    }
    if (flipBtn) {
      flipBtn.disabled = !hasCard || flipped;
      flipBtn.setAttribute('aria-disabled', String(!hasCard || flipped));
      flipBtn.setAttribute('aria-pressed', String(flipped));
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
      cardElement.classList.remove('flipped');
    }

    for (const id of ['fc-prev', 'fc-next']) {
      const control = doc.getElementById(id);
      if (control) control.disabled = !card || flashcards.length < 2;
    }

    const hypoBadge = doc.getElementById('fc-hypothetical-badge');
    const pubLink = doc.getElementById('fc-publisher-link');
    const inspectBtn = doc.getElementById('fc-inspect-passage-btn');

    if (!card) {
      currentCardIndex = 0;
      const emptyMap = [
        ['fc-domain-badge', 'No cards'],
        ['fc-question', 'No practice cards available for this episode.'],
        ['fc-answer', ''],
        ['fc-source-cite', ''],
        ['card-index-badge', 'Card 0/0']
      ];
      for (const [id, text] of emptyMap) {
        const el = doc.getElementById(id);
        if (el) el.textContent = text;
      }
      if (hypoBadge) { hypoBadge.textContent = ''; hypoBadge.classList.add('hidden'); }
      if (pubLink) { pubLink.href = '#'; pubLink.classList.add('hidden'); }
      if (inspectBtn) { inspectBtn.classList.add('hidden'); }
      syncFaceState(false);
      return;
    }

    const badge = doc.getElementById('fc-domain-badge');
    if (badge) {
      badge.textContent = card.domainLabel || card.domain;
      badge.className = 'px-2 py-0.5 rounded text-[10px] font-mono font-bold ' + (card.color_class || 'bg-indigo-500/20 text-indigo-300');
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

    const a = doc.getElementById('fc-answer');
    if (a) a.textContent = card.answer;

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
    if (!inner) return;
    const flipped = inner.classList.toggle('flipped');
    syncFaceState(flipped);
    const targetBtn = doc.getElementById(flipped ? 'fc-flip-back' : 'fc-flip');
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

  function setEpisodeCards(ep) {
    flashcards = ep ? episodeCards(ep) : [];
    currentCardIndex = 0;
    renderFlashcard();
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.practice = {
    episodeCards,
    renderFlashcard,
    flipFlashcard,
    nextFlashcard,
    prevFlashcard,
    setEpisodeCards,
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
