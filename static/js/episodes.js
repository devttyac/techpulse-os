/**
 * TechPulse OS — Episode State, Managed Projection, Provenance & Demo Archive Controls
 * (TP30, TP42, TP45, PR #43)
 * Zero embedded sample episodes fallback; zero hardcoded dual-host defaults.
 */
(function (global) {
  'use strict';

  const episodes = {};
  let currentEpisodeId = '';
  let selectionToken = 0;
  const storyDisplayCache = new WeakMap();

  function isManagedEpisode(ep) {
    return Boolean(ep && typeof ep === 'object' && (ep.is_managed === true || ep.schema === 'techpulse-managed-episode-v1'));
  }

  function isDemoEpisode(ep) {
    if (!ep || typeof ep !== 'object') return false;
    if (ep.is_seed_demo === true) return true;
    if (!isManagedEpisode(ep) && /^ep-(?:139|140|141|142)$/.test(String(ep.id || ''))) {
      return true;
    }
    return false;
  }

  function readStoryDisplay(ep) {
    if (!ep || typeof ep !== 'object') return { state: 'absent', stories: [], byId: new Map() };
    if (storyDisplayCache.has(ep)) return storyDisplayCache.get(ep);
    const tp = global.TechPulse || {};
    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
    const isObject = (value) => value && typeof value === 'object' && !Array.isArray(value);
    const nonempty = (value) => typeof value === 'string' && value.trim().length > 0;

    const manifest = ep.story_manifest;
    const synthesis = isObject(ep.pipeline_run) && isObject(ep.pipeline_run.synthesis) ? ep.pipeline_run.synthesis : null;
    const marked = own(ep, 'story_manifest') || own(ep, 'episode_fingerprint') || (synthesis && own(synthesis, 'contract_version'));
    let result = { state: marked ? 'invalid' : 'absent', stories: [], byId: new Map() };

    if (marked && isObject(manifest) && manifest.schema_version === 1 && Array.isArray(manifest.stories)) {
      const byId = new Map();
      const stories = [];
      let valid = true;
      for (const source of manifest.stories) {
        if (!isObject(source) || !nonempty(source.story_id) || byId.has(source.story_id) ||
            !domainIds.includes(source.domain) || !nonempty(source.source_title) ||
            !nonempty(source.source_name) || !nonempty(source.source_url) || safe(source.source_url) === '#') {
          valid = false;
          break;
        }
        const summary = [];
        if (own(source, 'units') || own(source, 'selected_unit_ids')) {
          if (!Array.isArray(source.units) || !Array.isArray(source.selected_unit_ids)) { valid = false; break; }
          const units = new Map();
          for (const unit of source.units) {
            if (!isObject(unit) || !nonempty(unit.unit_id) || units.has(unit.unit_id) ||
                !['title', 'summary'].includes(unit.field) || !nonempty(unit.text)) {
              valid = false;
              break;
            }
            units.set(unit.unit_id, unit);
          }
          const selected = new Set();
          for (const id of source.selected_unit_ids) {
            if (!units.has(id) || selected.has(id)) { valid = false; break; }
            selected.add(id);
          }
          for (const unit of units.values()) {
            if (selected.has(unit.unit_id) && unit.field === 'summary') summary.push(unit.text);
          }
        }
        if (!valid) break;
        const story = {
          story_id: source.story_id,
          domain: source.domain,
          source_title: source.source_title,
          source_name: source.source_name,
          source_url: safe(source.source_url),
          summary
        };
        stories.push(story);
        byId.set(story.story_id, story);
      }
      const joins = [...(Array.isArray(ep.chapters) ? ep.chapters : []), ...(Array.isArray(ep.flashcards) ? ep.flashcards : [])];
      for (const domain of domainIds) {
        const data = isObject(ep.takeaways) ? ep.takeaways[domain] : null;
        for (const source of data && Array.isArray(data.sources) ? data.sources : []) {
          if (isObject(source) && own(source, 'story_id')) {
            joins.push(source, { story_id: source.story_id, domain });
          }
        }
      }
      for (const item of joins) {
        if (isObject(item) && own(item, 'story_id')) {
          const story = byId.get(item.story_id);
          if (!story || (own(item, 'domain') && item.domain !== story.domain)) valid = false;
        }
      }
      if (valid) result = { state: 'valid', stories, byId };
    }
    storyDisplayCache.set(ep, result);
    return result;
  }

  function coverageState(ep, domain) {
    const coverage = ep && ep.content_availability;
    const value = coverage && coverage.schema_version === 1 && coverage.domains ? coverage.domains[domain] : null;
    return value && ['available', 'no_received_candidates', 'source_unavailable', 'no_selected_articles'].includes(value.status) ? value : null;
  }

  function domainTakeaway(ep, domain) {
    const display = readStoryDisplay(ep);
    if (display.state === 'absent') return ((ep && ep.takeaways) || {})[domain];
    const stories = display.stories.filter((story) => story.domain === domain);
    return {
      title: stories.map((story) => story.source_title).join(' \u00b7 '),
      bullets: stories.flatMap((story) => story.summary),
      stories
    };
  }

  function hasTakeawayPassages(ep, domain) {
    const display = readStoryDisplay(ep);
    if (display.state !== 'absent') {
      return display.state === 'valid' && display.stories.some((story) => story.domain === domain && story.summary.length);
    }
    const state = coverageState(ep, domain);
    const data = domainTakeaway(ep, domain);
    return (!state || state.status === 'available') && Boolean(data) &&
      Array.isArray(data.bullets) && data.bullets.some((b) => typeof b === 'string' && b.trim());
  }

  function hasDomainContent(ep, domain) {
    if (!ep || typeof ep !== 'object') return false;
    if (isManagedEpisode(ep) || ep.briefings || ep.briefing_jobs || ep.briefings_by_domain) {
      if (ep.briefings_by_domain && Array.isArray(ep.briefings_by_domain[domain]) && ep.briefings_by_domain[domain].length > 0) {
        return true;
      }
      const jobs = ep.briefing_jobs || ep.briefings;
      if (Array.isArray(jobs) && jobs.some((j) => j && j.primary_domain === domain)) return true;
      const state = coverageState(ep, domain);
      return Boolean(state && state.status === 'available');
    }
    const display = readStoryDisplay(ep);
    if (display.state !== 'absent') {
      return display.state === 'valid' && display.stories.some((story) => story.domain === domain);
    }
    const state = coverageState(ep, domain);
    if (state) return state.status === 'available';
    const data = (ep.takeaways || {})[domain];
    return Boolean(data) && data.status !== 'no_received_candidates' && data.status !== 'source_unavailable' &&
      ((typeof data.title === 'string' && data.title.trim()) || hasTakeawayPassages(ep, domain));
  }

  function applyStatusTone(node, baseCls, tone) {
    if (!node) return;
    node.className = baseCls;
    if (typeof node.setAttribute === 'function') {
      if (tone) node.setAttribute('data-tone', tone);
      else if (typeof node.removeAttribute === 'function') node.removeAttribute('data-tone');
    }
  }

  function renderGenerationProvenance(ep) {
    const doc = global.document;
    if (!doc) return;
    const status = doc.getElementById('ep-generation-status');
    const label = doc.getElementById('ep-generation-label');
    const detail = doc.getElementById('ep-generation-detail');
    if (!status || !label || !detail) return;

    let labelText = 'Generation provenance unavailable';
    let detailText = 'This episode has no supported generation record.';
    let tone = '';

    if (isManagedEpisode(ep)) {
      const unitCount = Array.isArray(ep.article_version_ids) ? ep.article_version_ids.length : 0;
      const presenter = ep.presenter || ep.presenter_name || (ep.narration && ep.narration.presenter_name);
      if (ep.evidence_status === 'unavailable' || ep.error) {
        labelText = 'Managed episode evidence unavailable';
        detailText = String(ep.error || 'Managed episode evidence or state is unavailable or corrupt.');
        tone = 'err';
      } else {
        labelText = 'Managed grounded episode (saved full-article evidence)';
        detailText = 'Saved source units: ' + unitCount +
          (presenter ? ' · Presenter: ' + presenter : '') +
          (ep.timezone_id ? ' · Captured zone: ' + ep.timezone_id : '');
        tone = 'ok';
      }
      label.textContent = labelText;
      detail.textContent = detailText;
      applyStatusTone(status, 'tp-status-box text-xs space-y-1', tone);
      return;
    }

    const run = ep && ep.pipeline_run;
    const synthesis = run && typeof run === 'object' && !Array.isArray(run) && run.schema_version === 1
      ? run.synthesis : null;
    const display = readStoryDisplay(ep);
    if (display.state === 'valid' && synthesis && synthesis.contract_version === 1) {
      const labels = {
        model_assisted_selection: 'Model-assisted evidence selection',
        deterministic_selection: 'Deterministic evidence selection',
        mixed_selection: 'Mixed evidence selection'
      };
      if (Object.prototype.hasOwnProperty.call(labels, synthesis.path)) {
        labelText = labels[synthesis.path];
        detailText = 'Uses received RSS excerpts; article bodies were not acquired. Headline-only stories have no accepted summary excerpt. Publisher claims are not independently verified.';
        tone = synthesis.path === 'deterministic_selection' ? 'warn' : 'info';
      }
    } else if (display.state === 'absent' && synthesis && typeof synthesis === 'object' && !Array.isArray(synthesis)) {
      if (synthesis.path === 'llm' && typeof synthesis.model === 'string' && synthesis.model.trim()) {
        labelText = 'Model-generated (LLM)';
        detailText = 'Synthesis model: ' + synthesis.model +
          (ep.content_basis === 'rss_summaries' ? ' · Uses received RSS summaries; article bodies were not acquired.' : ' · Article content basis not recorded.');
        tone = 'info';
      } else if (synthesis.path === 'deterministic_fallback' && synthesis.model === null) {
        labelText = 'Deterministic fallback';
        detailText = ep.fallback_content === 'source_derived'
          ? 'Narration, flashcards and domain takeaways use received RSS summaries; article bodies were not acquired.'
          : 'Main narration and flashcards use fixed templates; domain takeaways use feed summaries.';
        tone = 'warn';
      }
    }

    label.textContent = labelText;
    detail.textContent = detailText;
    applyStatusTone(status, 'tp-status-box text-xs space-y-1', tone);
  }

  function renderLifecycleAuditState(lifecycleOrAudit) {
    const doc = global.document;
    if (!doc) return;
    const containers = [
      doc.getElementById('ep-lifecycle-status'),
      doc.getElementById('lifecycle-audit-banner')
    ].filter(Boolean);
    if (!containers.length) return;

    if (!lifecycleOrAudit || typeof lifecycleOrAudit !== 'object') {
      containers.forEach((el) => {
        el.textContent = '';
        el.classList.add('hidden');
      });
      return;
    }

    const phase = lifecycleOrAudit.phase || '';
    const status = lifecycleOrAudit.status || '';
    const observed = lifecycleOrAudit.observed_effect || '';
    const auditComplete = lifecycleOrAudit.audit_completed;
    const pendingCount = Number.isInteger(lifecycleOrAudit.pending)
      ? lifecycleOrAudit.pending
      : (Array.isArray(lifecycleOrAudit.pending_tombstones) ? lifecycleOrAudit.pending_tombstones.length : 0);

    let text = '';
    let tone = '';

    if (phase === 'pre_effect' || status === 'blocked_pre_effect') {
      text = 'Operation blocked before effect — pre-effect audit authorization failed. Prior state and files remain unchanged.';
      tone = 'err';
    } else if (
      phase === 'post_unlink' ||
      status === 'incomplete_audit' ||
      status === 'pending_reconciliation' ||
      lifecycleOrAudit.cleanup_incomplete === true ||
      lifecycleOrAudit.reconciliation_required === true ||
      lifecycleOrAudit.lifecycle_audit === 'incomplete_pending_reconciliation' ||
      pendingCount > 0 ||
      auditComplete === false
    ) {
      const effectText = (observed === 'verified_removed' || lifecycleOrAudit.observed_removed > 0 ||
        (Array.isArray(lifecycleOrAudit.tombstones) && lifecycleOrAudit.tombstones.length > 0))
        ? 'File removal verified; completion not recorded.'
        : 'File removal outcome unknown; completion not recorded.';
      text = 'Cleanup incomplete — audit completion failed; reconciliation required. ' + effectText + ' Pending reconciliation; further destructive cleanup is blocked.';
      tone = 'warn';
    } else if (status === 'blocked' || status === 'blocked_unknown_ownership') {
      text = 'Cleanup blocked by unknown ownership or active reference; retained files remain untouched.';
      tone = 'warn';
    } else if (status === 'retired' || lifecycleOrAudit.retired === true) {
      text = 'Episode retired — media and retained assets marked retired.';
      tone = '';
    }

    containers.forEach((el) => {
      if (!text) {
        el.textContent = '';
        el.classList.add('hidden');
      } else {
        el.textContent = text;
        applyStatusTone(el, 'tp-status-box text-[11px] font-mono tp-wrap', tone);
      }
    });
  }

  function renderEpisodeContext(ep) {
    const doc = global.document;
    if (!doc || !ep) return;

    const demoBadge = doc.getElementById('ep-demo-badge');
    if (demoBadge && demoBadge.classList) {
      if (isDemoEpisode(ep)) demoBadge.classList.remove('hidden');
      else demoBadge.classList.add('hidden');
    }

    const hostsEl = doc.getElementById('ep-hosts');
    if (hostsEl) {
      const voiceLabel = ep.voiceover && typeof ep.voiceover.label === 'string' && ep.voiceover.label.trim()
        ? ep.voiceover.label.trim()
        : '';
      const presenter = ep.presenter || ep.presenter_name || (ep.narration && ep.narration.presenter_name);
      if (voiceLabel) {
        hostsEl.textContent = voiceLabel;
      } else if (ep.is_seed_demo === true) {
        hostsEl.textContent = 'Marcus & Elena \u00b7 Demo Briefing';
      } else if (isManagedEpisode(ep)) {
        hostsEl.textContent = (typeof presenter === 'string' && presenter.trim())
          ? 'Presenter: ' + presenter.trim()
          : 'Presenter metadata unavailable';
      } else if (typeof ep.hosts === 'string' && ep.hosts.trim()) {
        hostsEl.textContent = ep.hosts.trim();
      } else if (typeof presenter === 'string' && presenter.trim()) {
        hostsEl.textContent = 'Presenter: ' + presenter.trim();
      } else {
        hostsEl.textContent = 'Presenter metadata unavailable';
      }
    }

    const dateEl = doc.getElementById('ep-captured-date');
    if (dateEl) {
      const capturedDate = (ep.window && ep.window.local_date) || ep.date || 'Date unknown';
      dateEl.textContent = 'Captured date: ' + capturedDate;
    }

    const zoneEl = doc.getElementById('ep-captured-timezone');
    if (zoneEl) {
      const zone = ep.timezone_id || ep.zone || 'Unknown';
      zoneEl.textContent = 'Captured zone: ' + zone;
    }

    const winEl = doc.getElementById('ep-captured-window');
    if (winEl) {
      if (ep.window && ep.window.lower_date && ep.window.local_date) {
        winEl.textContent = 'Window: ' + ep.window.lower_date + ' to ' + ep.window.local_date;
        if (ep.window.lower_utc && ep.window.upper_utc) {
          winEl.setAttribute('title', 'UTC: ' + ep.window.lower_utc + ' to ' + ep.window.upper_utc);
        }
        winEl.classList.remove('hidden');
      } else {
        winEl.textContent = '';
        winEl.classList.add('hidden');
      }
    }

    const legacyEl = doc.getElementById('ep-legacy-status');
    if (legacyEl) {
      if (ep.legacy_compatibility && ep.legacy_compatibility.label) {
        legacyEl.textContent = ep.legacy_compatibility.label +
          (ep.legacy_compatibility.reason ? ' — ' + ep.legacy_compatibility.reason : '');
        legacyEl.classList.remove('hidden');
      } else {
        legacyEl.textContent = '';
        legacyEl.classList.add('hidden');
      }
    }

    const combinedLifecycle = (ep.lifecycle_state || ep.audit_state)
      ? { ...(ep.audit_state || {}), ...(ep.lifecycle_state || {}) }
      : null;
    renderLifecycleAuditState(combinedLifecycle);
  }

  function renderTapeShelf() {
    const doc = global.document;
    if (!doc) return;
    const shelf = doc.getElementById('tape-shelf-list');
    const purgeDemoBtn = doc.getElementById('remove-demo-episodes-btn');
    const records = Object.values(episodes);
    const hasDemos = records.some((ep) => isDemoEpisode(ep));
    if (purgeDemoBtn && purgeDemoBtn.classList) {
      if (hasDemos) purgeDemoBtn.classList.remove('hidden');
      else purgeDemoBtn.classList.add('hidden');
    }
    if (!shelf) return;
    if (!records.length) {
      shelf.textContent = '';
      return;
    }
    if (typeof doc.createElement === 'function' && typeof shelf.replaceChildren === 'function') {
      const frag = [];
      records.forEach((ep) => {
        if (!ep || typeof ep !== 'object') return;
        const btn = doc.createElement('button');
        btn.type = 'button';
        btn.className = 'bc-tape' + (ep.id === currentEpisodeId ? ' active' : '');
        btn.setAttribute('data-episode-id', ep.id);
        btn.setAttribute('aria-pressed', String(ep.id === currentEpisodeId));
        if (typeof btn.addEventListener === 'function') {
          btn.addEventListener('click', () => {
            changeEpisode(ep.id);
            const tpRef = global.TechPulse || {};
            if (tpRef.workbench && typeof tpRef.workbench.closeMobileDrawers === 'function') {
              tpRef.workbench.closeMobileDrawers();
            }
          });
        }
        const row = doc.createElement('div');
        row.className = 'bc-tape-row';
        const leftWrap = doc.createElement('span');
        leftWrap.className = 'inline-flex items-center gap-1.5';
        const num = doc.createElement('span');
        num.textContent = 'EP #' + (ep.episode_number ?? ep.id.replace('ep-', ''));
        leftWrap.appendChild(num);
        if (isDemoEpisode(ep)) {
          const demoTag = doc.createElement('span');
          demoTag.className = 'tp-demo-pill';
          demoTag.textContent = '[DEMO]';
          leftWrap.appendChild(demoTag);
        }
        const dur = doc.createElement('span');
        dur.textContent = ep.duration || '00:00';
        row.appendChild(leftWrap);
        row.appendChild(dur);
        const title = doc.createElement('div');
        title.className = 'bc-tape-title';
        title.textContent = ep.title || ('Episode ' + ep.id);
        btn.appendChild(row);
        btn.appendChild(title);
        frag.push(btn);
      });
      shelf.replaceChildren(...frag);
    }
  }

  async function purgeDemoEpisodes() {
    const tp = global.TechPulse || {};
    const doc = global.document;
    const btn = doc ? doc.getElementById('remove-demo-episodes-btn') : null;
    if (!tp.api || typeof tp.api.apiFetch !== 'function') return { ok: false };
    if (btn) btn.disabled = true;
    try {
      const res = await tp.api.apiFetch('/api/episodes/demo-seed/purge', {
        method: 'POST',
        suppressErrorBanner: false,
      });
      let body = null;
      try { body = await res.json(); } catch (e) { body = null; }
      if (!res.ok) {
        return { ok: false, status: res.status, data: body };
      }
      currentEpisodeId = '';
      await loadEpisodesFromBackend();
      return { ok: true, data: body };
    } catch (e) {
      return { ok: false, reason: 'network_error' };
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function applyEpisodeToDom(ep, epId) {
    const doc = global.document;
    const tp = global.TechPulse || {};
    if (!doc || !ep) return;

    currentEpisodeId = epId;
    renderTapeShelf();
    readStoryDisplay(ep);
    renderGenerationProvenance(ep);
    renderEpisodeContext(ep);

    const select = doc.getElementById('episode-select');
    if (select && select.value !== epId) select.value = epId;

    const titleEl = doc.getElementById('ep-title');
    if (titleEl) titleEl.textContent = ep.title || ('Episode ' + epId);

    const rawNum = ep.episode_number !== undefined && ep.episode_number !== null
      ? ep.episode_number
      : String(epId || '').replace(/^ep-/, '');
    const epNum = String(rawNum || '—');
    const heroNumEl = doc.getElementById('hero-ep-number');
    if (heroNumEl) heroNumEl.textContent = epNum;
    const miniNumEl = doc.getElementById('mini-art-ep-num');
    if (miniNumEl) miniNumEl.textContent = epNum;

    const hostCountEl = doc.getElementById('hero-host-count');
    if (hostCountEl) {
      const dualHost = Boolean(
        ep.is_seed_demo === true ||
        (ep.voiceover && typeof ep.voiceover.label === 'string' && ep.voiceover.label.includes('&')) ||
        (typeof ep.hosts === 'string' && ep.hosts.includes('&'))
      );
      hostCountEl.textContent = dualHost ? '2 Hosts' : 'Studio';
    }

    const dekEl = doc.getElementById('hero-ep-dek');
    if (dekEl) {
      const chCount = Array.isArray(ep.chapters) ? ep.chapters.length : 0;
      dekEl.textContent = (typeof ep.subtitle === 'string' && ep.subtitle.trim())
        ? ep.subtitle.trim()
        : (chCount > 0
          ? (chCount + ' technical briefings synthesized into a natural studio podcast with instant chapter jumps, full reading notes, and grounded Producer AI chat.')
          : 'Technical briefings synthesized into an interactive studio podcast with instant chapter jumps, reading notes, and grounded Producer AI chat.');
    }

    const durationBadge = doc.getElementById('ep-duration-badge');
    if (durationBadge) durationBadge.textContent = ep.duration || '00:00';

    const totalTimeEl = doc.getElementById('total-time');
    if (totalTimeEl) totalTimeEl.textContent = ep.duration || '00:00';

    const curTimeEl = doc.getElementById('current-time');
    if (curTimeEl) curTimeEl.textContent = '00:00';

    const progBar = doc.getElementById('progress-bar');
    if (progBar) progBar.style.width = '0%';

    const scrubber = doc.getElementById('audio-scrubber');
    if (scrubber) scrubber.value = '0';

    if (tp.audio) {
      if (typeof tp.audio.initAudioSource === 'function') tp.audio.initAudioSource(epId);
      if (typeof tp.audio.renderChapters === 'function') tp.audio.renderChapters(ep);
      if (typeof tp.audio.updateRevoiceControls === 'function') tp.audio.updateRevoiceControls(ep);
    }
    if (tp.briefings && typeof tp.briefings.updateAllDomainContent === 'function') {
      tp.briefings.updateAllDomainContent(ep);
    }
    if (tp.practice && typeof tp.practice.setEpisodeCards === 'function') {
      tp.practice.setEpisodeCards(ep);
    }
    if (tp.export && typeof tp.export.onEpisodeChanged === 'function') {
      tp.export.onEpisodeChanged(epId);
    }

    if (tp.chat && typeof tp.chat.onEpisodeSelected === 'function') {
      tp.chat.onEpisodeSelected(ep, epId);
    } else {
      const chatBadge = doc.getElementById('chat-ep-badge');
      if (chatBadge) {
        const epNum = ep.episode_number || epId.replace('ep-', '');
        chatBadge.textContent = 'Episode #' + epNum + ' selected';
      }
    }
  }

  function needsDetailFetch(ep) {
    if (!ep || typeof ep !== 'object') return false;
    if (ep.detail_loaded === true) return false;
    if (ep.summary_only === true) return true;
    return isManagedEpisode(ep) && !ep.briefings && !ep.briefing_jobs && !ep.briefings_by_domain &&
      !ep.source_units && !ep.takeaways;
  }

  async function changeEpisode(epId) {
    const ep = episodes[epId];
    if (!ep) {
      if (!Object.keys(episodes).length) {
        const doc = global.document;
        const titleEl = doc ? doc.getElementById('ep-title') : null;
        if (!titleEl || !titleEl.textContent) {
          clearEpisodeView('No episodes available yet.');
        } else {
          renderGenerationProvenance({});
        }
      }
      return;
    }
    const token = ++selectionToken;

    if (!needsDetailFetch(ep)) {
      ep.detail_pending = false;
      applyEpisodeToDom(ep, epId);
      return;
    }

    ep.detail_pending = true;
    applyEpisodeToDom(ep, epId);
    const tp = global.TechPulse || {};
    if (!tp.api || typeof tp.api.apiFetch !== 'function') return;

    try {
      const res = await tp.api.apiFetch('/api/episodes/' + encodeURIComponent(epId), {
        suppressErrorBanner: true,
      });
      if (token !== selectionToken) return;
      ep.detail_pending = false;
      if (!res.ok) {
        const doc = global.document;
        const msg = 'Selected episode detail could not be loaded (HTTP ' + res.status + ').';
        const labelEl = doc ? doc.getElementById('ep-generation-label') : null;
        const detailEl = doc ? doc.getElementById('ep-generation-detail') : null;
        const statusEl = doc ? doc.getElementById('ep-generation-status') : null;
        if (labelEl) labelEl.textContent = 'Episode detail unavailable';
        if (detailEl) detailEl.textContent = msg;
        applyStatusTone(statusEl, 'tp-status-box text-xs space-y-1', 'err');
        const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
        if (doc) {
          for (const dom of domainIds) {
            const panel = doc.getElementById('content-' + dom);
            if (panel) panel.textContent = msg;
          }
        }
        return;
      }
      const detailed = await res.json();
      if (token !== selectionToken) return;
      if (detailed && typeof detailed === 'object' && detailed.id === epId) {
        detailed.detail_loaded = true;
        detailed.detail_pending = false;
        episodes[epId] = detailed;
        applyEpisodeToDom(detailed, epId);
      }
    } catch (e) {
      if (token !== selectionToken) return;
      ep.detail_pending = false;
      const doc = global.document;
      const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
      if (doc) {
        for (const dom of domainIds) {
          const panel = doc.getElementById('content-' + dom);
          if (panel) panel.textContent = 'Selected episode detail could not be loaded.';
        }
      }
    }
  }

  function clearEpisodeView(message) {
    selectionToken++;
    currentEpisodeId = '';
    const doc = global.document;
    const tp = global.TechPulse || {};
    if (!doc) return;

    const title = doc.getElementById('ep-title');
    if (title) title.textContent = message;

    const purgeDemoBtn = doc.getElementById('remove-demo-episodes-btn');
    if (purgeDemoBtn && purgeDemoBtn.classList) purgeDemoBtn.classList.add('hidden');
    const demoBadge = doc.getElementById('ep-demo-badge');
    if (demoBadge && demoBadge.classList) demoBadge.classList.add('hidden');

    for (const id of [
      'ep-hosts', 'ep-duration-badge', 'total-time', 'chapters-list', 'tape-shelf-list',
      'chat-starter-chips', 'chat-ep-badge', 'ep-captured-date',
      'ep-captured-timezone', 'ep-captured-window', 'ep-legacy-status', 'audio-voice-info',
      'synced-story-points', 'synced-story-actions', 'synced-story-source', 'saved-passages-list',
      'chapter-rundown-list'
    ]) {
      const el = doc.getElementById(id);
      if (el) el.textContent = '';
    }
    const playerCh = doc.getElementById('player-active-chapter');
    if (playerCh) playerCh.textContent = message;
    const rundownSection = doc.getElementById('chapter-rundown-section');
    if (rundownSection && rundownSection.classList) rundownSection.classList.add('hidden');
    const syncedKicker = doc.getElementById('synced-story-kicker');
    if (syncedKicker) syncedKicker.textContent = 'PLAYING NOW';
    const syncedTitle = doc.getElementById('synced-story-title');
    if (syncedTitle) syncedTitle.textContent = message;
    const syncedSummary = doc.getElementById('synced-story-summary');
    if (syncedSummary) syncedSummary.textContent = '';
    const passagesCount = doc.getElementById('saved-passages-count');
    if (passagesCount) passagesCount.textContent = '0 units';
    const chCounter = doc.getElementById('console-ch-counter');
    if (chCounter) chCounter.textContent = 'Ch 0 of 0';
    const upNext = doc.getElementById('up-next-card');
    if (upNext && upNext.classList) upNext.classList.add('hidden');

    const select = doc.getElementById('episode-select');
    if (select) {
      select.innerHTML = '';
      select.value = '';
      select.disabled = true;
    }

    if (tp.audio) {
      tp.audio.clearAudio();
      tp.audio.showAudioStatus('No episode audio available.', true);
      if (typeof tp.audio.updateRevoiceControls === 'function') tp.audio.updateRevoiceControls(null);
    }

    const progress = doc.getElementById('progress-bar');
    if (progress) progress.style.width = '0%';
    const scrubber = doc.getElementById('audio-scrubber');
    if (scrubber) scrubber.value = '0';

    const currentTime = doc.getElementById('current-time');
    if (currentTime) currentTime.textContent = '00:00';

    const play = doc.getElementById('play-btn');
    if (play) play.disabled = true;

    if (tp.practice && typeof tp.practice.setEpisodeCards === 'function') {
      tp.practice.setEpisodeCards(null);
    }
    renderGenerationProvenance({});
    renderLifecycleAuditState(null);

    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    for (const domain of domainIds) {
      const el = doc.getElementById('content-' + domain);
      if (el) el.textContent = message;
    }

    if (tp.chat && typeof tp.chat.onEpisodeCleared === 'function') {
      tp.chat.onEpisodeCleared(message);
    } else {
      const thread = doc.getElementById('chat-messages');
      if (thread) thread.textContent = 'No episode selected. Article evidence is unavailable.';
    }
  }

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

  function populateEpisodeCatalog(episodeList) {
    const doc = global.document;
    const esc = safeEscapeHtml;
    const previous = currentEpisodeId;
    for (const id of Object.keys(episodes)) delete episodes[id];
    episodeList.forEach((ep) => {
      if (ep && typeof ep.id === 'string') episodes[ep.id] = ep;
    });
    const records = Object.values(episodes);
    if (!records.length) {
      clearEpisodeView('No episodes available yet.');
      return '';
    }
    const select = doc ? doc.getElementById('episode-select') : null;
    if (select) {
      select.disabled = false;
      select.innerHTML = records.map((ep) => {
        const demoPrefix = isDemoEpisode(ep) ? '[DEMO] ' : '';
        return '<option value="' + esc(ep.id) + '">' + demoPrefix + '#' + esc(ep.episode_number ?? ep.id) +
          ' (' + esc(ep.date || (ep.window && ep.window.local_date) || 'Unknown date') + ') \u2014 ' +
          esc(String(ep.title || '').substring(0, 45)) + '</option>';
      }).join('');
    }
    return episodes[previous] ? previous : records[0].id;
  }

  function readBootInitialState() {
    const doc = global.document;
    if (!doc || typeof doc.getElementById !== 'function') return null;
    const node = doc.getElementById('tp-initial-state');
    if (!node) return null;
    const raw = typeof node.textContent === 'string' ? node.textContent.trim() : '';
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw);
      return (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) ? parsed : null;
    } catch (e) {
      return null;
    }
  }

  async function loadEpisodesFromBackend() {
    const tp = global.TechPulse || {};
    try {
      const res = await tp.api.apiFetch('/api/episodes');
      if (!res.ok) {
        if (!currentEpisodeId) clearEpisodeView('Episode history unavailable.');
        return;
      }
      const data = await res.json();
      if (!Array.isArray(data.episodes)) throw new Error('Invalid episode list');
      const targetId = populateEpisodeCatalog(data.episodes);
      if (!targetId) return;
      await changeEpisode(targetId);
    } catch (e) {
      if (!currentEpisodeId) clearEpisodeView('Episode history unavailable.');
    }
  }

  async function initApp() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.initTheme === 'function') tp.api.initTheme();
    if (tp.audio && typeof tp.audio.bindAudioEvents === 'function') tp.audio.bindAudioEvents();
    if (tp.briefings && typeof tp.briefings.bindPassageDelegation === 'function') {
      tp.briefings.bindPassageDelegation();
    }
    if (tp.practice && typeof tp.practice.bindPracticeEvents === 'function') {
      tp.practice.bindPracticeEvents();
    }

    // Verify local compiled stylesheet sentinel (defined only in static/styles.css)
    if (global.document && typeof global.getComputedStyle === 'function' && global.document.documentElement) {
      try {
        const rootStyle = global.getComputedStyle(global.document.documentElement);
        if (rootStyle && typeof rootStyle.getPropertyValue === 'function') {
          const loaded = rootStyle.getPropertyValue('--tp-styles-loaded').trim();
          if (loaded !== '1' && tp.api && typeof tp.api.reportAssetError === 'function') {
            tp.api.reportAssetError('css', '/static/styles.css');
          }
        }
      } catch (e) { /* ignore in non-browser VM */ }
    }

    const boot = readBootInitialState();
    if (boot) {
      if (boot.health_ready === true && tp.health && typeof tp.health.updateLiveStatusBadge === 'function') {
        tp.health.updateLiveStatusBadge('ready', 'Server healthy');
      }

      let authHydrated = false;
      if (boot.auth_status && typeof boot.auth_status === 'object' && tp.auth && typeof tp.auth.applyInitialAuthStatus === 'function') {
        tp.auth.applyInitialAuthStatus(boot.auth_status, { autoOpenWelcomeSetup: true });
        authHydrated = true;
      }

      let episodesHydrated = false;
      if (Array.isArray(boot.episodes) && boot.episodes.length > 0) {
        const targetId = populateEpisodeCatalog(boot.episodes);
        if (targetId) {
          changeEpisode(targetId);
        }
        episodesHydrated = true;
      } else if (Array.isArray(boot.episodes) && boot.episodes.length === 0) {
        clearEpisodeView('No episodes available yet.');
        episodesHydrated = true;
      } else {
        clearEpisodeView('Loading episode history\u2026');
      }

      if (tp.chat && typeof tp.chat.initChat === 'function') tp.chat.initChat();
      if (tp.settings && typeof tp.settings.initSettings === 'function') tp.settings.initSettings();

      if (!authHydrated && tp.auth && typeof tp.auth.initAuth === 'function') {
        try {
          await tp.auth.initAuth({ autoOpenWelcomeSetup: true });
        } catch (e) { /* allow fallback UI load */ }
      }
      if (!episodesHydrated) {
        loadEpisodesFromBackend();
      }
      if (tp.health && typeof tp.health.initHealth === 'function') {
        tp.health.initHealth();
        if (boot.health_ready !== true && typeof tp.health.checkServerHealthz === 'function') {
          tp.health.checkServerHealthz();
        }
      } else {
        if (typeof global.renderSourceHealth === 'function') global.renderSourceHealth(null);
        if (typeof global.pollRefreshStatus === 'function') global.pollRefreshStatus();
      }
      return;
    }

    clearEpisodeView('Loading episode history\u2026');

    if (tp.auth && typeof tp.auth.initAuth === 'function') {
      try {
        await tp.auth.initAuth({ autoOpenWelcomeSetup: true });
      } catch (e) { /* allow fallback UI load */ }
    }

    loadEpisodesFromBackend();
    if (tp.chat && typeof tp.chat.initChat === 'function') tp.chat.initChat();
    if (tp.settings && typeof tp.settings.initSettings === 'function') tp.settings.initSettings();
    if (tp.health && typeof tp.health.initHealth === 'function') {
      tp.health.initHealth();
      if (typeof tp.health.checkServerHealthz === 'function') tp.health.checkServerHealthz();
    } else {
      if (typeof global.renderSourceHealth === 'function') global.renderSourceHealth(null);
      if (typeof global.pollRefreshStatus === 'function') global.pollRefreshStatus();
    }
  }

  if (global.window && typeof global.window.addEventListener === 'function') {
    global.window.addEventListener('DOMContentLoaded', initApp);
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.state = {
    ...(TechPulse.state || {}),
    getCurrentEpisodeId: () => currentEpisodeId,
    getEpisode: (id) => episodes[id || currentEpisodeId] || null,
    getCurrentEpisode: () => episodes[currentEpisodeId] || null,
    getAllEpisodes: () => Object.values(episodes),
    getSelectionToken: () => selectionToken,
  };
  TechPulse.episodes = {
    isManagedEpisode,
    isDemoEpisode,
    getCurrentEpisode: () => episodes[currentEpisodeId] || null,
    readStoryDisplay,
    coverageState,
    domainTakeaway,
    hasTakeawayPassages,
    hasDomainContent,
    renderGenerationProvenance,
    renderLifecycleAuditState,
    renderEpisodeContext,
    changeEpisode,
    clearEpisodeView,
    loadEpisodesFromBackend,
    purgeDemoEpisodes,
    initApp,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), episodes: true };
  global.TechPulse = TechPulse;

  global.episodes = episodes;
  global.isManagedEpisode = isManagedEpisode;
  global.isDemoEpisode = isDemoEpisode;
  global.readStoryDisplay = readStoryDisplay;
  global.coverageState = coverageState;
  global.domainTakeaway = domainTakeaway;
  global.hasTakeawayPassages = hasTakeawayPassages;
  global.hasDomainContent = hasDomainContent;
  global.renderGenerationProvenance = renderGenerationProvenance;
  global.renderLifecycleAuditState = renderLifecycleAuditState;
  global.changeEpisode = changeEpisode;
  global.clearEpisodeView = clearEpisodeView;
  global.loadEpisodesFromBackend = loadEpisodesFromBackend;
  global.purgeDemoEpisodes = purgeDemoEpisodes;
})(typeof globalThis !== 'undefined' ? globalThis : window);
