/**
 * TechPulse OS — Unified 1..N Chapter Rundown, Domain Briefings, Roving Tabindex & Readers
 * (TP30, TP42)
 * Renders ordered 1..N Chapter Rundown, managed ArticleBriefing / BriefingJobResult per domain,
 * explained empty domains, manual retry on failed briefing jobs, and inert Passage & Article Readers.
 */
(function (global) {
  'use strict';

  const ATTRIBUTION_DISPLAY = {
    publisher_claim: { label: 'Publisher claim', cls: 'tp-attr-claim' },
    techpulse_interpretation: { label: 'TechPulse interpretation', cls: 'tp-attr-interp' }
  };

  let lastPassageTriggerEl = null;
  let delegationBound = false;

  const CONSOLE_VIEWS = ['synced', 'domains', 'practice', 'passages'];

  function safeEscapeHtml(value) {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.escapeHtml === 'function') {
      return tp.api.escapeHtml(value);
    }
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function getCurrentEpisodeRecord() {
    const tp = global.TechPulse || {};
    if (tp.episodes && typeof tp.episodes.getCurrentEpisode === 'function') {
      const fromEpMod = tp.episodes.getCurrentEpisode();
      if (fromEpMod) return fromEpMod;
    }
    if (tp.state) {
      if (typeof tp.state.getEpisode === 'function') {
        const curId = typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
        const byId = tp.state.getEpisode(curId);
        if (byId) return byId;
      }
      if (typeof tp.state.getCurrentEpisode === 'function') {
        return tp.state.getCurrentEpisode();
      }
    }
    return null;
  }

  let selectedDomainTab = null;

  function switchConsoleView(viewName, focusTab = false) {
    const chosen = CONSOLE_VIEWS.includes(viewName) ? viewName : 'synced';
    const doc = global.document;
    if (!doc) return;
    CONSOLE_VIEWS.forEach((v) => {
      const tab = doc.getElementById('console-tab-' + v);
      if (tab) {
        const isActive = v === chosen;
        tab.setAttribute('aria-selected', String(isActive));
        tab.setAttribute('tabindex', isActive ? '0' : '-1');
        if (focusTab && isActive && typeof tab.focus === 'function') {
          tab.focus();
        }
      }
    });
    const syncedEl = doc.getElementById('console-view-synced');
    const domainsEl = doc.getElementById('console-view-domains');
    const passagesEl = doc.getElementById('console-view-passages');
    const practiceEl = doc.getElementById('practice-deck-section');
    const showEl = (el, on) => {
      if (!el || !el.classList) return;
      if (on) el.classList.remove('hidden');
      else el.classList.add('hidden');
    };
    showEl(syncedEl, chosen === 'synced');
    showEl(domainsEl, chosen === 'domains');
    showEl(passagesEl, chosen === 'passages');
    showEl(practiceEl, chosen === 'practice');
    if (chosen === 'domains' && selectedDomainTab === null) {
      switchTab('all');
    }
  }

  function matchChapterJobForEpisode(ep, chapterItem, isManaged) {
    const rDom = chapterItem ? (chapterItem.primary_domain || chapterItem.domain || '') : '';
    const dKey = typeof rDom === 'string' && rDom.trim() ? rDom.trim() : '';
    let effArt = chapterItem && typeof chapterItem.article_id === 'string' && chapterItem.article_id.trim().length > 0
      ? chapterItem.article_id.trim() : '';
    let effVer = chapterItem && typeof chapterItem.version_id === 'string' && chapterItem.version_id.trim().length > 0
      ? chapterItem.version_id.trim() : '';
    if (
      (!effArt || !effVer)
      && chapterItem
      && Array.isArray(chapterItem.cited_versions)
      && chapterItem.cited_versions.length === 1
      && Array.isArray(chapterItem.cited_versions[0])
      && chapterItem.cited_versions[0].length === 2
    ) {
      const [citedArticleId, citedVersionId] = chapterItem.cited_versions[0];
      const trimmedCitedArticleId = typeof citedArticleId === 'string' ? citedArticleId.trim() : '';
      const trimmedCitedVersionId = typeof citedVersionId === 'string' ? citedVersionId.trim() : '';
      if (trimmedCitedArticleId.length > 0 && trimmedCitedVersionId.length > 0) {
        if (!effArt && (!effVer || effVer === trimmedCitedVersionId)) effArt = trimmedCitedArticleId;
        if (!effVer && (!effArt || effArt === trimmedCitedArticleId)) effVer = trimmedCitedVersionId;
      }
    }
    const hasArt = effArt.length > 0;
    const hasVer = effVer.length > 0;
    let matched = null;
    if (dKey && chapterItem) {
      const domainJobs = getManagedJobsForDomain(ep, dKey);
      if (domainJobs.length) {
        if (hasArt) {
          matched = domainJobs.find((j) => {
            if (!j || !j.briefing || j.article_id !== effArt) return false;
            const jobVersionId = typeof j.version_id === 'string' && j.version_id.trim().length > 0 ? j.version_id : '';
            if (isManaged) return hasVer && jobVersionId === effVer;
            return (!hasVer && !jobVersionId) || (hasVer && jobVersionId === effVer);
          }) || null;
        } else if (!isManaged && chapterItem.chapter_title) {
          matched = domainJobs.find((j) => j && j.briefing && !j.article_id && j.article_title === chapterItem.chapter_title) || null;
        }
      }
    }
    return { domainKey: dKey, effectiveArticleId: effArt, hasArticleId: hasArt, job: matched };
  }

  function cleanChapterHeadline(rawTitle) {
    return String(rawTitle || '')
      .replace(/^\d+\.\s*/, '')
      .replace(/^[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\uFE0F]+\s*/u, '')
      .trim() || String(rawTitle || 'Chapter');
  }

  function resolveChapterFooterPublisher(rawSource, rawUrl) {
    const candidate = typeof rawSource === 'string' ? rawSource.trim() : '';
    if (
      candidate &&
      !/^(source|sources|publisher|publisher_article|single_html_article|unknown|n\/a)$/i.test(candidate)
    ) {
      return candidate;
    }
    if (typeof rawUrl === 'string' && rawUrl.trim()) {
      try {
        const parsed = new URL(rawUrl.trim());
        if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && parsed.hostname) {
          return parsed.hostname.replace(/^www\./i, '');
        }
      } catch (e) { /* fall through */ }
    }
    return '';
  }

  function pickSubstantiveChapterPreview(rTitle, rSource, rBrief, rManifest, rLegacy) {
    const rawArticleTitle = (rBrief && rBrief.article_title) || '';
    const normPub = normalizeTextKey(rSource);
    const candidates = [];
    if (rBrief && typeof rBrief.summary === 'string') {
      candidates.push(rBrief.summary);
    }
    if (rBrief && Array.isArray(rBrief.takeaways)) {
      rBrief.takeaways.forEach((tk) => {
        if (tk && typeof tk.text === 'string') candidates.push(tk.text);
      });
    }
    if (rBrief && rBrief.practical_implication && typeof rBrief.practical_implication.text === 'string') {
      candidates.push(rBrief.practical_implication.text);
    }
    if (rManifest) {
      if (Array.isArray(rManifest.summary)) {
        rManifest.summary.forEach((s) => { if (typeof s === 'string') candidates.push(s); });
      } else if (typeof (rManifest.summary || rManifest.excerpt) === 'string') {
        candidates.push(rManifest.summary || rManifest.excerpt);
      }
    }
    if (rLegacy && Array.isArray(rLegacy.bullets)) {
      rLegacy.bullets.forEach((b) => { if (typeof b === 'string') candidates.push(b); });
    }

    for (let i = 0; i < candidates.length; i += 1) {
      const text = String(candidates[i] || '').trim();
      if (!text || text.length < 35) continue;
      if (isDuplicateOfHeadline(text, rTitle)) continue;
      if (rawArticleTitle && isDuplicateOfHeadline(text, rawArticleTitle)) continue;
      if (normPub && normalizeTextKey(text) === normPub) continue;
      return text;
    }
    return '';
  }

  function renderSyncedBriefing(ep, activeIdx, chaptersList) {
    const doc = global.document;
    if (!doc || !ep) return;
    const kickerEl = doc.getElementById('synced-story-kicker');
    const sourceEl = doc.getElementById('synced-story-source');
    const titleEl = doc.getElementById('synced-story-title');
    const summaryEl = doc.getElementById('synced-story-summary');
    const ptsEl = doc.getElementById('synced-story-points');
    const actionsEl = doc.getElementById('synced-story-actions');
    const nextChBtn = doc.getElementById('next-chapter-btn');
    const nextChLabel = doc.getElementById('next-chapter-btn-label');
    const rundownSection = doc.getElementById('chapter-rundown-section');
    const rundownEmpty = doc.getElementById('chapter-rundown-empty');
    const rundownCount = doc.getElementById('chapter-rundown-count');
    const rundownList = doc.getElementById('chapter-rundown-list');
    const upNextCard = doc.getElementById('up-next-card');
    const upNextKicker = doc.getElementById('up-next-kicker');
    const upNextTitle = doc.getElementById('up-next-title');
    const upNextBtn = doc.getElementById('up-next-jump-btn');
    const feedWrap = doc.getElementById('synced-episode-feed');
    const feedCount = doc.getElementById('synced-feed-count');
    const feedList = doc.getElementById('synced-feed-list');
    if (!titleEl || !summaryEl) return;

    const tp = global.TechPulse || {};
    const esc = safeEscapeHtml;
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const styles = tp.DOMAIN_STYLES || {};
    const chapters = Array.isArray(chaptersList) ? chaptersList : [];
    if (!chapters.length) {
      if (kickerEl) kickerEl.textContent = 'BRIEFING UNAVAILABLE';
      if (rundownCount) rundownCount.textContent = '0 chapters';
      if (sourceEl) sourceEl.textContent = '';
      titleEl.textContent = 'Chapter briefing unavailable';
      summaryEl.textContent = 'No validated chapter evidence is available for this episode.';
      if (ptsEl) ptsEl.innerHTML = '';
      if (actionsEl) actionsEl.innerHTML = '';
      if (nextChBtn) {
        nextChBtn.disabled = true;
        if (nextChLabel) nextChLabel.textContent = 'Next Chapter \u2192';
        else nextChBtn.textContent = 'Next Chapter \u2192';
      }
      if (rundownSection && rundownSection.classList) rundownSection.classList.add('hidden');
      if (rundownEmpty && rundownEmpty.classList) rundownEmpty.classList.remove('hidden');
      if (rundownList) rundownList.innerHTML = '';
      if (upNextBtn) {
        upNextBtn.onclick = null;
        upNextBtn.disabled = true;
      }
      if (upNextCard) upNextCard.classList.add('hidden');
      if (feedWrap) feedWrap.classList.add('hidden');
      if (feedList) feedList.innerHTML = '';
      return;
    }
    if (rundownEmpty && rundownEmpty.classList) rundownEmpty.classList.add('hidden');
    const idx = Number.isInteger(activeIdx) && activeIdx >= 0 && activeIdx < chapters.length ? activeIdx : 0;
    const ch = chapters[idx] || null;
    const nextCh = idx + 1 < chapters.length ? chapters[idx + 1] : null;

    if (nextChBtn) {
      nextChBtn.disabled = chapters.length < 2;
      const nextText = (chapters.length > 1 && idx === chapters.length - 1)
        ? 'Back to Ch 1 \u21ba'
        : 'Next Chapter \u2192';
      if (nextChLabel) nextChLabel.textContent = nextText;
      else nextChBtn.textContent = nextText;
    }

    const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
      ? tp.episodes.isManagedEpisode(ep)
      : ep.schema === 'techpulse-managed-episode-v1';

    const { domainKey, effectiveArticleId, hasArticleId, job } = matchChapterJobForEpisode(ep, ch, isManaged);

    const chTime = (ch && (ch._jumpTime || ch.time)) || '';
    const nextTime = (nextCh && (nextCh._jumpTime || nextCh.time)) || '';
    const timingKnown = Boolean(chTime && chTime !== 'Unavailable' && chTime !== 'Timing unestablished');
    if (kickerEl) {
      const nextKnown = Boolean(nextTime && nextTime !== 'Unavailable' && nextTime !== 'Timing unestablished');
      const range = timingKnown && nextKnown
        ? chTime + '\u2013' + nextTime
        : (timingKnown ? chTime : '');
      const indexLabel = String(idx + 1).padStart(2, '0') + '/' + String(chapters.length).padStart(2, '0');
      kickerEl.textContent = [indexLabel, range].filter(Boolean).join(' \u00b7 ');
    }

    const display = !isManaged && tp.episodes && typeof tp.episodes.readStoryDisplay === 'function'
      ? tp.episodes.readStoryDisplay(ep)
      : { state: 'absent', byId: new Map() };
    const manifestStory = display.state === 'valid' && ch && ch.story_id
      ? display.byId.get(ch.story_id) || null
      : null;

    const briefing = job && job.briefing ? job.briefing : null;
    const legacyTakeaway = (!isManaged && !hasArticleId && display.state !== 'valid' && domainKey && ep.takeaways && typeof ep.takeaways === 'object' && ep.takeaways[domainKey] && typeof ep.takeaways[domainKey] === 'object')
      ? ep.takeaways[domainKey]
      : null;
    const legacyBullets = legacyTakeaway && Array.isArray(legacyTakeaway.bullets)
      ? legacyTakeaway.bullets.filter((b) => typeof b === 'string' && b.trim()).map((b) => b.trim())
      : [];
    const legacyFraming = legacyTakeaway && typeof legacyTakeaway.interview_framing === 'string' && legacyTakeaway.interview_framing.trim()
      ? legacyTakeaway.interview_framing.trim()
      : '';
    const rawStoryTitle = (ch && (ch._title || ch.chapter_title || ch.title)) ||
      (briefing && briefing.article_title) ||
      (job && job.article_title) ||
      (legacyTakeaway && legacyTakeaway.title) ||
      ep.title || 'Episode briefing';
    const storyTitle = cleanChapterHeadline(rawStoryTitle);
    const storySource = (ch && (ch._sourceName || ch.source_name || ch.sourceName)) ||
      (briefing && briefing.publisher_name) ||
      (job && job.publisher_name) || '';
    const storyUrl = (ch && (ch._sourceUrl || ch.source_url || ch.sourceUrl)) ||
      (briefing && briefing.publisher_url) ||
      (job && job.publisher_url) || '';

    if (sourceEl) sourceEl.textContent = storySource;
    titleEl.textContent = storyTitle;

    if (briefing && briefing.summary) {
      summaryEl.textContent = briefing.summary;
    } else if (manifestStory && (Array.isArray(manifestStory.summary) ? manifestStory.summary.length : (manifestStory.summary || manifestStory.excerpt))) {
      summaryEl.textContent = Array.isArray(manifestStory.summary)
        ? manifestStory.summary.join(' ')
        : (manifestStory.summary || manifestStory.excerpt);
    } else if (legacyTakeaway && (legacyBullets.length || (typeof legacyTakeaway.title === 'string' && legacyTakeaway.title.trim()))) {
      const ltTitle = typeof legacyTakeaway.title === 'string' ? legacyTakeaway.title.trim() : '';
      summaryEl.textContent = (ltTitle && ltTitle !== storyTitle) ? ltTitle : legacyBullets[0];
    } else {
      summaryEl.textContent = 'No matched briefing summary recorded for this chapter. Open All Domains or Saved Passages for available evidence.';
    }

    if (ptsEl) {
      const cards = [];
      if (briefing && Array.isArray(briefing.takeaways) && briefing.takeaways.length) {
        briefing.takeaways.slice(0, 3).forEach((tk, tkIdx) => {
          if (tk && tk.text) {
            cards.push({ head: tkIdx === 0 ? 'Key Takeaway' : 'Takeaway #' + (tkIdx + 1), body: tk.text });
          }
        });
      }
      if (briefing && briefing.practical_implication && briefing.practical_implication.text) {
        cards.push({ head: 'Practical Implication', body: briefing.practical_implication.text });
      }
      if (briefing && briefing.interview_angle && briefing.interview_angle.question) {
        cards.push({ head: 'Interview Framing', body: briefing.interview_angle.question });
      }
      if (!briefing && legacyTakeaway) {
        const ltTitle = typeof legacyTakeaway.title === 'string' ? legacyTakeaway.title.trim() : '';
        const startBullet = (ltTitle && ltTitle !== storyTitle) ? 0 : 1;
        legacyBullets.slice(startBullet, startBullet + 3).forEach((b, bIdx) => {
          cards.push({ head: bIdx === 0 ? 'Key Takeaway' : 'Takeaway #' + (bIdx + 1), body: b });
        });
        if (legacyFraming) {
          cards.push({ head: 'Interview Framing', body: legacyFraming });
        }
      }
      ptsEl.innerHTML = cards.slice(0, 4).map((pt) =>
        '<div class="bc-pt"><strong>' + esc(pt.head) + '</strong>' + esc(pt.body) + '</div>'
      ).join('');
    }

    if (actionsEl) {
      const btns = [];
      const safeHref = safe(storyUrl);
      const epIdAttr = esc(ep.id || '');
      const readerArticleId = (briefing && (effectiveArticleId || (job && job.article_id))) || '';
      const hasFullArt = Boolean(!isManaged && domainKey && ep.full_articles && typeof ep.full_articles[domainKey] === 'string' && ep.full_articles[domainKey].trim());
      if (readerArticleId || legacyTakeaway || hasFullArt) {
        btns.push('<button type="button" data-reader-episode="' + epIdAttr + '" data-reader-article="' + esc(readerArticleId) + '" data-reader-domain="' + esc(domainKey) + '" data-reader-title="' + esc(storyTitle) + '" data-reader-pub="' + esc(storySource) + '" data-reader-url="' + esc(storyUrl) + '" class="tp-open-article bc-tbtn bc-tbtn-accent">' + (readerArticleId ? 'Read Full Article' : 'Read Briefing') + '</button>');
      }
      if (domainKey) {
        btns.push('<button type="button" data-practice-domain="' + esc(domainKey) + '" class="tp-jump-practice bc-tbtn">Practice Card</button>');
      }
      const firstCit = ch && Array.isArray(ch.citations) && ch.citations[0]
        ? ch.citations[0]
        : (briefing && Array.isArray(briefing.takeaways) && briefing.takeaways[0] && Array.isArray(briefing.takeaways[0].citations) && briefing.takeaways[0].citations[0]) || null;
      if (firstCit && firstCit.article_id && firstCit.version_id && firstCit.passage_id) {
        btns.push('<button type="button" data-passage-article="' + esc(firstCit.article_id) + '" data-passage-version="' + esc(firstCit.version_id) + '" data-passage-id="' + esc(firstCit.passage_id) + '" data-passage-title="' + esc(storyTitle) + '" data-passage-pub="' + esc(storySource) + '" data-passage-url="' + esc(storyUrl) + '" class="tp-inspect-passage bc-tbtn">Inspect passage</button>');
      }
      if (safeHref !== '#') {
        btns.push('<a href="' + esc(safeHref) + '" target="_blank" rel="noopener noreferrer" class="bc-tbtn">Source &#8599;</a>');
      }
      actionsEl.innerHTML = btns.join('');
    }

    // Responsive Visual Chapter Card Grid (Direction C — scales across 1280px, 1440px, and 1920px+ ultra-wide)
    if (rundownSection && rundownList) {
      if (rundownCount) {
        rundownCount.textContent = chapters.length + (chapters.length === 1 ? ' story \u00b7 Click card to jump' : ' stories \u00b7 Click any card to jump');
      }
      rundownList.innerHTML = chapters.map((item, cIdx) => {
        const m = matchChapterJobForEpisode(ep, item, isManaged);
        const rDom = m.domainKey;
        const rDomLabel = rDom ? ((styles[rDom] && styles[rDom].label) || rDom.toUpperCase()) : 'Briefing';
        const rTime = item._jumpTime || item.time || '';
        const rTimeOk = Boolean(rTime && rTime !== 'Unavailable' && rTime !== 'Timing unestablished');
        const rBrief = m.job && m.job.briefing ? m.job.briefing : null;
        const rManifest = display.state === 'valid' && item && item.story_id ? display.byId.get(item.story_id) || null : null;
        const rLegacy = (!isManaged && !m.hasArticleId && display.state !== 'valid' && rDom && ep.takeaways && typeof ep.takeaways === 'object' && ep.takeaways[rDom] && typeof ep.takeaways[rDom] === 'object')
          ? ep.takeaways[rDom]
          : null;
        const rRawTitle = item._title || item.chapter_title || item.title || (rBrief && rBrief.article_title) || ('Chapter ' + (cIdx + 1));
        const rTitle = cleanChapterHeadline(rRawTitle);
        const rSource = item._sourceName || item.source_name || item.sourceName || (rBrief && rBrief.publisher_name) || '';
        const rUrl = item._sourceUrl || item.source_url || item.sourceUrl || (rBrief && rBrief.publisher_url) || '';
        const rPreview = pickSubstantiveChapterPreview(rTitle, rSource, rBrief, rManifest, rLegacy);
        const rFooterPub = resolveChapterFooterPublisher(rSource, rUrl);
        const rArtId = (rBrief && (m.effectiveArticleId || (m.job && m.job.article_id))) || '';
        const rHasFullArt = Boolean(!isManaged && rDom && ep.full_articles && typeof ep.full_articles[rDom] === 'string' && ep.full_articles[rDom].trim());
        const rSafeUrl = safe(rUrl);
        const isRowActive = cIdx === idx;
        const padNum = String(cIdx + 1).padStart(2, '0');
        const seekAttr = item._seekable && typeof item._seconds === 'number'
          ? ' data-rundown-seek-seconds="' + esc(String(item._seconds)) + '" data-rundown-seek-label="' + esc(rTime) + '"'
          : '';
        const numHeader = [padNum, isRowActive ? 'PLAYING' : '', rTimeOk ? rTime : ''].filter(Boolean).join(' \u00b7 ');
        const playLabel = rTimeOk ? ('\u25b6 ' + rTime) : ('Ch ' + padNum);

        const rowActions = [
          '<button type="button" data-rundown-chapter-index="' + cIdx + '"' + seekAttr + ' class="tp-ch-link' + (isRowActive ? ' tp-ch-link-primary' : '') + '">' + esc(playLabel) + '</button>'
        ];
        if (rArtId || rLegacy || rHasFullArt || rManifest) {
          rowActions.push('<button type="button" data-reader-episode="' + esc(ep.id || '') + '" data-reader-article="' + esc(rArtId) + '" data-reader-domain="' + esc(rDom) + '" data-reader-title="' + esc(rTitle) + '" data-reader-pub="' + esc(rFooterPub || rSource) + '" data-reader-url="' + esc(rUrl) + '" class="tp-open-article tp-ch-link">Read &rarr;</button>');
        }
        if (rDom) {
          rowActions.push('<button type="button" data-practice-domain="' + esc(rDom) + '" class="tp-jump-practice tp-ch-link">Practice</button>');
        }
        if (rSafeUrl !== '#') {
          rowActions.push('<a href="' + esc(rSafeUrl) + '" target="_blank" rel="noopener noreferrer" class="tp-ch-link">Source &#8599;</a>');
        }

        return '<li class="tp-ch-card' + (isRowActive ? ' is-active' : '') + '" data-rundown-index="' + cIdx + '"' + seekAttr + '>' +
          '<div class="tp-ch-top">' +
          '<span class="tp-ch-num">' + esc(numHeader) + '</span>' +
          '<span class="tp-dom-badge" data-domain="' + esc(rDom || 'ai') + '">' + esc(rDomLabel) + '</span>' +
          '</div>' +
          '<h3 class="tp-ch-title tp-wrap">' + esc(rTitle) + '</h3>' +
          (rPreview ? '<p class="tp-ch-summary tp-wrap">' + esc(String(rPreview).slice(0, 210)) + '</p>' : '<p class="tp-ch-summary tp-wrap">Open Reading Notes to inspect domain takeaways.</p>') +
          '<div class="tp-ch-bar">' +
          (rFooterPub ? '<span class="tp-ch-pub" title="' + esc(rFooterPub) + '">' + esc(rFooterPub) + '</span>' : '') +
          '<div class="tp-ch-actions">' + rowActions.join('') + '</div>' +
          '</div>' +
          '</li>';
      }).join('');
      rundownSection.classList.remove('hidden');
    }

    // Legacy compatibility hooks (kept inside off-canvas inspector drawer for existing unit tests)
    if (upNextCard && upNextTitle && upNextKicker) {
      if (nextCh) {
        const nextDom = typeof (nextCh.primary_domain || nextCh.domain) === 'string' ? (nextCh.primary_domain || nextCh.domain).trim() : '';
        const nextDomLabel = nextDom ? ((styles[nextDom] && styles[nextDom].label) || nextDom).toUpperCase() : '';
        upNextKicker.textContent = ['UP NEXT', nextTime && nextTime !== 'Unavailable' ? nextTime : '', nextDomLabel].filter(Boolean).join(' \u00b7 ');
        upNextTitle.textContent = nextCh._title || nextCh.chapter_title || nextCh.title || 'Next chapter';
        if (upNextBtn) {
          upNextBtn.disabled = !(nextCh._seekable && typeof nextCh._seconds === 'number');
          upNextBtn.onclick = nextCh._seekable && typeof nextCh._seconds === 'number'
            ? () => { if (typeof global.jumpTo === 'function') global.jumpTo(nextCh._seconds, nextTime); }
            : null;
        }
        upNextCard.classList.remove('hidden');
      } else {
        upNextCard.classList.add('hidden');
      }
    }

    if (feedWrap && feedList) {
      const otherEntries = chapters
        .map((item, cIdx) => ({ item, cIdx }))
        .filter(({ item, cIdx }) => item && cIdx !== idx);
      if (otherEntries.length) {
        if (feedCount) {
          feedCount.textContent = otherEntries.length + ' more in this episode';
        }
        feedList.innerHTML = otherEntries.map(({ item, cIdx }) => {
          const m = matchChapterJobForEpisode(ep, item, isManaged);
          const fTitle = item._title || item.chapter_title || item.title || ('Chapter ' + (cIdx + 1));
          return '<article data-feed-chapter-index="' + cIdx + '">' + esc(fTitle) + '</article>';
        }).join('');
        feedWrap.classList.remove('hidden');
      } else {
        if (feedCount) feedCount.textContent = '';
        feedList.innerHTML = '';
        feedWrap.classList.add('hidden');
      }
    }
  }

  function extractCleanPublisherLabel(rawPub, rawUrl) {
    const candidate = typeof rawPub === 'string' ? rawPub.trim() : '';
    if (candidate && !/^(source|sources|publisher|publisher_article|single_html_article)$/i.test(candidate)) {
      return candidate;
    }
    if (typeof rawUrl === 'string' && rawUrl.trim()) {
      try {
        const parsed = new URL(rawUrl.trim());
        if (parsed.hostname) return parsed.hostname.replace(/^www\./i, '');
      } catch (e) { /* fall through */ }
    }
    return 'Source';
  }

  function extractNonDuplicateSourceSnippet(unit, titleText) {
    const passages = unit && Array.isArray(unit.passages) ? unit.passages : [];
    for (const p of passages) {
      if (!p || typeof p.text !== 'string' || !p.text.trim()) continue;
      let text = p.text.trim();
      if (isDuplicateOfHeadline(text, titleText)) continue;
      const stem = normalizeHeadlineStem(titleText);
      const normP = normalizeTextKey(text);
      if (stem && stem.length >= 12 && normP.startsWith(stem)) {
        text = text.slice(titleText.trim().length).replace(/^[\s:|\-–—·.]+/, '').trim();
      }
      if (text && !isDuplicateOfHeadline(text, titleText)) {
        return text.slice(0, 220);
      }
    }
    return '';
  }

  function renderSavedPassages(ep) {
    const doc = global.document;
    if (!doc) return;
    const listEl = doc.getElementById('saved-passages-list');
    const countEl = doc.getElementById('saved-passages-count');
    if (!listEl) return;
    const units = collectSourceUnits(ep);
    if (countEl) countEl.textContent = units.length + (units.length === 1 ? ' source' : ' sources');
    if (!units.length) {
      listEl.textContent = 'No saved sources available for this episode.';
      return;
    }
    const tp = global.TechPulse || {};
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const esc = safeEscapeHtml;
    listEl.innerHTML = units.map((u) => {
      const pubUrl = (u.publication && u.publication.source_url) || '';
      const pub = extractCleanPublisherLabel(u.publication && u.publication.publisher, pubUrl);
      const title = u.title || u.article_title || 'Saved Source';
      const firstPassage = Array.isArray(u.passages) && u.passages[0] ? u.passages[0] : null;
      const preview = extractNonDuplicateSourceSnippet(u, title);
      const safeHref = safe(pubUrl);
      const inspectBtn = firstPassage && firstPassage.passage_id
        ? '<button type="button" data-passage-article="' + esc(u.article_id || '') + '" data-passage-version="' + esc(u.version_id || '') + '" data-passage-id="' + esc(firstPassage.passage_id) + '" data-passage-title="' + esc(title) + '" data-passage-pub="' + esc(pub) + '" data-passage-url="' + esc(pubUrl) + '" class="tp-inspect-passage tp-pill-btn bc-tbtn-accent text-xs py-1.5 px-3">Inspect Passage</button>'
        : '';
      const sourceLink = safeHref !== '#'
        ? '<a href="' + esc(safeHref) + '" target="_blank" rel="noopener noreferrer" class="tp-pill-btn text-xs py-1.5 px-3">Source &#8599;</a>'
        : '';
      return '<article class="bc-pt flex flex-wrap sm:flex-nowrap items-start justify-between gap-4">' +
        '<div class="min-w-0 tp-measure-78">' +
        '<p class="text-[11px] font-mono theme-accent-text mb-1">' + esc(pub) + '</p>' +
        '<strong>' + esc(title) + '</strong>' +
        (preview ? '<p class="text-[13px] text-[var(--fg-secondary)] tp-wrap mt-1">' + esc(preview) + '</p>' : '') +
        '</div>' +
        '<div class="flex items-center gap-2 flex-shrink-0">' + inspectBtn + sourceLink + '</div></article>';
    }).join('');
  }

  function _isDomainPopulated(ep, dom) {
    if (!ep || typeof ep !== 'object') return false;
    const tp = global.TechPulse || {};
    if (tp.episodes && typeof tp.episodes.hasDomainContent === 'function') {
      try { if (tp.episodes.hasDomainContent(ep, dom)) return true; } catch (e) { /* fall through */ }
    }
    if (ep.briefings_by_domain && Array.isArray(ep.briefings_by_domain[dom]) && ep.briefings_by_domain[dom].length > 0) return true;
    if (ep.takeaways && ep.takeaways[dom] && typeof ep.takeaways[dom] === 'object') {
      const tk = ep.takeaways[dom];
      if ((Array.isArray(tk.bullets) && tk.bullets.length > 0) || (typeof tk.title === 'string' && tk.title.trim())) return true;
    }
    return false;
  }

  function switchTab(tabId, focusTab = false) {
    const tp = global.TechPulse || {};
    const allTabs = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    const doc = global.document;
    if (!doc) return;
    selectedDomainTab = tabId;
    const allBtn = doc.getElementById('tab-btn-all');
    const tabCls = 'tab-btn px-3.5 py-1.5 text-xs font-semibold';
    if (tabId === 'all') {
      const ep = getCurrentEpisodeRecord();
      const populated = allTabs.filter((t) => _isDomainPopulated(ep, t));
      const showSet = new Set(populated.length ? populated : allTabs);
      allTabs.forEach((t) => {
        const c = doc.getElementById('content-' + t);
        if (c && c.classList) {
          if (showSet.has(t)) c.classList.remove('hidden');
          else c.classList.add('hidden');
        }
        const btn = doc.getElementById('tab-btn-' + t);
        if (btn) {
          btn.className = tabCls;
          btn.setAttribute('aria-selected', 'false');
          btn.setAttribute('tabindex', '-1');
        }
      });
      if (allBtn) {
        allBtn.className = tabCls;
        allBtn.setAttribute('aria-selected', 'true');
        allBtn.setAttribute('tabindex', '0');
        if (focusTab && typeof allBtn.focus === 'function') allBtn.focus();
      }
      return;
    }
    if (allBtn) {
      allBtn.className = tabCls;
      allBtn.setAttribute('aria-selected', 'false');
      allBtn.setAttribute('tabindex', '-1');
    }
    allTabs.forEach((t) => {
      const c = doc.getElementById('content-' + t);
      if (c) c.classList.add('hidden');
      const btn = doc.getElementById('tab-btn-' + t);
      if (btn) {
        btn.className = tabCls;
        btn.setAttribute('aria-selected', 'false');
        btn.setAttribute('tabindex', '-1');
      }
    });
    const activeContent = doc.getElementById('content-' + tabId);
    if (activeContent) activeContent.classList.remove('hidden');
    const activeBtn = doc.getElementById('tab-btn-' + tabId);
    if (activeBtn) {
      activeBtn.className = tabCls;
      activeBtn.setAttribute('aria-selected', 'true');
      activeBtn.setAttribute('tabindex', '0');
      if (focusTab && typeof activeBtn.focus === 'function') activeBtn.focus();
    }
  }

  function handleRovingTabKeydown(event) {
    if (!event || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    const target = event.target;
    if (!target || typeof target.getAttribute !== 'function') return;
    if (target.getAttribute('role') !== 'tab') return;

    const consoleView = target.getAttribute('data-console-view');
    if (consoleView) {
      const curIdx = CONSOLE_VIEWS.indexOf(consoleView);
      if (curIdx === -1) return;
      if (typeof event.preventDefault === 'function') event.preventDefault();
      let nextIdx = curIdx;
      if (event.key === 'ArrowRight') nextIdx = (curIdx + 1) % CONSOLE_VIEWS.length;
      else if (event.key === 'ArrowLeft') nextIdx = (curIdx - 1 + CONSOLE_VIEWS.length) % CONSOLE_VIEWS.length;
      else if (event.key === 'Home') nextIdx = 0;
      else if (event.key === 'End') nextIdx = CONSOLE_VIEWS.length - 1;
      switchConsoleView(CONSOLE_VIEWS[nextIdx], true);
      return;
    }

    const domTab = target.getAttribute('data-domain-tab');
    if (domTab) {
      const tp = global.TechPulse || {};
      const order = ['all', ...(tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'])];
      const curIdx = order.indexOf(domTab);
      if (curIdx === -1) return;
      if (typeof event.preventDefault === 'function') event.preventDefault();
      let nextIdx = curIdx;
      if (event.key === 'ArrowRight') nextIdx = (curIdx + 1) % order.length;
      else if (event.key === 'ArrowLeft') nextIdx = (curIdx - 1 + order.length) % order.length;
      else if (event.key === 'Home') nextIdx = 0;
      else if (event.key === 'End') nextIdx = order.length - 1;
      switchTab(order[nextIdx], true);
    }
  }

  function collectSourceUnits(ep) {
    if (!ep || typeof ep !== 'object') return [];
    const raw = ep.source_units || ep.evidence_units || ep.articles;
    if (Array.isArray(raw)) return raw.filter((u) => u && typeof u === 'object');
    if (raw && typeof raw === 'object') return Object.values(raw).filter((u) => u && typeof u === 'object');
    return [];
  }

  function findSourceUnit(ep, articleId, versionId) {
    const units = collectSourceUnits(ep);
    if (!units.length) return null;
    if (versionId && articleId) {
      return units.find((u) => u.article_id === articleId && u.version_id === versionId) || null;
    }
    if (versionId) {
      const byVer = units.find((u) => u.version_id === versionId);
      if (byVer) return byVer;
    }
    if (articleId) {
      return units.find((u) => u.article_id === articleId) || null;
    }
    return null;
  }

  function formatLocator(locator) {
    if (!locator || typeof locator !== 'object') return 'Locator metadata unavailable';
    const kind = locator.kind || 'unknown';
    const d = locator.details && typeof locator.details === 'object' ? locator.details : {};
    if (kind === 'html') return 'HTML selector: ' + (d.selector || 'body');
    if (kind === 'document') return 'Document section: ' + (d.section || 'unknown');
    if (kind === 'pdf') return 'PDF page ' + (d.page !== undefined ? d.page : '?') + ', region: ' + (d.region || 'unspecified');
    if (kind === 'repository') {
      return 'Repository commit ' + (d.commit || 'unknown') + ' · ' + (d.path || 'unknown') +
        ':' + (d.start_line !== undefined ? d.start_line : '?') + '-' + (d.end_line !== undefined ? d.end_line : '?');
    }
    if (kind === 'discussion') {
      return 'Discussion member: ' + (d.member_id || 'unknown') + (d.parent_id ? ' (reply to ' + d.parent_id + ')' : '');
    }
    if (kind === 'transcript') {
      const parts = [];
      if (d.speaker) parts.push('Speaker: ' + d.speaker);
      if (d.cue_start || d.cue_end) parts.push('Source cue: ' + (d.cue_start || '?') + ' – ' + (d.cue_end || '?'));
      return parts.length ? 'Publisher transcript (' + parts.join(', ') + ')' : 'Publisher transcript';
    }
    return kind;
  }

  function openPassageModal(opts = {}) {
    const doc = global.document;
    if (!doc) return;
    const modal = doc.getElementById('passage-viewer-modal');
    if (!modal) return;

    lastPassageTriggerEl = opts.triggerEl || (doc.activeElement && doc.activeElement !== doc.body ? doc.activeElement : null);

    const tp = global.TechPulse || {};
    const epId = opts.episodeId || (tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '');
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    const unit = findSourceUnit(ep, opts.articleId, opts.versionId);

    let passage = null;
    let missingExplicitPassage = false;
    const explicitUnitRef = Boolean(opts.articleId || opts.versionId);
    if (opts.passageId) {
      if (unit && Array.isArray(unit.passages)) {
        passage = unit.passages.find((p) => p && p.passage_id === opts.passageId) || null;
      }
      if (
        !passage &&
        (!explicitUnitRef || unit) &&
        ep &&
        ep.passages_by_id &&
        typeof ep.passages_by_id === 'object' &&
        Object.prototype.hasOwnProperty.call(ep.passages_by_id, opts.passageId)
      ) {
        const candidate = ep.passages_by_id[opts.passageId];
        const articleOk = (unit && unit.article_id)
          ? (candidate && candidate.article_id === unit.article_id)
          : (!opts.articleId || (candidate && candidate.article_id === opts.articleId));
        const versionOk = (unit && unit.version_id)
          ? (candidate && candidate.version_id === unit.version_id)
          : (!opts.versionId || (candidate && candidate.version_id === opts.versionId));
        if (candidate && articleOk && versionOk) {
          passage = candidate;
        }
      }
      if (!passage) missingExplicitPassage = true;
    } else if (unit && Array.isArray(unit.passages)) {
      passage = unit.passages[0] || null;
    }

    const titleEl = doc.getElementById('passage-modal-title');
    const pubEl = doc.getElementById('passage-modal-publisher');
    const kindEl = doc.getElementById('passage-modal-kind');
    const verEl = doc.getElementById('passage-modal-version');
    const locEl = doc.getElementById('passage-modal-locator');
    const textEl = doc.getElementById('passage-modal-text');
    const ctxEl = doc.getElementById('passage-modal-context');
    const linkEl = doc.getElementById('passage-modal-publisher-link');

    const titleText = opts.articleTitle || (unit && (unit.title || unit.article_title)) || 'Saved Supporting Passage';
    const publisherName = opts.publisherName || (unit && unit.publication && unit.publication.publisher) || 'Publisher metadata unavailable';
    const publisherUrl = opts.publisherUrl || (unit && unit.publication && unit.publication.source_url) || '';

    if (titleEl) titleEl.textContent = titleText;
    if (pubEl) pubEl.textContent = publisherName;
    if (kindEl) {
      kindEl.textContent = unit
        ? 'Source type: ' + (unit.source_kind || 'unknown') + ' · Scope: ' + (unit.unit_scope || 'unknown')
        : 'Source type: unavailable';
    }
    if (verEl) {
      verEl.textContent = 'Episode: ' + (epId || 'none') +
        ' · Article: ' + (opts.articleId || (unit && unit.article_id) || 'unknown') +
        ' · Version: ' + (opts.versionId || (unit && unit.version_id) || 'unknown') +
        (opts.passageId ? ' · Passage: ' + opts.passageId : '');
    }

    const locator = (passage && passage.source_locator) || (opts.sourceLocator) || null;
    if (locEl) locEl.textContent = formatLocator(locator);

    const passageText = (passage && passage.text) ||
      (missingExplicitPassage
        ? 'Requested saved passage (' + opts.passageId + ') is missing from stored SourceUnit evidence.'
        : (opts.quotedSpan || 'Saved passage text is unavailable for this selection.'));
    if (textEl) textEl.textContent = passageText;

    const contextLines = [];
    if (unit && Array.isArray(unit.blocks) && passage) {
      const idx = unit.blocks.findIndex((b) => b && b.block_id === passage.block_id);
      if (idx > 0 && unit.blocks[idx - 1]) {
        contextLines.push('[Preceding ' + (unit.blocks[idx - 1].kind || 'block') + ']: ' + unit.blocks[idx - 1].text);
      }
      if (idx >= 0 && idx + 1 < unit.blocks.length && unit.blocks[idx + 1]) {
        contextLines.push('[Following ' + (unit.blocks[idx + 1].kind || 'block') + ']: ' + unit.blocks[idx + 1].text);
      }
      const qualifications = unit.blocks.filter((b) => b && (b.kind === 'qualification' ||
        (Array.isArray(b.relations) && b.relations.some((r) => r && r.target_block_id === passage.block_id))));
      qualifications.forEach((q) => {
        contextLines.push('[Qualification]: ' + q.text);
      });
    } else if (Array.isArray(opts.caveats) && opts.caveats.length) {
      opts.caveats.forEach((c) => contextLines.push('[Qualification]: ' + c));
    }
    if (ctxEl) {
      ctxEl.textContent = contextLines.length ? contextLines.join('\n\n') : 'No additional qualifications recorded for this passage.';
    }

    if (linkEl) {
      const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl(publisherUrl) : '#';
      if (safe !== '#') {
        linkEl.href = safe;
        linkEl.classList.remove('hidden');
      } else {
        linkEl.href = '#';
        linkEl.classList.add('hidden');
      }
    }

    const closeBtn = doc.getElementById('passage-modal-close');
    if (tp.dialog && typeof tp.dialog.openModal === 'function') {
      tp.dialog.openModal(modal, {
        triggerEl: lastPassageTriggerEl,
        initialFocusEl: closeBtn,
        onClose: closePassageModal,
      });
    } else {
      modal.classList.remove('hidden');
      if (closeBtn && typeof closeBtn.focus === 'function') closeBtn.focus();
    }
  }

  function closePassageModal() {
    const doc = global.document;
    if (!doc) return;
    const modal = doc.getElementById('passage-viewer-modal');
    const tp = global.TechPulse || {};
    if (modal && tp.dialog && typeof tp.dialog.closeModal === 'function') {
      tp.dialog.closeModal(modal);
      lastPassageTriggerEl = null;
      return;
    }
    if (modal) modal.classList.add('hidden');
    if (lastPassageTriggerEl && typeof lastPassageTriggerEl.focus === 'function') {
      lastPassageTriggerEl.focus();
      lastPassageTriggerEl = null;
    }
  }

  function renderCitationsHtml(citations, jobMeta) {
    if (!Array.isArray(citations) || !citations.length) return '';
    const esc = safeEscapeHtml;
    return '<div class="flex flex-wrap items-center gap-1.5 mt-1.5">' +
      citations.map((cit, idx) => {
        if (!cit || !cit.article_id || !cit.version_id || !cit.passage_id) return '';
        return '<button type="button" ' +
          'data-passage-article="' + esc(cit.article_id) + '" ' +
          'data-passage-version="' + esc(cit.version_id) + '" ' +
          'data-passage-id="' + esc(cit.passage_id) + '" ' +
          'data-passage-quote="' + esc(cit.quoted_span || '') + '" ' +
          'data-passage-title="' + esc(jobMeta.articleTitle || '') + '" ' +
          'data-passage-pub="' + esc(jobMeta.publisherName || '') + '" ' +
          'data-passage-url="' + esc(jobMeta.publisherUrl || '') + '" ' +
          'class="tp-inspect-passage bc-tbtn bc-tbtn-accent py-0.5 px-2 text-[10px] font-mono">' +
          'Inspect passage #' + (idx + 1) + '</button>';
      }).join('') +
      '</div>';
  }

  function renderAttributionBadge(labelKey) {
    const esc = safeEscapeHtml;
    const entry = ATTRIBUTION_DISPLAY[labelKey] || { label: String(labelKey || 'Attribution'), cls: 'tp-attr-claim' };
    return '<span class="inline-block px-1.5 py-0.5 rounded text-[9.5px] font-mono font-bold ' + entry.cls + '">' + esc(entry.label) + '</span>';
  }

  function retryBriefingJob(episodeId, jobId, articleId, versionId) {
    const tp = global.TechPulse || {};
    if (tp.briefings && typeof tp.briefings.onManualRetryJob === 'function') {
      return tp.briefings.onManualRetryJob({ episodeId, jobId, articleId, versionId });
    }
    const doc = global.document;
    let el = null;
    if (doc && typeof doc.querySelectorAll === 'function') {
      const candidates = doc.querySelectorAll('[data-briefing-retry-status]');
      for (const node of candidates) {
        if (node && typeof node.getAttribute === 'function' && node.getAttribute('data-briefing-retry-status') === jobId) {
          el = node;
          break;
        }
      }
    }
    if (el) {
      el.textContent = 'Manual briefing retry is unavailable until generation adapters are configured (bound to ' + episodeId + ' / ' + articleId + ').';
    }
    return Promise.resolve({ ok: false, reason: 'generation_not_configured', episodeId, jobId, articleId, versionId });
  }

  function getManagedJobsForDomain(ep, dom) {
    if (ep.briefings_by_domain && Array.isArray(ep.briefings_by_domain[dom])) {
      return ep.briefings_by_domain[dom];
    }
    const list = ep.briefing_jobs || ep.briefings;
    if (Array.isArray(list)) {
      return list.filter((j) => j && j.primary_domain === dom);
    }
    return [];
  }

  let articleReaderSeq = 0;

  function closeArticleReader() {
    articleReaderSeq += 1;
    const tp = global.TechPulse || {};
    const doc = global.document;
    const modal = doc ? doc.getElementById('article-reader-modal') : null;
    if (!modal) return;
    if (tp.dialog && typeof tp.dialog.closeModal === 'function') {
      tp.dialog.closeModal(modal);
    } else if (modal.classList) {
      modal.classList.add('hidden');
    }
  }

  function _renderReaderParagraphs(doc, bodyEl, paragraphs, noteText) {
    if (typeof bodyEl.replaceChildren === 'function') bodyEl.replaceChildren();
    else bodyEl.innerHTML = '';
    if (noteText) {
      const note = doc.createElement('p');
      note.className = 'tp-status-box text-[11px] font-mono tp-wrap';
      if (typeof note.setAttribute === 'function') note.setAttribute('data-tone', 'warn');
      note.textContent = noteText;
      bodyEl.appendChild(note);
    }
    const list = Array.isArray(paragraphs) && paragraphs.length ? paragraphs : ['No saved article text available for this item.'];
    list.forEach((text) => {
      const p = doc.createElement('p');
      p.className = 'tp-wrap';
      p.textContent = String(text);
      bodyEl.appendChild(p);
    });
  }

  async function openArticleReader(opts) {
    const tp = global.TechPulse || {};
    const doc = global.document;
    if (!doc) return;
    const modal = doc.getElementById('article-reader-modal');
    if (!modal) return;
    const titleEl = doc.getElementById('article-reader-title');
    const metaEl = doc.getElementById('article-reader-meta');
    const linkEl = doc.getElementById('article-reader-link');
    const bodyEl = doc.getElementById('article-reader-body');
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';

    const title = (opts && opts.title) || 'Article';
    const publisher = (opts && opts.publisher) || '';
    const pubDate = (opts && opts.publishedAt) || '';
    const rawUrl = (opts && opts.sourceUrl) || '';
    const safeHref = safe(rawUrl);

    if (titleEl) titleEl.textContent = title;
    if (metaEl) metaEl.textContent = [publisher, pubDate].filter(Boolean).join(' · ');
    if (linkEl) {
      if (safeHref !== '#') {
        linkEl.setAttribute('href', safeHref);
        if (linkEl.classList) linkEl.classList.remove('hidden');
      } else {
        linkEl.setAttribute('href', '#');
        if (linkEl.classList) linkEl.classList.add('hidden');
      }
    }

    if (tp.dialog && typeof tp.dialog.openModal === 'function') {
      tp.dialog.openModal(modal, { triggerEl: opts && opts.triggerEl, onClose: closeArticleReader });
    } else if (modal.classList) {
      modal.classList.remove('hidden');
    }

    const fallbackParas = Array.isArray(opts && opts.fallbackParagraphs) ? opts.fallbackParagraphs : [];
    const episodeId = (opts && opts.episodeId) || '';
    const articleId = (opts && opts.articleId) || '';
    const reqSeq = ++articleReaderSeq;
    if (bodyEl && episodeId && articleId && tp.api && typeof tp.api.apiFetch === 'function') {
      _renderReaderParagraphs(doc, bodyEl, ['Loading saved full article…'], '');
      try {
        const res = await tp.api.apiFetch(
          '/api/episodes/' + encodeURIComponent(episodeId) + '/articles/' + encodeURIComponent(articleId),
          { suppressErrorBanner: true }
        );
        if (reqSeq !== articleReaderSeq) return;
        if (res && res.ok) {
          const data = await res.json();
          if (reqSeq !== articleReaderSeq) return;
          if (data && Array.isArray(data.paragraphs) && data.paragraphs.length) {
            if (titleEl && data.title) titleEl.textContent = String(data.title);
            if (metaEl) {
              metaEl.textContent = [data.publisher || publisher, data.published_at || pubDate].filter(Boolean).join(' · ');
            }
            if (linkEl && data.source_url) {
              const s = safe(data.source_url);
              if (s !== '#') {
                linkEl.setAttribute('href', s);
                if (linkEl.classList) linkEl.classList.remove('hidden');
              } else {
                linkEl.setAttribute('href', '#');
                if (linkEl.classList) linkEl.classList.add('hidden');
              }
            }
            _renderReaderParagraphs(doc, bodyEl, data.paragraphs, '');
            return;
          }
        }
      } catch (e) { /* fall back to summary below */ }
      if (reqSeq !== articleReaderSeq) return;
      _renderReaderParagraphs(
        doc,
        bodyEl,
        fallbackParas,
        fallbackParas.length ? 'Saved full-article body unavailable; showing saved briefing summary.' : ''
      );
      return;
    }

    if (bodyEl) {
      _renderReaderParagraphs(
        doc,
        bodyEl,
        fallbackParas,
        (opts && opts.note) || ''
      );
    }
  }

  function normalizeTextKey(val) {
    return String(val == null ? '' : val).trim().replace(/\s+/g, ' ').toLowerCase();
  }

  function normalizeHeadlineStem(val) {
    return normalizeTextKey(val)
      .replace(/(?:\s+(?:\||-|–|—|·)\s+[^|\-–—·]{1,48})+$/g, '')
      .replace(/[.!?…]+$/g, '')
      .trim();
  }

  function isDuplicateOfHeadline(candidateText, headlineText) {
    const normCand = normalizeTextKey(candidateText);
    const normHead = normalizeTextKey(headlineText);
    if (!normCand || !normHead) return false;
    if (normCand === normHead) return true;
    const stemCand = normalizeHeadlineStem(candidateText);
    const stemHead = normalizeHeadlineStem(headlineText);
    if (stemCand && stemHead && stemCand === stemHead) return true;
    if (normCand.length >= 16 && normHead.startsWith(normCand)) return true;
    if (stemCand.length >= 16 && stemHead.startsWith(stemCand)) return true;
    return false;
  }

  function stripLeadingBulletMarker(val) {
    return String(val == null ? '' : val).replace(/^\s*[-•*‣▪◦]\s+/, '').trim();
  }

  function collectUniqueArticleCitations(briefing) {
    const out = [];
    const seen = new Set();
    const pushList = (list) => {
      if (!Array.isArray(list)) return;
      list.forEach((cit) => {
        if (!cit || !cit.article_id || !cit.version_id || !cit.passage_id) return;
        const key = cit.article_id + '|' + cit.version_id + '|' + cit.passage_id;
        if (seen.has(key)) return;
        seen.add(key);
        out.push(cit);
      });
    };
    if (briefing && Array.isArray(briefing.takeaways)) {
      briefing.takeaways.forEach((tk) => pushList(tk && tk.citations));
    }
    if (briefing && briefing.practical_implication) {
      pushList(briefing.practical_implication.citations);
    }
    if (briefing && briefing.interview_angle) {
      pushList(briefing.interview_angle.citations);
    }
    return out;
  }

  function renderArticleSourcesDrawer(citations, jobMeta, safeHref, versionId) {
    const esc = safeEscapeHtml;
    const validCits = Array.isArray(citations) ? citations : [];
    const passageBtns = validCits.map((cit, idx) =>
      '<button type="button" ' +
      'data-passage-article="' + esc(cit.article_id) + '" ' +
      'data-passage-version="' + esc(cit.version_id) + '" ' +
      'data-passage-id="' + esc(cit.passage_id) + '" ' +
      'data-passage-quote="' + esc(cit.quoted_span || '') + '" ' +
      'data-passage-title="' + esc(jobMeta.articleTitle || '') + '" ' +
      'data-passage-pub="' + esc(jobMeta.publisherName || '') + '" ' +
      'data-passage-url="' + esc(jobMeta.publisherUrl || '') + '" ' +
      'class="tp-inspect-passage tp-pill-btn bc-tbtn-accent py-1 px-3 text-[11px] font-mono">' +
      'Inspect passage #' + (idx + 1) + '</button>'
    ).join('');
    const pubLink = safeHref !== '#'
      ? '<a href="' + esc(safeHref) + '" target="_blank" rel="noopener noreferrer" class="tp-pill-btn text-[11px] py-1 px-3">Read original at ' + esc(jobMeta.publisherName || 'publisher') + ' &#8599;</a>'
      : '';
    const verChip = versionId
      ? '<span class="text-[10.5px] font-mono text-[var(--fg-dim)]">rev ' + esc(String(versionId).slice(0, 10)) + '</span>'
      : '';
    const countLabel = validCits.length
      ? ('Sources &amp; verification (' + validCits.length + (validCits.length === 1 ? ' passage' : ' passages') + ')')
      : 'Sources &amp; verification';
    if (!passageBtns && !pubLink) return '';
    return '<details class="tp-sources-drawer">' +
      '<summary><span>' + countLabel + '</span>' + verChip + '</summary>' +
      '<div class="tp-sources-body">' + passageBtns + pubLink + '</div>' +
      '</details>';
  }

  function renderManagedDomain(container, ep, dom) {
    const tp = global.TechPulse || {};
    const esc = safeEscapeHtml;
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const styles = tp.DOMAIN_STYLES || {};
    const domLabel = (styles[dom] && styles[dom].label) || dom.toUpperCase();
    const jobs = getManagedJobsForDomain(ep, dom);

    if (!jobs.length) {
      if (ep && ep.detail_pending === true) {
        container.innerHTML = '<div class="p-5 rounded-2xl theme-card-bg border space-y-2">' +
          '<h4 class="text-sm font-semibold text-[var(--fg-primary)]">' + esc(domLabel) + ' coverage</h4>' +
          '<p class="text-xs text-[var(--fg-muted)] tp-wrap">Loading episode briefings\u2026</p></div>';
        return;
      }
      const cov = ep.content_availability && ep.content_availability.domains ? ep.content_availability.domains[dom] : null;
      const reason = (cov && cov.reason) || (ep.domain_explanations && ep.domain_explanations[dom]) ||
        (cov && cov.status === 'source_unavailable' ? 'Checked sources unavailable; coverage could not be established.' :
          'No qualified articles selected for this domain.');
      container.innerHTML = '<div class="p-5 rounded-2xl theme-card-bg border space-y-2">' +
        '<h4 class="text-sm font-semibold text-[var(--fg-primary)]">' + esc(domLabel) + ' coverage</h4>' +
        '<p class="text-xs text-[var(--fg-muted)] tp-wrap">' + esc(reason) + '</p></div>';
      return;
    }

    container.innerHTML = '<div class="space-y-4">' + jobs.map((job) => {
      const b = job.briefing || null;
      const articleTitle = (b && b.article_title) || job.article_title || 'Untitled article';
      const publisherName = (b && b.publisher_name) || job.publisher_name || 'Publisher';
      const publisherUrl = (b && b.publisher_url) || job.publisher_url || '';
      const safeHref = safe(publisherUrl);
      const jobMeta = { articleTitle, publisherName, publisherUrl };

      if (job.status !== 'available' || !b) {
        const unit = findSourceUnit(ep, job.article_id, job.version_id);
        const firstPassage = unit && Array.isArray(unit.passages) && unit.passages[0] ? unit.passages[0] : null;
        return '<article data-article-id="' + esc(job.article_id) + '" data-version-id="' + esc(job.version_id) + '" data-job-id="' + esc(job.job_id) + '" class="p-5 rounded-2xl theme-card-bg border space-y-3">' +
          '<div class="flex flex-wrap items-center justify-between gap-2">' +
          '<span class="tp-status-box text-[10.5px] font-mono font-bold py-0.5 px-2.5" data-tone="warn">Briefing unavailable</span>' +
          '<span class="text-xs font-mono text-[var(--fg-muted)]">' + esc(publisherName) + '</span>' +
          '</div>' +
          '<h4 class="font-serif text-lg font-semibold text-[var(--fg-primary)] tp-wrap">' + esc(articleTitle) + '</h4>' +
          '<p class="text-xs text-[var(--fg-muted)] tp-wrap">Reason: ' + esc(job.failure_reason || 'briefing_generation_failed') + '</p>' +
          '<div class="flex flex-wrap items-center gap-2 pt-2 border-t border-[var(--border-subtle)]">' +
          (safeHref !== '#' ? '<a href="' + esc(safeHref) + '" target="_blank" rel="noopener noreferrer" class="tp-pill-btn text-xs py-1 px-3">Read at publisher &#8599;</a>' : '') +
          (firstPassage ? '<button type="button" data-passage-article="' + esc(job.article_id) + '" data-passage-version="' + esc(job.version_id) + '" data-passage-id="' + esc(firstPassage.passage_id) + '" data-passage-title="' + esc(articleTitle) + '" data-passage-pub="' + esc(publisherName) + '" data-passage-url="' + esc(publisherUrl) + '" class="tp-inspect-passage tp-pill-btn bc-tbtn-accent text-xs font-mono py-1 px-3">Inspect saved evidence</button>' : '') +
          (job.manual_retry_allowed !== false ? '<button type="button" data-retry-episode="' + esc(ep.id) + '" data-retry-job="' + esc(job.job_id) + '" data-retry-article="' + esc(job.article_id) + '" data-retry-version="' + esc(job.version_id) + '" class="tp-retry-briefing tp-pill-btn bc-tbtn-warn text-xs py-1 px-3">Retry Briefing</button>' : '') +
          '</div>' +
          '<p data-briefing-retry-status="' + esc(job.job_id) + '" class="text-xs font-mono text-[var(--fg-muted)]"></p>' +
          '</article>';
      }

      const normTitle = normalizeTextKey(articleTitle);
      const stemTitle = normalizeHeadlineStem(articleTitle);
      const seenTakeawayKeys = new Set([normTitle, stemTitle].filter(Boolean));
      const rawSummary = typeof b.summary === 'string' ? b.summary.trim() : '';
      const normSummary = normalizeTextKey(rawSummary);
      const showSummary = Boolean(rawSummary && !isDuplicateOfHeadline(rawSummary, articleTitle));
      if (showSummary) {
        seenTakeawayKeys.add(normSummary);
        const stemSummary = normalizeHeadlineStem(rawSummary);
        if (stemSummary) seenTakeawayKeys.add(stemSummary);
      }

      const dedupedTakeaways = (Array.isArray(b.takeaways) ? b.takeaways : []).filter((tk) => {
        if (!tk || typeof tk.text !== 'string' || !tk.text.trim()) return false;
        if (isDuplicateOfHeadline(tk.text, articleTitle)) return false;
        const key = normalizeTextKey(tk.text);
        const stemKey = normalizeHeadlineStem(tk.text);
        if (!key || seenTakeawayKeys.has(key) || (stemKey && seenTakeawayKeys.has(stemKey))) return false;
        seenTakeawayKeys.add(key);
        if (stemKey) seenTakeawayKeys.add(stemKey);
        return true;
      });

      const takeawaysHtml = dedupedTakeaways.map((tk) => {
        const caveats = Array.isArray(tk.caveats) && tk.caveats.length
          ? '<p class="text-[11.5px] text-[var(--status-warn)] mt-1 tp-wrap">Qualification: ' + esc(tk.caveats.join('; ')) + '</p>'
          : '';
        return '<li class="p-3.5 rounded-xl bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1.5">' +
          '<div class="flex flex-wrap items-center gap-2">' + renderAttributionBadge(tk.attribution_label) + '</div>' +
          '<p class="text-[13.5px] leading-relaxed text-[var(--fg-primary)] tp-measure-78 tp-wrap">' + esc(tk.text) + '</p>' +
          caveats +
          '</li>';
      }).join('');

      const imp = b.practical_implication;
      const showImp = Boolean(
        imp &&
        typeof imp.text === 'string' &&
        imp.text.trim() &&
        !isDuplicateOfHeadline(imp.text, articleTitle) &&
        !seenTakeawayKeys.has(normalizeTextKey(imp.text)) &&
        !seenTakeawayKeys.has(normalizeHeadlineStem(imp.text))
      );
      const impHtml = showImp ? '<div class="p-3.5 rounded-xl bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1.5">' +
        '<div class="flex flex-wrap items-center justify-between gap-2">' +
        '<span class="text-xs font-bold theme-accent-text">Practical Implication</span>' +
        renderAttributionBadge(imp.attribution_label) +
        '</div>' +
        '<p class="text-[13px] leading-relaxed text-[var(--fg-primary)] tp-measure-78 tp-wrap">' + esc(imp.text) + '</p>' +
        (Array.isArray(imp.caveats) && imp.caveats.length ? '<p class="text-[11.5px] text-[var(--status-warn)] tp-wrap">Qualification: ' + esc(imp.caveats.join('; ')) + '</p>' : '') +
        '</div>' : '';

      const angle = b.interview_angle;
      const cleanAnglePoints = (angle && Array.isArray(angle.talking_points))
        ? angle.talking_points.map(stripLeadingBulletMarker).filter(Boolean)
        : [];
      const angleHtml = angle ? '<div class="p-3.5 rounded-xl bg-[var(--bg-card)] border border-[var(--border-subtle)] space-y-1.5">' +
        '<div class="flex flex-wrap items-center justify-between gap-2">' +
        '<h5 class="text-xs font-bold text-[var(--status-warn)]">Interview Angle</h5>' +
        (angle.is_hypothetical ? '<span class="tp-dom-badge" data-domain="arch">' + esc(angle.hypothetical_label || 'Hypothetical scenario') + '</span>' : '') +
        '</div>' +
        '<p class="text-[13px] font-semibold text-[var(--fg-primary)] tp-measure-78 tp-wrap">' + esc(angle.question) + '</p>' +
        (cleanAnglePoints.length
          ? '<ul class="list-disc ml-4 text-xs text-[var(--fg-secondary)] space-y-1 tp-measure-78">' + cleanAnglePoints.map((pt) => '<li class="tp-wrap">' + esc(pt) + '</li>').join('') + '</ul>'
          : '') +
        '</div>' : '';

      const uniqueCitations = collectUniqueArticleCitations(b);
      const sourcesDrawerHtml = renderArticleSourcesDrawer(uniqueCitations, jobMeta, safeHref, job.version_id || '');

      return '<article data-article-id="' + esc(job.article_id) + '" data-version-id="' + esc(job.version_id) + '" data-job-id="' + esc(job.job_id) + '" class="p-5 sm:p-6 rounded-2xl theme-card-bg border space-y-4">' +
        '<div class="flex flex-wrap items-center justify-between gap-2">' +
        '<span class="tp-dom-badge" data-domain="' + esc(dom) + '">' + esc(domLabel) + '</span>' +
        '<span class="text-xs font-mono text-[var(--fg-muted)]">' + esc(publisherName) + '</span>' +
        '</div>' +
        '<div class="space-y-2">' +
        '<h4 class="font-serif text-lg sm:text-xl font-semibold text-[var(--fg-primary)] tp-wrap"><button type="button" class="tp-open-article text-left hover:underline theme-accent-text cursor-pointer" data-reader-episode="' + esc(ep.id || '') + '" data-reader-article="' + esc(job.article_id || '') + '" data-reader-title="' + esc(articleTitle) + '" data-reader-pub="' + esc(publisherName) + '" data-reader-url="' + esc(publisherUrl) + '" data-reader-domain="' + esc(dom) + '">' + esc(articleTitle) + '</button></h4>' +
        (showSummary ? '<p class="text-sm text-[var(--fg-secondary)] leading-relaxed tp-measure-78 tp-wrap">' + esc(rawSummary) + '</p>' : '') +
        '</div>' +
        (takeawaysHtml ? '<div class="space-y-2"><h5 class="text-[11px] font-bold text-[var(--fg-muted)] uppercase font-mono">Key Takeaways</h5><ul class="space-y-2.5">' + takeawaysHtml + '</ul></div>' : '') +
        impHtml +
        angleHtml +
        sourcesDrawerHtml +
        '</article>';
    }).join('') + '</div>';
  }

  function renderStoryDomain(container, ep, dom, display) {
    const tp = global.TechPulse || {};
    const esc = safeEscapeHtml;
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const coverageState = tp.episodes && typeof tp.episodes.coverageState === 'function'
      ? tp.episodes.coverageState
      : () => null;
    const stories = display.stories.filter((story) => story.domain === dom);
    if (!stories.length) {
      const state = coverageState(ep, dom);
      const explanation = display.state === 'invalid' ? 'Article evidence unavailable: invalid story display contract.'
        : state && state.status === 'source_unavailable' ? 'Checked sources unavailable; coverage could not be established.'
          : state && state.status === 'no_received_candidates' ? 'No articles available from checked sources'
            : 'No selected article evidence available for this domain.';
      container.innerHTML = '<div class="p-5 rounded-xl theme-card-bg border"><h4 class="text-sm font-semibold text-[var(--fg-primary)]">' + esc(dom.toUpperCase()) + ' coverage</h4><p class="text-xs text-[var(--fg-muted)] tp-wrap">' + esc(explanation) + '</p></div>';
      return;
    }
    container.innerHTML = '<div class="p-4 sm:p-5 rounded-xl theme-card-bg border space-y-4">' +
      '<div class="flex items-center justify-between gap-2"><span class="tp-dom-badge" data-domain="' + esc(dom) + '">' + esc(dom.toUpperCase()) + '</span></div>' +
      stories.map((story) => {
        const href = safe(story.source_url);
        const sourceEl = href !== '#'
          ? '<a href="' + esc(href) + '" target="_blank" rel="noopener noreferrer" class="text-xs theme-accent-text hover:underline">' + esc(story.source_name) + ' \u00b7 Read source</a>'
          : '<span class="text-xs text-[var(--fg-muted)]">' + esc(story.source_name) + '</span>';
        return '<article data-story-id="' + esc(story.story_id) + '" class="space-y-2 tp-measure-78">' +
          '<h4 class="font-serif text-base font-semibold text-[var(--fg-primary)] tp-wrap"><button type="button" class="tp-open-article text-left hover:underline theme-accent-text cursor-pointer" data-reader-episode="' + esc(ep.id || '') + '" data-reader-title="' + esc(story.source_title) + '" data-reader-pub="' + esc(story.source_name || '') + '" data-reader-url="' + esc(story.source_url || '') + '" data-reader-domain="' + esc(dom) + '">' + esc(story.source_title) + '</button></h4>' +
          (story.summary.length
            ? '<ul class="text-xs text-[var(--fg-secondary)] space-y-2">' + story.summary.map((text) => '<li class="tp-wrap">' + esc(text) + '</li>').join('') + '</ul><p class="text-[10px] text-[var(--fg-dim)]">Received RSS excerpts; article bodies were not acquired.</p>'
            : '<p class="text-xs text-[var(--fg-muted)]">Headline-only evidence; no accepted summary excerpt. Article bodies were not acquired.</p>') +
          sourceEl +
          '</article>';
      }).join('') + '</div>';
  }

  function countDomainStories(ep, dom, hasManagedBriefings, display) {
    const tp = global.TechPulse || {};
    if (!ep || !dom) return 0;
    if (hasManagedBriefings) {
      return getManagedJobsForDomain(ep, dom).length;
    }
    if (display && display.state !== 'absent' && Array.isArray(display.stories)) {
      return display.stories.filter((story) => story && story.domain === dom).length;
    }
    const data = ep.takeaways && ep.takeaways[dom];
    const hasContent = tp.episodes && typeof tp.episodes.hasDomainContent === 'function'
      ? tp.episodes.hasDomainContent(ep, dom)
      : Boolean(data && (data.title || (Array.isArray(data.bullets) && data.bullets.length)));
    if (!hasContent || !data) return 0;
    if (Array.isArray(data.sources) && data.sources.length > 0) return data.sources.length;
    return 1;
  }

  function updateDomainTabCounts(ep, hasManagedBriefings, display) {
    const tp = global.TechPulse || {};
    const doc = global.document;
    if (!doc || !ep) return;
    const allDomains = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    const styles = tp.DOMAIN_STYLES || {};
    let totalCount = 0;

    allDomains.forEach((dom) => {
      const count = countDomainStories(ep, dom, hasManagedBriefings, display);
      totalCount += count;
      const btn = doc.getElementById('tab-btn-' + dom);
      if (!btn) return;
      const storedBase = typeof btn.getAttribute === 'function' ? btn.getAttribute('data-base-label') : '';
      const rawText = String(btn.textContent || '').replace(/\s*\(\d+\)\s*$/, '').trim();
      const baseLabel = storedBase || rawText || (styles[dom] && styles[dom].label) || dom.toUpperCase();
      if (typeof btn.setAttribute === 'function') {
        btn.setAttribute('data-base-label', baseLabel);
        btn.setAttribute('data-story-count', String(count));
        btn.setAttribute('data-empty', count === 0 ? 'true' : 'false');
      }
      btn.textContent = baseLabel + ' (' + count + ')';
    });

    const allBtn = doc.getElementById('tab-btn-all');
    if (allBtn) {
      const storedAllBase = typeof allBtn.getAttribute === 'function' ? allBtn.getAttribute('data-base-label') : '';
      const rawAllText = String(allBtn.textContent || '').replace(/\s*\(\d+\)\s*$/, '').trim();
      const allBase = storedAllBase || rawAllText || 'All Domains';
      if (typeof allBtn.setAttribute === 'function') {
        allBtn.setAttribute('data-base-label', allBase);
        allBtn.setAttribute('data-story-count', String(totalCount));
      }
      allBtn.textContent = allBase + ' (' + totalCount + ')';
    }
  }

  function updateAllDomainContent(ep) {
    const tp = global.TechPulse || {};
    const allDomains = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    const esc = safeEscapeHtml;
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const doc = global.document;
    if (!doc || !ep) return;

    const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
      ? tp.episodes.isManagedEpisode(ep)
      : ep.schema === 'techpulse-managed-episode-v1';
    const hasManagedBriefings = isManaged || Boolean(ep.briefings || ep.briefing_jobs || ep.briefings_by_domain);
    const takeaways = ep.takeaways || {};
    const display = !hasManagedBriefings && tp.episodes && typeof tp.episodes.readStoryDisplay === 'function'
      ? tp.episodes.readStoryDisplay(ep)
      : { state: 'absent', stories: [] };

    allDomains.forEach((dom) => {
      const container = doc.getElementById('content-' + dom);
      if (!container) return;

      if (hasManagedBriefings) {
        renderManagedDomain(container, ep, dom);
        return;
      }

      if (display.state !== 'absent') {
        renderStoryDomain(container, ep, dom, display);
        return;
      }

      const data = takeaways[dom];
      const hasContent = tp.episodes && typeof tp.episodes.hasDomainContent === 'function'
        ? tp.episodes.hasDomainContent(ep, dom)
        : false;
      const hasPassages = tp.episodes && typeof tp.episodes.hasTakeawayPassages === 'function'
        ? tp.episodes.hasTakeawayPassages(ep, dom)
        : false;
      const coverageState = tp.episodes && typeof tp.episodes.coverageState === 'function'
        ? tp.episodes.coverageState(ep, dom)
        : null;

      if (hasContent && data) {
        const bulletsHtml = (data.bullets || []).filter((b) => typeof b === 'string' && b.trim()).map((b) =>
          '<li class="flex items-start gap-2.5">' +
          '<span class="tp-dom-dot mt-1.5" data-domain="' + esc(dom) + '"></span>' +
          '<span class="tp-wrap">' + esc(b) + '</span></li>'
        ).join('');

        const sourcesHtml = (data.sources || []).map((s) => {
          const href = safe(s && s.url);
          if (href === '#') {
            return '<span class="bc-tbtn text-[11px] py-1 px-2.5">' +
              '<span>' + esc(s && s.title) + '</span></span>';
          }
          return '<a href="' + esc(href) + '" target="_blank" rel="noopener noreferrer" class="bc-tbtn text-[11px] py-1 px-2.5">' +
            '<span>' + esc(s && s.title) + ' &#8599;</span></a>';
        }).join('');

        const legacyNotice = ep.legacy_compatibility && ep.legacy_compatibility.label
          ? '<p class="text-[10px] font-mono text-[var(--fg-muted)]">' + esc(ep.legacy_compatibility.label) + (ep.legacy_compatibility.reason ? ' — ' + esc(ep.legacy_compatibility.reason) : '') + '</p>'
          : '';

        container.innerHTML = '<div class="p-4 sm:p-5 rounded-xl theme-card-bg border space-y-4">' +
          '<div class="flex flex-wrap items-center justify-between gap-2">' +
          '<span class="tp-dom-badge" data-domain="' + esc(dom) + '">' + esc(data.badge || dom.toUpperCase()) + '</span>' +
          '<span class="text-[11px] text-[var(--fg-muted)] font-mono">Released: ' + esc(data.release_date || ep.date || 'Date unavailable') + '</span>' +
          '</div>' +
          legacyNotice +
          '<div class="tp-measure-78">' +
          '<h4 class="font-serif text-base sm:text-lg font-semibold text-[var(--fg-primary)] tp-wrap"><button type="button" class="tp-open-article text-left hover:underline theme-accent-text cursor-pointer" data-reader-episode="' + esc(ep.id || '') + '" data-reader-title="' + esc(data.title || '') + '" data-reader-pub="' + esc((data.sources && data.sources[0] && data.sources[0].title) || '') + '" data-reader-date="' + esc(data.release_date || ep.date || '') + '" data-reader-url="' + esc((data.sources && data.sources[0] && data.sources[0].url) || '') + '" data-reader-domain="' + esc(dom) + '">' + esc(data.title) + '</button></h4>' +
          '<ul class="text-xs sm:text-[13.5px] text-[var(--fg-secondary)] space-y-2 mt-2.5">' + bulletsHtml + '</ul>' +
          (hasPassages ? '' : '<p class="text-xs text-[var(--fg-muted)] mt-2.5">No takeaway summary passages recorded for this available domain.</p>') +
          '</div>' +
          (data.interview_framing ? '<div class="p-3.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] space-y-1 tp-measure-78">' +
            '<h5 class="text-xs font-bold text-[var(--status-warn)]">How to Frame in an Interview</h5>' +
            '<p class="text-xs text-[var(--fg-secondary)] tp-wrap">' + esc(data.interview_framing) + '</p></div>' : '') +
          (sourcesHtml ? '<div class="pt-3 border-t border-[var(--border-subtle)] flex flex-wrap items-center gap-2 text-xs"><span class="text-[var(--fg-muted)] font-medium text-[11px]">Primary Sources:</span>' + sourcesHtml + '</div>' : '') +
          '</div>';
      } else {
        const explanation = coverageState && coverageState.status === 'source_unavailable'
          ? 'Checked sources unavailable; coverage could not be established.'
          : coverageState && coverageState.status === 'no_received_candidates'
            ? 'No articles available from checked sources'
            : coverageState ? 'No takeaway summary passages recorded for this available domain.'
              : 'Domain coverage not recorded for this historical episode.';
        container.innerHTML = '<div class="p-5 rounded-xl theme-card-bg border space-y-2"><h4 class="text-sm font-semibold text-[var(--fg-primary)]">' + esc(dom.toUpperCase()) + ' coverage</h4><p class="text-xs text-[var(--fg-muted)] tp-wrap">' + esc(explanation) + '</p></div>';
      }
    });
    updateDomainTabCounts(ep, hasManagedBriefings, display);
    renderSavedPassages(ep);
  }

  function extractFullArticleParagraphs(rawText) {
    if (typeof rawText !== 'string' || !rawText.trim()) return [];
    return rawText
      .trim()
      .split(/\n{2,}/)
      .flatMap((chunk) => chunk.split(/\n(?=(?:\d+\.|-\s))/))
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function bindPassageDelegation() {
    const doc = global.document;
    if (!doc || typeof doc.addEventListener !== 'function' || delegationBound) return;
    delegationBound = true;
    const readerCloseBtn = doc.getElementById('article-reader-close-btn');
    if (readerCloseBtn && typeof readerCloseBtn.addEventListener === 'function') {
      readerCloseBtn.addEventListener('click', closeArticleReader);
    }
    doc.addEventListener('keydown', handleRovingTabKeydown);
    doc.addEventListener('click', (event) => {
      const practiceJump = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('[data-practice-domain]')
        : null;
      if (practiceJump) {
        const dom = practiceJump.getAttribute('data-practice-domain') || '';
        const tp = global.TechPulse || {};
        switchConsoleView('practice');
        if (dom && tp.practice && typeof tp.practice.selectCardByDomain === 'function') {
          tp.practice.selectCardByDomain(dom);
        }
        return;
      }

      const rundownPlay = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('[data-rundown-chapter-index]')
        : null;
      if (rundownPlay) {
        const idx = Number(rundownPlay.getAttribute('data-rundown-chapter-index'));
        const tp = global.TechPulse || {};
        if (tp.audio && typeof tp.audio.selectChapterIndex === 'function') {
          tp.audio.selectChapterIndex(idx, true);
          return;
        }
        const seekRaw = rundownPlay.getAttribute('data-rundown-seek-seconds');
        const seekLabel = rundownPlay.getAttribute('data-rundown-seek-label') || '';
        if (seekRaw !== null && seekRaw !== '' && Number.isFinite(Number(seekRaw)) && typeof global.jumpTo === 'function') {
          global.jumpTo(Number(seekRaw), seekLabel);
        }
        const curEp = getCurrentEpisodeRecord();
        if (curEp && Array.isArray(curEp.chapters) && Number.isInteger(idx) && idx >= 0 && idx < curEp.chapters.length) {
          renderSyncedBriefing(curEp, idx, curEp.chapters);
        }
        return;
      }

      // Clicking anywhere on a chapter card body (outside nested links/buttons) jumps to that chapter
      const cardBodyTarget = event.target && typeof event.target.closest === 'function' && !event.target.closest('a, button')
        ? event.target.closest('.tp-ch-card[data-rundown-index]')
        : null;
      if (cardBodyTarget) {
        const idx = Number(cardBodyTarget.getAttribute('data-rundown-index'));
        const tp = global.TechPulse || {};
        if (tp.audio && typeof tp.audio.selectChapterIndex === 'function') {
          tp.audio.selectChapterIndex(idx, true);
          return;
        }
        const seekRaw = cardBodyTarget.getAttribute('data-rundown-seek-seconds');
        const seekLabel = cardBodyTarget.getAttribute('data-rundown-seek-label') || '';
        if (seekRaw !== null && seekRaw !== '' && Number.isFinite(Number(seekRaw)) && typeof global.jumpTo === 'function') {
          global.jumpTo(Number(seekRaw), seekLabel);
        }
        const curEp = getCurrentEpisodeRecord();
        if (curEp && Array.isArray(curEp.chapters) && Number.isInteger(idx) && idx >= 0 && idx < curEp.chapters.length) {
          renderSyncedBriefing(curEp, idx, curEp.chapters);
        }
        return;
      }

      const feedJump = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('[data-feed-chapter-index]')
        : null;
      if (feedJump) {
        const idx = Number(feedJump.getAttribute('data-feed-chapter-index'));
        const tp = global.TechPulse || {};
        if (tp.audio && typeof tp.audio.selectChapterIndex === 'function') {
          tp.audio.selectChapterIndex(idx, true);
          return;
        }
        const curEp = getCurrentEpisodeRecord();
        if (curEp && Array.isArray(curEp.chapters) && Number.isInteger(idx) && idx >= 0 && idx < curEp.chapters.length) {
          renderSyncedBriefing(curEp, idx, curEp.chapters);
        }
        return;
      }

      const readerTarget = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('.tp-open-article')
        : null;
      if (readerTarget) {
        const curEp = getCurrentEpisodeRecord();
        const dom = readerTarget.getAttribute('data-reader-domain') || '';
        const articleId = readerTarget.getAttribute('data-reader-article') || '';
        const fallbackParas = [];
        let note = '';
        if (curEp) {
          if (articleId) {
            const unit = findSourceUnit(curEp, articleId, '');
            if (unit && Array.isArray(unit.blocks) && unit.blocks.length) {
              unit.blocks.forEach((blk) => {
                if (blk && typeof blk.text === 'string' && blk.text.trim()) fallbackParas.push(blk.text.trim());
              });
            } else if (dom) {
              const jobs = getManagedJobsForDomain(curEp, dom);
              const match = jobs.find((j) => j && j.article_id === articleId);
              if (match && match.briefing) {
                if (match.briefing.summary) fallbackParas.push(String(match.briefing.summary));
                (match.briefing.takeaways || []).forEach((tk) => {
                  if (tk && tk.text) fallbackParas.push('• ' + String(tk.text));
                });
              }
            }
          } else if (dom && curEp.full_articles && typeof curEp.full_articles[dom] === 'string' && curEp.full_articles[dom].trim()) {
            extractFullArticleParagraphs(curEp.full_articles[dom]).forEach((p) => fallbackParas.push(p));
          } else if (dom && curEp.takeaways && curEp.takeaways[dom]) {
            const d = curEp.takeaways[dom];
            note = 'Saved domain briefing summary (full-article readout not archived for this domain).';
            (d.bullets || []).forEach((b) => { if (typeof b === 'string' && b.trim()) fallbackParas.push(b.trim()); });
            if (typeof d.interview_framing === 'string' && d.interview_framing.trim()) {
              fallbackParas.push('How to frame in an interview: ' + d.interview_framing.trim());
            }
          }
        }
        openArticleReader({
          triggerEl: readerTarget,
          episodeId: readerTarget.getAttribute('data-reader-episode') || (curEp && curEp.id) || '',
          articleId,
          title: readerTarget.getAttribute('data-reader-title') || '',
          publisher: readerTarget.getAttribute('data-reader-pub') || '',
          publishedAt: readerTarget.getAttribute('data-reader-date') || '',
          sourceUrl: readerTarget.getAttribute('data-reader-url') || '',
          fallbackParagraphs: fallbackParas,
          note,
        });
        return;
      }

      const retryTarget = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('.tp-retry-briefing')
        : null;
      if (retryTarget) {
        retryBriefingJob(
          retryTarget.getAttribute('data-retry-episode') || '',
          retryTarget.getAttribute('data-retry-job') || '',
          retryTarget.getAttribute('data-retry-article') || '',
          retryTarget.getAttribute('data-retry-version') || ''
        );
        return;
      }

      const target = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('.tp-inspect-passage')
        : null;
      if (!target) return;
      openPassageModal({
        triggerEl: target,
        articleId: target.getAttribute('data-passage-article') || '',
        versionId: target.getAttribute('data-passage-version') || '',
        passageId: target.getAttribute('data-passage-id') || '',
        quotedSpan: target.getAttribute('data-passage-quote') || '',
        articleTitle: target.getAttribute('data-passage-title') || '',
        publisherName: target.getAttribute('data-passage-pub') || '',
        publisherUrl: target.getAttribute('data-passage-url') || '',
      });
    });
    doc.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        if (event.defaultPrevented) return;
        const tp = global.TechPulse || {};
        const hasOpenModal = ['passage-viewer-modal', 'article-reader-modal', 'auth-modal', 'settings-modal'].some((id) => {
          const m = doc.getElementById(id);
          return Boolean(m && m.classList && !m.classList.contains('hidden'));
        });
        if (hasOpenModal && tp.dialog && typeof tp.dialog.openModal === 'function') return;
        const provDrawer = doc.getElementById('system-provenance-drawer');
        if (provDrawer && provDrawer.classList && !provDrawer.classList.contains('hidden')) {
          if (tp.workbench && typeof tp.workbench.closeProvenanceDrawer === 'function') {
            tp.workbench.closeProvenanceDrawer();
            return;
          }
        }
        const leftDrawer = doc.getElementById('left-archive-drawer');
        const rightDrawer = doc.getElementById('right-producer-drawer');
        const anySlideOpen = Boolean(
          (leftDrawer && leftDrawer.getAttribute && leftDrawer.getAttribute('data-mobile-open') === 'true') ||
          (rightDrawer && rightDrawer.getAttribute && (
            rightDrawer.getAttribute('data-mobile-open') === 'true' ||
            rightDrawer.getAttribute('data-open') === 'true' ||
            rightDrawer.getAttribute('data-expanded') === 'true'
          ))
        );
        if (anySlideOpen && tp.workbench && typeof tp.workbench.closeMobileDrawers === 'function') {
          tp.workbench.closeMobileDrawers();
          return;
        }
        if (tp.dialog && typeof tp.dialog.openModal === 'function') return;
        const modal = doc.getElementById('passage-viewer-modal');
        if (modal && !modal.classList.contains('hidden')) {
          closePassageModal();
        }
      }
    });
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.briefings = {
    switchConsoleView,
    renderSyncedBriefing,
    renderSavedPassages,
    switchTab,
    handleRovingTabKeydown,
    updateAllDomainContent,
    renderManagedDomain,
    renderStoryDomain,
    openPassageModal,
    closePassageModal,
    openArticleReader,
    closeArticleReader,
    retryBriefingJob,
    findSourceUnit,
    formatLocator,
    bindPassageDelegation,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), briefings: true };
  global.TechPulse = TechPulse;

  global.switchConsoleView = switchConsoleView;
  global.switchTab = switchTab;
  global.updateAllDomainContent = updateAllDomainContent;
  global.renderStoryDomain = renderStoryDomain;
  global.openPassageModal = openPassageModal;
  global.closePassageModal = closePassageModal;
})(typeof globalThis !== 'undefined' ? globalThis : window);
