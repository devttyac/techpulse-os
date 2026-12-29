/**
 * TechPulse OS — Recorded Per-Stage Source Health & Generate Episode Controls (TP29, TP40)
 * Strictly separates latest attempt, last completed check, and selected episode coverage.
 * Reading health never triggers acquisition or LLM calls.
 */
(function (global) {
  'use strict';

  const STAGE_ORDER = ['discovery', 'transport', 'admission', 'curation', 'generation'];
  const LIVE_STATUS_LABELS = {
    checking: 'CHECKING',
    ready: 'READY',
    syncing: 'SYNCING',
    blocked: 'BLOCKED',
    offline: 'OFFLINE',
  };
  let pollTimer = null;
  let pollRetryCount = 0;
  const MAX_POLL_RETRIES = 5;
  let lastLiveState = 'checking';
  let lastHealthz = { state: 'checking', detail: 'Checking server health' };
  let lastRefresh = { state: null, detail: '' };
  let lastRefreshRunning = false;

  const STATUS_PRECEDENCE = {
    offline: 4,
    blocked: 3,
    syncing: 2,
    ready: 1,
    checking: 0,
  };

  function recomputeLiveStatusBadge() {
    if (lastHealthz.state === 'offline') {
      return applyLiveStatusBadge('offline', lastHealthz.detail);
    }
    if (!lastRefresh.state) {
      return applyLiveStatusBadge(lastHealthz.state, lastHealthz.detail);
    }
    if (lastHealthz.state === 'blocked' && lastRefresh.state !== 'offline') {
      return applyLiveStatusBadge('blocked', lastHealthz.detail);
    }
    if (lastHealthz.state === 'syncing') {
      return applyLiveStatusBadge(lastRefresh.state, lastRefresh.detail);
    }
    const hRank = STATUS_PRECEDENCE[lastHealthz.state] ?? 0;
    const rRank = STATUS_PRECEDENCE[lastRefresh.state] ?? 0;
    if (rRank >= hRank) {
      return applyLiveStatusBadge(lastRefresh.state, lastRefresh.detail || lastHealthz.detail);
    }
    return applyLiveStatusBadge(lastHealthz.state, lastHealthz.detail);
  }

  function applyLiveStatusBadge(state, detail) {
    const normalized = Object.prototype.hasOwnProperty.call(LIVE_STATUS_LABELS, state) ? state : 'offline';
    lastLiveState = normalized;
    const badge = el('live-status-badge');
    const textEl = el('live-status-text');
    if (badge && typeof badge.setAttribute === 'function') {
      badge.setAttribute('data-state', normalized);
      badge.setAttribute('title', detail ? String(detail) : LIVE_STATUS_LABELS[normalized]);
    }
    if (textEl) {
      textEl.textContent = LIVE_STATUS_LABELS[normalized];
    } else if (badge) {
      badge.textContent = LIVE_STATUS_LABELS[normalized];
    }
    return normalized;
  }

  function updateLiveStatusBadge(state, detail) {
    const normalized = Object.prototype.hasOwnProperty.call(LIVE_STATUS_LABELS, state) ? state : 'offline';
    lastHealthz = { state: normalized, detail: detail ? String(detail) : LIVE_STATUS_LABELS[normalized] };
    return applyLiveStatusBadge(normalized, lastHealthz.detail);
  }

  function deriveLiveStateFromRefresh(refreshState) {
    if (!refreshState || typeof refreshState !== 'object') {
      return { state: 'offline', detail: 'Refresh status unavailable' };
    }
    if (refreshState.running) {
      return { state: 'syncing', detail: refreshState.message || 'Pipeline running' };
    }
    if (refreshState.stage === 'blocked') {
      return { state: 'blocked', detail: refreshState.error || refreshState.message || 'Pipeline blocked' };
    }
    return { state: 'ready', detail: refreshState.message || 'Server ready' };
  }

  async function checkServerHealthz() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') {
      lastHealthz = { state: 'offline', detail: 'Health endpoint unavailable' };
      return recomputeLiveStatusBadge();
    }
    try {
      const res = await fetchApi('/healthz', { suppressErrorBanner: true, skipKeyPrompt: true });
      if (!res || !res.ok) {
        lastHealthz = { state: 'offline', detail: 'Server unreachable (HTTP ' + (res ? res.status : 'error') + ')' };
        return recomputeLiveStatusBadge();
      }
      const data = await res.json();
      const schedStatus = data && data.scheduler_status && data.scheduler_status.status;
      const pipeStage = data && data.pipeline_status && data.pipeline_status.stage;
      if (data && data.pipeline_status && data.pipeline_status.running) {
        lastHealthz = { state: 'syncing', detail: data.pipeline_status.message || 'Pipeline running' };
      } else if (schedStatus === 'blocked' || pipeStage === 'blocked') {
        lastHealthz = { state: 'blocked', detail: schedStatus === 'blocked' ? 'Scheduler blocked' : 'Pipeline blocked' };
      } else if (data && data.status === 'healthy') {
        lastHealthz = { state: 'ready', detail: 'Server healthy' };
      } else {
        lastHealthz = { state: 'offline', detail: 'Health check reported non-healthy status' };
      }
      return recomputeLiveStatusBadge();
    } catch (e) {
      lastHealthz = { state: 'offline', detail: 'Server unreachable' };
      return recomputeLiveStatusBadge();
    }
  }

  function el(id) {
    return global.document ? global.document.getElementById(id) : null;
  }

  function apiFetchFn() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.apiFetch === 'function') return tp.api.apiFetch;
    return global.apiFetch;
  }

  function escapeHtmlFn() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.escapeHtml === 'function') return tp.api.escapeHtml;
    if (typeof global.escapeHtml === 'function') return global.escapeHtml;
    return (s) => String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
  }

  function formatSingaporeTimestamp(isoText) {
    if (typeof isoText !== 'string' || !isoText.trim()) return '';
    try {
      const parsed = new Date(isoText);
      if (Number.isNaN(parsed.getTime())) return isoText;
      if (typeof Intl !== 'undefined' && typeof Intl.DateTimeFormat === 'function') {
        const fmt = new Intl.DateTimeFormat('en-SG', {
          timeZone: 'Asia/Singapore',
          year: 'numeric',
          month: 'short',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
          hour12: false,
        });
        return fmt.format(parsed) + ' SGT';
      }
    } catch (e) { /* fall back to raw string */ }
    return isoText;
  }

  function firstFunnelMetric(...vals) {
    for (const v of vals) {
      if (v !== undefined && v !== null && v !== '') return v;
    }
    return null;
  }

  function extractFunnelNumbers(health, refreshState) {
    const funnel = (refreshState && refreshState.funnel) ||
      (health && health.latest_run && health.latest_run.funnel) ||
      (health && health.funnel) || null;
    if (!funnel || typeof funnel !== 'object') {
      return { discovered: null, admitted: null, synthesized: null };
    }
    return {
      discovered: firstFunnelMetric(funnel.discovered_candidates, funnel.discovered_count, funnel.discovered),
      admitted: firstFunnelMetric(funnel.admitted_articles, funnel.admitted_count, funnel.admitted),
      synthesized: firstFunnelMetric(funnel.synthesized_stories, funnel.synthesized_count, funnel.synthesized),
    };
  }

  function formatFunnelSummary(health, refreshState) {
    const nums = extractFunnelNumbers(health, refreshState);
    if (nums.discovered !== null || nums.admitted !== null || nums.synthesized !== null) {
      return 'Discovered (' + (nums.discovered !== null ? nums.discovered : 0) + ') -> Admitted (' + (nums.admitted !== null ? nums.admitted : 0) + ') -> Synthesized (' + (nums.synthesized !== null ? nums.synthesized : 0) + ')';
    }
    const latestStages = health && health.latest && health.latest.stages;
    if (latestStages && typeof latestStages === 'object') {
      const discState = latestStages.discovery || 'never_checked';
      const admState = latestStages.admission || 'never_checked';
      const genState = latestStages.generation || 'never_checked';
      if (discState !== 'never_checked' || admState !== 'never_checked' || genState !== 'never_checked') {
        return 'Discovered (' + discState + ') -> Admitted (' + admState + ') -> Synthesized (' + genState + ')';
      }
    }
    return '';
  }

  function formatSummary(health) {
    const status = health.status || 'unknown';
    const total = Number.isInteger(health.total_sources) ? health.total_sources : 0;
    const avail = Number.isInteger(health.available_sources) ? health.available_sources : 0;
    if (status === 'disabled') {
      return 'Source health: Disabled (' + (health.reason || 'discovery disabled pending readiness') + ')';
    }
    if (status === 'not_checked') {
      return 'Source health: Not yet checked (' + total + ' configured editions)';
    }
    if (status === 'healthy') {
      return 'Source health: Healthy (' + avail + '/' + total + ' sources checked)';
    }
    if (status === 'partial') {
      return 'Source health: Partial (' + avail + '/' + total + ' sources available)';
    }
    if (status === 'unavailable') {
      return 'Source health: Unavailable (0/' + total + ' sources available)';
    }
    if (status === 'cancelled') {
      return 'Source health: Latest attempt cancelled';
    }
    return 'Source health: Unknown' + (health.reason ? ' (' + health.reason + ')' : '');
  }

  function stagePillState(rawState) {
    const s = String(rawState || '').toLowerCase();
    if (s === 'healthy' || s === 'ready' || s === 'ok' || s === 'completed') return 'ready';
    if (s === 'running' || s === 'processing' || s === 'valid_empty') return 'syncing';
    if (s === 'unready' || s === 'partial' || s === 'blocked') return 'blocked';
    if (s === 'unavailable' || s === 'failed' || s === 'error') return 'offline';
    return 'checking';
  }

  function renderStageRows(container, health) {
    if (!container) return;
    const stages = health.stages && typeof health.stages === 'object' ? health.stages : {};
    const doc = global.document;
    if (doc && typeof doc.createElement === 'function') {
      if (typeof container.replaceChildren === 'function') container.replaceChildren();
      else container.innerHTML = '';

      STAGE_ORDER.forEach((stageName) => {
        const entry = stages[stageName] && typeof stages[stageName] === 'object'
          ? stages[stageName]
          : { state: 'never_checked', reason: null, checked_at: null, run_id: null };
        const row = doc.createElement('div');
        row.className = 'flex items-center justify-between gap-3 rounded-xl bg-[var(--bg-card)] px-3.5 py-2.5 border border-[var(--border-subtle)]';
        const left = doc.createElement('span');
        left.className = 'capitalize text-[var(--fg-primary)] font-semibold';
        left.textContent = stageName;
        const right = doc.createElement('span');
        right.className = 'bc-status-pill tp-wrap';
        if (typeof right.setAttribute === 'function') {
          right.setAttribute('data-state', stagePillState(entry.state));
        }
        const parts = [entry.state || 'unknown'];
        if (entry.reason) parts.push('(' + entry.reason + ')');
        if (entry.checked_at) parts.push('@ ' + formatSingaporeTimestamp(entry.checked_at));
        right.textContent = parts.join(' ');
        row.appendChild(left);
        row.appendChild(right);
        container.appendChild(row);
      });
      return;
    }

    const esc = escapeHtmlFn();
    container.innerHTML = STAGE_ORDER.map((stageName) => {
      const entry = stages[stageName] && typeof stages[stageName] === 'object'
        ? stages[stageName]
        : { state: 'never_checked', reason: null, checked_at: null };
      return '<div><span>' + esc(stageName) + '</span>: <span>' + esc(entry.state || 'unknown') +
        (entry.reason ? ' (' + esc(entry.reason) + ')' : '') +
        (entry.checked_at ? ' @ ' + esc(entry.checked_at) : '') + '</span></div>';
    }).join('');
  }

  function renderLatestAndHistorical(health) {
    const latestEl = el('source-health-latest');
    if (latestEl) {
      const latest = health.latest && typeof health.latest === 'object' ? health.latest : null;
      if (!latest || (!latest.run_id && !latest.status)) {
        latestEl.textContent = 'Latest attempt: None recorded';
      } else {
        const stageSummary = latest.stages && typeof latest.stages === 'object'
          ? STAGE_ORDER.map((s) => s + '=' + (latest.stages[s] || 'never_checked')).join(', ')
          : '';
        latestEl.textContent = 'Latest attempt: ' + (latest.status || 'unknown') +
          (latest.run_id ? ' (' + latest.run_id + ')' : '') +
          (latest.finished_at ? ' finished ' + latest.finished_at : '') +
          (stageSummary ? ' [' + stageSummary + ']' : '');
      }
    }

    const histEl = el('source-health-historical');
    if (histEl) {
      const hist = health.historical && typeof health.historical === 'object' ? health.historical : null;
      if (!hist || (!hist.run_id && !hist.checked_at)) {
        histEl.textContent = 'Last completed check: None recorded';
      } else {
        const stageSummary = hist.stages && typeof hist.stages === 'object'
          ? STAGE_ORDER.map((s) => s + '=' + (hist.stages[s] || 'never_checked')).join(', ')
          : '';
        histEl.textContent = 'Last completed check: ' +
          (hist.checked_at || 'not recorded') +
          (hist.run_id ? ' (' + hist.run_id + ')' : '') +
          (stageSummary ? ' [' + stageSummary + ']' : '');
      }
    }
  }

  function renderSourceList(container, sources) {
    if (!container) return;
    const rows = Array.isArray(sources) ? sources : [];
    const doc = global.document;
    if (doc && typeof doc.createElement === 'function') {
      if (typeof container.replaceChildren === 'function') container.replaceChildren();
      else container.innerHTML = '';
      rows.forEach((src) => {
        if (!src || typeof src !== 'object') return;
        const li = doc.createElement('li');
        li.className = 'flex items-center justify-between gap-2 text-[10px] font-mono text-[var(--fg-secondary)]';
        const name = src.name || src.edition_id || src.domain || 'source';
        const details = [src.outcome || 'not_checked'];
        if (Number.isInteger(src.accepted) && src.accepted > 0) details.push('accepted=' + src.accepted);
        if (Number.isInteger(src.sponsor_excluded) && src.sponsor_excluded > 0) details.push('sponsor_excluded=' + src.sponsor_excluded);
        if (Number.isInteger(src.placement_unresolved) && src.placement_unresolved > 0) details.push('unresolved=' + src.placement_unresolved);
        if (src.issue_id) details.push('issue=' + src.issue_id);
        if (src.reason) details.push(src.reason);
        li.textContent = name + ': ' + details.join(' · ');
        container.appendChild(li);
      });
      return;
    }

    const esc = escapeHtmlFn();
    container.innerHTML = rows.map((src) => {
      if (!src || typeof src !== 'object') return '';
      return '<li>' + esc((src.name || src.edition_id || 'source') + ': ' + (src.outcome || 'not_checked')) + '</li>';
    }).join('');
  }

  function renderStatusStatsOverview(health, refreshState) {
    const pillEl = el('stats-run-status-pill');
    const tsEl = el('stats-run-timestamp');
    const summaryEl = el('stats-run-summary');
    const kpiDisc = el('stats-kpi-discovered');
    const kpiAdm = el('stats-kpi-admitted');
    const kpiSyn = el('stats-kpi-synthesized');

    const nums = extractFunnelNumbers(health, refreshState);
    if (kpiDisc) kpiDisc.textContent = nums.discovered !== null ? String(nums.discovered) : '\u2014';
    if (kpiAdm) kpiAdm.textContent = nums.admitted !== null ? String(nums.admitted) : '\u2014';
    if (kpiSyn) kpiSyn.textContent = nums.synthesized !== null ? String(nums.synthesized) : '\u2014';

    const lr = health && health.latest_run && typeof health.latest_run === 'object' ? health.latest_run : null;
    const finishedRaw = (lr && lr.finished_at) || (refreshState && refreshState.completed_at) || (health && health.last_completed_at) || '';
    const sgt = finishedRaw ? formatSingaporeTimestamp(finishedRaw) : '';

    let pillLabel = 'Idle';
    let pillState = 'checking';
    let summaryText = 'No recent run recorded. Click Generate Fresh Run on the Studio home page to synthesize a fresh briefing.';

    if (refreshState && refreshState.running) {
      pillLabel = 'Generating';
      pillState = 'syncing';
      summaryText = 'Generating your daily briefing\u2026 Live funnel metrics update automatically as sources are checked and synthesized.';
    } else if (refreshState && refreshState.stage === 'blocked') {
      pillLabel = 'Blocked';
      pillState = 'blocked';
      summaryText = 'Pipeline run is currently blocked (' + (refreshState.error || refreshState.message || 'blocked') + '). Check Studio Settings or stage health.';
    } else if (lr) {
      const st = String(lr.status || lr.outcome || 'unknown').toLowerCase();
      if (st === 'completed' || st === 'succeeded' || st === 'ok' || st === 'healthy') {
        pillLabel = 'Completed';
        pillState = 'ready';
        const epPart = lr.episode_id ? ('Published ' + lr.episode_id + '. ') : 'Briefing generation succeeded. ';
        const yieldPart = (nums.discovered !== null || nums.admitted !== null || nums.synthesized !== null)
          ? ((nums.synthesized !== null ? nums.synthesized : 0) + ' stories synthesized from ' + (nums.admitted !== null ? nums.admitted : 0) + ' admitted articles out of ' + (nums.discovered !== null ? nums.discovered : 0) + ' discovered candidates.')
          : 'All configured pipeline stages completed.';
        summaryText = epPart + yieldPart;
      } else if (st === 'no_content' || st === 'empty' || st === 'valid_empty') {
        pillLabel = 'No New Stories';
        pillState = 'checking';
        summaryText = 'Checked configured sources cleanly, but no new qualifying stories met admission criteria for this window.';
      } else if (st === 'failed' || st === 'blocked' || st === 'error') {
        pillLabel = 'Failed';
        pillState = 'offline';
        summaryText = 'The latest pipeline run failed before publishing an episode. Expand the stage and worker details below to diagnose.';
      } else if (st === 'cancelled' || st === 'canceled') {
        pillLabel = 'Cancelled';
        pillState = 'blocked';
        summaryText = 'The latest pipeline run was stopped before completion.';
      } else {
        pillLabel = String(lr.status || 'Recorded');
        pillState = 'checking';
        summaryText = 'Latest run status: ' + pillLabel + '.';
      }
    }

    if (pillEl) {
      pillEl.textContent = pillLabel;
      if (typeof pillEl.setAttribute === 'function') pillEl.setAttribute('data-state', pillState);
    }
    if (tsEl) {
      tsEl.textContent = (refreshState && refreshState.running)
        ? 'Pipeline run currently active'
        : (sgt ? ('Last run: ' + sgt) : 'No recent run timestamp recorded');
    }
    if (summaryEl) summaryEl.textContent = summaryText;
  }

  function renderLatestRunBanner(health, refreshState) {
    renderStatusStatsOverview(health, refreshState);
    const banner = el('latest-check-banner');
    if (!banner) return;
    const lr = health && health.latest_run && typeof health.latest_run === 'object' ? health.latest_run : null;
    let text = '';
    let tone = 'info';

    if (refreshState && refreshState.running) {
      text = 'Generating your daily briefing\u2026';
      tone = 'info';
    } else if (refreshState && refreshState.stage === 'blocked') {
      text = 'Run blocked (' + (refreshState.error || refreshState.message || 'blocked') + ') \u2014 view Status & Stats';
      tone = 'err';
    } else if (lr) {
      const st = String(lr.status || lr.outcome || '').toLowerCase();
      if (st === 'failed' || st === 'blocked' || st === 'error') {
        text = 'Run failed \u2014 view Status & Stats';
        tone = 'err';
      } else if (st === 'no_content' || st === 'empty' || st === 'valid_empty') {
        text = 'No new stories today \u2014 view Status & Stats';
        tone = 'info';
      }
    } else if (refreshState && (refreshState.stage === 'failed' || refreshState.stage === 'error')) {
      text = 'Run failed \u2014 view Status & Stats';
      tone = 'err';
    }

    if (!text) {
      banner.textContent = '';
      if (banner.classList) banner.classList.add('hidden');
      return;
    }
    if (typeof banner.setAttribute === 'function') {
      banner.setAttribute('data-tone', tone);
    }
    banner.textContent = text;
    if (banner.classList) banner.classList.remove('hidden');
  }

  function renderSourceHealth(health, refreshState) {
    const summaryEl = el('source-health-summary');
    const timeEl = el('source-health-time');
    const bodyEl = el('source-health-body');
    const noteEl = el('source-health-note');
    const stagesEl = el('source-health-stages');
    const detailsEl = el('source-health-details');

    if (!health || typeof health !== 'object') {
      if (summaryEl) summaryEl.textContent = 'Source health: Not yet checked';
      if (timeEl) timeEl.textContent = 'Last completed check: Not recorded';
      if (bodyEl) bodyEl.textContent = 'Article bodies: Not checked';
      if (noteEl) noteEl.textContent = 'Recorded pipeline health is separate from selected episode coverage.';
      renderStageRows(stagesEl, {});
      renderLatestAndHistorical({});
      renderSourceList(detailsEl, []);
      renderLatestRunBanner(null, refreshState);
      return;
    }

    if (summaryEl) summaryEl.textContent = formatSummary(health);
    if (timeEl) {
      const completedAt = health.last_completed_at || health.checked_at || 'Not recorded';
      const attemptAt = health.last_attempt_at;
      timeEl.textContent = 'Last completed check: ' + completedAt +
        (attemptAt && attemptAt !== completedAt ? ' · Last attempt: ' + attemptAt : '');
    }
    if (bodyEl) bodyEl.textContent = 'Article bodies: ' + (health.body_acquisition || 'not_checked');
    if (noteEl) {
      const reasonText = health.reason ? 'Recorded reason: ' + health.reason + '. ' : '';
      noteEl.textContent = reasonText + 'Recorded pipeline health is separate from selected episode domain coverage.';
    }

    renderStageRows(stagesEl, health);
    renderLatestAndHistorical(health);
    renderSourceList(detailsEl, health.sources);
    renderLatestRunBanner(health, refreshState);
  }

  function updateRunControls(state) {
    const running = Boolean(state && state.running);
    const manualBtn = el('manual-run-btn');
    const manualSpinner = el('manual-run-spinner');
    const manualLabel = el('manual-run-label');
    const cancelBtn = el('cancel-run-btn');
    if (manualBtn) manualBtn.disabled = running;
    if (manualSpinner && manualSpinner.classList) {
      if (running) manualSpinner.classList.remove('hidden');
      else manualSpinner.classList.add('hidden');
    }
    if (manualLabel) {
      manualLabel.textContent = running ? 'Generating Episode\u2026' : 'Generate Fresh Run';
    }
    if (cancelBtn && cancelBtn.classList) {
      if (running) cancelBtn.classList.remove('hidden');
      else cancelBtn.classList.add('hidden');
    }
  }

  function scheduleNextPoll(running) {
    if (pollTimer && typeof global.clearTimeout === 'function') {
      global.clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (running && typeof global.setTimeout === 'function') {
      pollTimer = global.setTimeout(() => pollRefreshStatus(), 2500);
    }
  }

  async function loadSourceHealth() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return null;
    try {
      const res = await fetchApi('/api/source-health', {
        suppressErrorBanner: true,
        skipKeyPrompt: true,
        skipUnauthorizedHandler: true,
      });
      if (!res.ok) return null;
      const body = await res.json();
      if (body && body.source_health) {
        renderSourceHealth(body.source_health, null);
        return body.source_health;
      }
      return null;
    } catch (e) {
      return null;
    }
  }

  async function pollRefreshStatus(options) {
    const opts = options && typeof options === 'object' ? options : {};
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return null;
    try {
      const res = await fetchApi('/api/refresh/status', {
        suppressErrorBanner: true,
        skipKeyPrompt: true,
        skipUnauthorizedHandler: true,
      });
      if (!res.ok) {
        if (res.status === 401 || res.status === 403) {
          pollRetryCount = 0;
          lastRefresh = { state: null, detail: '' };
          if (lastHealthz.state !== 'checking') {
            recomputeLiveStatusBadge();
          }
          return null;
        }
        lastRefresh = { state: 'offline', detail: 'Refresh status unavailable (HTTP ' + res.status + ')' };
        recomputeLiveStatusBadge();
        if (pollRetryCount < MAX_POLL_RETRIES) {
          pollRetryCount += 1;
          scheduleNextPoll(true);
        }
        return null;
      }
      pollRetryCount = 0;
      const data = await res.json();
      const nowRunning = Boolean(data && data.running);
      const stoppedFromRunning = lastRefreshRunning && !nowRunning;
      lastRefreshRunning = nowRunning;
      updateRunControls(data);
      lastRefresh = deriveLiveStateFromRefresh(data);
      recomputeLiveStatusBadge();
      if (!opts.skipHealthzRefresh && (stoppedFromRunning || lastHealthz.state === 'syncing' || lastHealthz.state === 'offline' || lastHealthz.state === 'blocked')) {
        await checkServerHealthz();
      }
      if (stoppedFromRunning && typeof global.loadEpisodesFromBackend === 'function') {
        global.loadEpisodesFromBackend();
      }
      if (data && data.source_health) {
        renderSourceHealth(data.source_health, data);
      } else {
        renderLatestRunBanner(null, data);
      }
      scheduleNextPoll(nowRunning);
      return data;
    } catch (e) {
      lastRefresh = { state: 'offline', detail: 'Server unreachable' };
      recomputeLiveStatusBadge();
      if (pollRetryCount < MAX_POLL_RETRIES) {
        pollRetryCount += 1;
        scheduleNextPoll(true);
      }
      return null;
    }
  }

  async function triggerManualRun() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return { ok: false };
    try {
      const res = await fetchApi('/api/refresh', {
        method: 'POST',
        suppressErrorBanner: true,
      });
      let body = null;
      try { body = await res.json(); } catch (e) { body = null; }
      if (!res.ok) {
        const detail = body && body.detail;
        const reason = (detail && typeof detail === 'object' ? detail.reason : detail) || ('HTTP ' + res.status);
        renderLatestRunBanner(null, { stage: 'blocked', error: String(reason) });
        lastRefresh = { state: 'blocked', detail: String(reason) };
        recomputeLiveStatusBadge();
        return { ok: false, status: res.status, reason };
      }
      if (body && body.state) updateRunControls(body.state);
      await pollRefreshStatus();
      return { ok: true, data: body };
    } catch (e) {
      renderLatestRunBanner(null, { stage: 'blocked', error: 'manual_run_request_failed' });
      return { ok: false, reason: 'network_error' };
    }
  }

  async function cancelManualRun() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return { ok: false };
    try {
      const res = await fetchApi('/api/refresh/cancel', {
        method: 'POST',
        suppressErrorBanner: true,
      });
      let body = null;
      try { body = await res.json(); } catch (e) { body = null; }
      if (body && body.state) updateRunControls(body.state);
      await pollRefreshStatus();
      return { ok: res.ok, status: res.status, data: body };
    } catch (e) {
      return { ok: false, reason: 'network_error' };
    }
  }

  async function initHealth() {
    renderSourceHealth(null, null);
    await loadSourceHealth();
    return pollRefreshStatus({ skipHealthzRefresh: true });
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.health = {
    initHealth,
    checkServerHealthz,
    updateLiveStatusBadge,
    formatSingaporeTimestamp,
    formatFunnelSummary,
    renderLatestRunBanner,
    loadSourceHealth,
    renderSourceHealth,
    pollRefreshStatus,
    triggerManualRun,
    cancelManualRun,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), health: true };
  global.TechPulse = TechPulse;

  global.renderSourceHealth = renderSourceHealth;
  global.pollRefreshStatus = pollRefreshStatus;
  global.triggerManualRun = triggerManualRun;
  global.cancelManualRun = cancelManualRun;
})(typeof globalThis !== 'undefined' ? globalThis : window);
