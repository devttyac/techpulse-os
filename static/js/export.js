/**
 * TechPulse OS — Whole-Archive Saved Full-Article ZIP Export (TP27, TP30, PR #43)
 * Whole-archive saved full-article ZIP export via GET /api/episodes/{id}/export-zip.
 */
(function (global) {
  'use strict';

  let lastFailedExportEpisodeId = '';
  let exportInFlight = false;

  function setExportStatus(message, tone) {
    const doc = global.document;
    if (!doc) return;
    const statusEl = doc.getElementById('export-zip-status');
    if (!statusEl) return;
    statusEl.textContent = message || '';
    if (!message) {
      statusEl.classList.add('hidden');
      return;
    }
    statusEl.classList.remove('hidden');
    if (tone === 'error') {
      statusEl.className = 'text-[10.5px] font-mono text-[var(--status-err)] tp-wrap';
    } else if (tone === 'success') {
      statusEl.className = 'text-[10.5px] font-mono bc-sage-text tp-wrap';
    } else {
      statusEl.className = 'text-[10.5px] font-mono theme-accent-text tp-wrap';
    }
  }

  function updateRetryButton(episodeId) {
    const doc = global.document;
    if (!doc) return;
    const retryBtn = doc.getElementById('export-zip-retry-btn');
    if (!retryBtn) return;
    if (episodeId) {
      lastFailedExportEpisodeId = episodeId;
      retryBtn.textContent = 'Retry ZIP Export (' + episodeId + ')';
      retryBtn.setAttribute('data-episode-id', episodeId);
      retryBtn.classList.remove('hidden');
      retryBtn.disabled = false;
    } else {
      lastFailedExportEpisodeId = '';
      retryBtn.textContent = 'Retry Export';
      retryBtn.removeAttribute('data-episode-id');
      retryBtn.classList.add('hidden');
    }
  }

  function resetExportButton() {
    const doc = global.document;
    if (!doc) return;
    const btn = doc.getElementById('export-zip-btn');
    if (!btn) return;
    btn.disabled = false;
    const label = btn.querySelector ? btn.querySelector('[data-export-label]') : null;
    if (label) label.textContent = 'Export Saved Articles (ZIP)';
  }

  function parseFilename(contentDisposition, episodeId) {
    if (typeof contentDisposition === 'string') {
      const m = /filename="([A-Za-z0-9._-]+)"/.exec(contentDisposition);
      if (m && m[1]) return m[1];
    }
    return 'techpulse-' + episodeId + '-articles.zip';
  }

  async function extractExportErrorMessage(res) {
    let message = 'Whole-archive export failed (HTTP ' + res.status + '). No partial ZIP was delivered.';
    try {
      const body = await res.clone().json();
      const detail = body && body.detail;
      if (typeof detail === 'string' && detail) {
        message = 'Export failed (no partial ZIP delivered): ' + detail;
      } else if (detail && typeof detail.detail === 'string' && detail.detail) {
        message = 'Export failed (no partial ZIP delivered): ' + detail.detail;
      }
    } catch (e) { /* keep default */ }
    return message;
  }

  async function exportEpisodeZip(explicitEpisodeId) {
    const tp = global.TechPulse || {};
    const requestedEpisodeId = explicitEpisodeId || (tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '');
    if (!requestedEpisodeId) {
      setExportStatus('Select an episode before exporting saved articles.', 'error');
      updateRetryButton('');
      return { ok: false, reason: 'no_episode_selected' };
    }
    if (exportInFlight) return { ok: false, reason: 'export_in_progress' };
    exportInFlight = true;

    const doc = global.document;
    const btn = doc ? doc.getElementById('export-zip-btn') : null;
    if (btn) {
      btn.disabled = true;
      const label = btn.querySelector ? btn.querySelector('[data-export-label]') : null;
      if (label) label.textContent = 'Validating & building ZIP...';
    }
    setExportStatus('Prevalidating saved articles for ' + requestedEpisodeId + '...', 'info');

    try {
      const res = await tp.api.apiFetch('/api/episodes/' + encodeURIComponent(requestedEpisodeId) + '/export-zip', {
        method: 'GET',
        suppressErrorBanner: true,
      });

      if (!res.ok) {
        const msg = await extractExportErrorMessage(res);
        setExportStatus(msg, 'error');
        updateRetryButton(requestedEpisodeId);
        return { ok: false, status: res.status, episodeId: requestedEpisodeId, message: msg };
      }

      const contentType = res.headers && typeof res.headers.get === 'function' ? (res.headers.get('content-type') || '') : 'application/zip';
      if (contentType && !contentType.includes('zip') && !contentType.includes('octet-stream')) {
        const msg = 'Unexpected export response type; no partial ZIP delivered.';
        setExportStatus(msg, 'error');
        updateRetryButton(requestedEpisodeId);
        return { ok: false, episodeId: requestedEpisodeId, message: msg };
      }

      const blob = typeof res.blob === 'function'
        ? await res.blob()
        : new global.Blob([await res.arrayBuffer()], { type: 'application/zip' });
      const filename = parseFilename(
        res.headers && typeof res.headers.get === 'function' ? res.headers.get('content-disposition') : '',
        requestedEpisodeId
      );

      if (global.URL && typeof global.URL.createObjectURL === 'function' && doc && doc.body) {
        const url = global.URL.createObjectURL(blob);
        const a = doc.createElement('a');
        a.href = url;
        a.download = filename;
        doc.body.appendChild(a);
        a.click();
        doc.body.removeChild(a);
        if (typeof global.URL.revokeObjectURL === 'function') global.URL.revokeObjectURL(url);
      }

      setExportStatus('Downloaded ' + filename + ' (all saved articles validated).', 'success');
      updateRetryButton('');
      return { ok: true, episodeId: requestedEpisodeId, filename };
    } catch (err) {
      const msg = 'Whole-archive export failed for ' + requestedEpisodeId + ' (no partial ZIP delivered).';
      setExportStatus(msg, 'error');
      updateRetryButton(requestedEpisodeId);
      return { ok: false, episodeId: requestedEpisodeId, message: msg };
    } finally {
      exportInFlight = false;
      resetExportButton();
    }
  }

  function retryEpisodeZipExport() {
    if (!lastFailedExportEpisodeId) return Promise.resolve({ ok: false, reason: 'nothing_to_retry' });
    return exportEpisodeZip(lastFailedExportEpisodeId);
  }

  function onEpisodeChanged(epId) {
    if (lastFailedExportEpisodeId && lastFailedExportEpisodeId !== epId) {
      updateRetryButton('');
      setExportStatus('', 'info');
    }
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.export = {
    exportEpisodeZip,
    retryEpisodeZipExport,
    onEpisodeChanged,
    getLastFailedEpisodeId: () => lastFailedExportEpisodeId,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), export: true };
  global.TechPulse = TechPulse;
  global.exportEpisodeZip = exportEpisodeZip;
  global.retryEpisodeZipExport = retryEpisodeZipExport;
})(typeof globalThis !== 'undefined' ? globalThis : window);
