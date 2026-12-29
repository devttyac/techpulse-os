/**
 * TechPulse OS — Studio Audio Transport, Range Scrubber, Chapter Stepper & Re-Voicing Engine
 * (TP22, TP30, T24, T39)
 * Uses <audio id="native-audio" src="/audio/..."> directly (preserving Range 206 seeking
 * and session-cookie media auth) with optional ?v=<version> hot-swap support.
 */
(function (global) {
  'use strict';

  let isPlaying = false;
  let userInitiatedPlay = false;
  let audioInitSeq = 0;
  let audioSessionKey = '';
  let audioSessionAt = 0;
  let audioSessionInflight = null;
  let revoicePollTimer = null;
  let revoiceActiveEpisodeId = '';
  const AUDIO_SESSION_REFRESH_MS = 45 * 60 * 1000;
  const DEMO_REVOICE_TITLE = 'Demo episode \u2014 generate a live episode to re-voice';
  const DEMO_REVOICE_BADGE = 'Demo only';

  function readStoredKey() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.readStoredApiKey === 'function') {
      return String(tp.api.readStoredApiKey() || '').trim();
    }
    return '';
  }

  function ensureAudioSession() {
    const key = readStoredKey();
    if (!key) return Promise.resolve(false);
    const now = Date.now();
    if (audioSessionKey === key && audioSessionAt > 0 && (now - audioSessionAt) < AUDIO_SESSION_REFRESH_MS) {
      return Promise.resolve(true);
    }
    if (audioSessionInflight && audioSessionKey === key) {
      return audioSessionInflight;
    }
    if (typeof global.fetch !== 'function') return Promise.resolve(false);
    audioSessionKey = key;
    audioSessionAt = 0;
    audioSessionInflight = Promise.resolve()
      .then(() => global.fetch('/api/audio-session', {
        method: 'POST',
        headers: { 'X-API-Key': key },
        credentials: 'same-origin',
      }))
      .then((res) => {
        if (res && res.ok) {
          if (audioSessionKey === key) {
            audioSessionAt = Date.now();
            return true;
          }
          return false;
        }
        if (audioSessionKey === key) audioSessionAt = 0;
        return false;
      })
      .catch(() => {
        if (audioSessionKey === key) audioSessionAt = 0;
        return false;
      })
      .finally(() => {
        if (audioSessionKey === key) audioSessionInflight = null;
      });
    return audioSessionInflight;
  }

  function getAudio() {
    return global.document ? global.document.getElementById('native-audio') : null;
  }

  function showAudioStatus(msg, isError) {
    const doc = global.document;
    if (!doc) return;
    const el = doc.getElementById('audio-status-msg');
    if (!el) return;
    el.classList.remove('hidden');
    el.className = isError
      ? 'text-[10px] font-mono text-[var(--status-err)] truncate'
      : 'text-[10px] font-mono theme-accent-text truncate';
    el.textContent = msg;
  }

  function hideAudioStatus() {
    const doc = global.document;
    if (!doc) return;
    const el = doc.getElementById('audio-status-msg');
    if (!el) return;
    el.textContent = '';
    if (el.classList) el.classList.add('hidden');
  }

  function cleanPlayerChapterTitle(rawTitle) {
    return String(rawTitle || '')
      .replace(/^\d+\.\s*/, '')
      .replace(/^[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\uFE0F]+\s*/u, '')
      .replace(/^\d+\.\s*/, '')
      .trim() || 'Chapter';
  }

  function setEqPlaying(playing) {
    const doc = global.document;
    if (!doc) return;
    const eq = doc.getElementById('audio-eq-group');
    if (eq && eq.classList) {
      if (playing) eq.classList.add('is-playing');
      else eq.classList.remove('is-playing');
    }
  }

  function clearRevoicePoll() {
    if (revoicePollTimer && typeof global.clearTimeout === 'function') {
      global.clearTimeout(revoicePollTimer);
    }
    revoicePollTimer = null;
    revoiceActiveEpisodeId = '';
  }

  function formatClockSeconds(rawSeconds) {
    if (typeof rawSeconds !== 'number' || !Number.isFinite(rawSeconds) || rawSeconds < 0) return '00:00';
    const whole = Math.floor(rawSeconds);
    return String(Math.floor(whole / 60)).padStart(2, '0') + ':' + String(whole % 60).padStart(2, '0');
  }

  function syncScrubberVisualAndAria(pct, curText, totalText) {
    const doc = global.document;
    if (!doc) return;
    const scrubber = doc.getElementById('audio-scrubber');
    if (!scrubber) return;
    const clampedPct = Math.max(0, Math.min(100, Number(pct) || 0));
    if (scrubber.style && typeof scrubber.style.setProperty === 'function') {
      scrubber.style.setProperty('--scrub-pct', clampedPct.toFixed(1) + '%');
    }
    const curLabel = curText || ((doc.getElementById('current-time') && doc.getElementById('current-time').textContent) || '00:00');
    const totLabel = totalText || ((doc.getElementById('total-time') && doc.getElementById('total-time').textContent) || '00:00');
    if (typeof scrubber.setAttribute === 'function') {
      scrubber.setAttribute('aria-valuetext', curLabel + ' of ' + totLabel);
    }
  }

  function clearAudio() {
    clearRevoicePoll();
    const audio = getAudio();
    if (audio) {
      audio.pause();
      audio.removeAttribute('src');
      if (typeof audio.load === 'function') audio.load();
    }
    isPlaying = false;
    userInitiatedPlay = false;
    setEqPlaying(false);
    const doc = global.document;
    if (!doc) return;
    const playIcon = doc.getElementById('play-icon');
    const pauseIcon = doc.getElementById('pause-icon');
    if (playIcon) playIcon.classList.remove('hidden');
    if (pauseIcon) pauseIcon.classList.add('hidden');
    const heroPlayLabel = doc.getElementById('hero-play-label');
    if (heroPlayLabel) heroPlayLabel.textContent = '\u25b6 Play Episode';
    const scrubber = doc.getElementById('audio-scrubber');
    if (scrubber) scrubber.value = '0';
    syncScrubberVisualAndAria(0, '00:00', '00:00');
  }

  function mediaUrl(value) {
    if (typeof value !== 'string') return '';
    const trimmed = value.trim();
    if (!trimmed) return '';
    const path = trimmed.startsWith('/audio/') ? trimmed : '/audio/' + trimmed;
    return /^\/audio\/ep-[0-9]+\.mp3(?:\?v=[A-Za-z0-9._-]+)?$/.test(path) ? path : '';
  }

  function episodeAudioUrl(ep) {
    if (!ep || typeof ep !== 'object') return '';
    const tp = global.TechPulse || {};
    const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
      ? tp.episodes.isManagedEpisode(ep)
      : ep.schema === 'techpulse-managed-episode-v1';

    if (isManaged) {
      const avail = (ep.audio_availability && ep.audio_availability.podcast && ep.audio_availability.podcast.status) ||
        (ep.audio && ep.audio.status);
      if (avail !== 'available') return '';
      return mediaUrl(ep.audio_url);
    }

    const display = tp.episodes && typeof tp.episodes.readStoryDisplay === 'function'
      ? tp.episodes.readStoryDisplay(ep)
      : { state: 'absent', stories: [] };
    if (display.state === 'invalid' || (display.state === 'valid' && !display.stories.length)) return '';
    const status = ep.audio_availability && ep.audio_availability.podcast;
    if ((display.state === 'valid' && (!status || status.status !== 'available')) ||
        (status && status.status !== 'available')) {
      return '';
    }
    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    if (ep.content_availability && tp.episodes && typeof tp.episodes.hasDomainContent === 'function' &&
        !domainIds.some((d) => tp.episodes.hasDomainContent(ep, d))) {
      return '';
    }
    return mediaUrl(ep.audio_url);
  }

  function getCueAlignmentStatus(ep) {
    if (!ep || typeof ep !== 'object') return null;
    if (typeof ep.cue_alignment_status === 'string') return ep.cue_alignment_status;
    if (ep.audio_availability && typeof ep.audio_availability.cue_alignment_status === 'string') {
      return ep.audio_availability.cue_alignment_status;
    }
    if (ep.narration && typeof ep.narration.cue_alignment_status === 'string') {
      return ep.narration.cue_alignment_status;
    }
    if (ep.cue_contract && typeof ep.cue_contract.status === 'string') {
      return ep.cue_contract.status;
    }
    return null;
  }

  function isSeekAlignedForEpisode(ep) {
    const status = getCueAlignmentStatus(ep);
    if (status === null) {
      const tp = global.TechPulse || {};
      const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
        ? tp.episodes.isManagedEpisode(ep)
        : ep.schema === 'techpulse-managed-episode-v1';
      return !isManaged;
    }
    return status === 'measured_aligned';
  }

  function applySafeCurrentTime(audio, seconds) {
    if (!audio || typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return;
    if (typeof audio.readyState === 'number' && audio.readyState === 0 && typeof audio.addEventListener === 'function') {
      const onLoadedMeta = () => {
        if (typeof audio.removeEventListener === 'function') {
          audio.removeEventListener('loadedmetadata', onLoadedMeta);
        }
        try { audio.currentTime = seconds; } catch (e) { /* ignore */ }
      };
      audio.addEventListener('loadedmetadata', onLoadedMeta);
      try { audio.currentTime = seconds; } catch (e) { /* ignore */ }
      return;
    }
    audio.currentTime = seconds;
  }

  function updateVoiceMetadata(ep) {
    const doc = global.document;
    if (!doc) return;
    const voiceEl = doc.getElementById('audio-voice-info');
    if (!voiceEl) return;
    const voiceLabel = ep && ep.voiceover && typeof ep.voiceover.label === 'string' && ep.voiceover.label.trim()
      ? ep.voiceover.label.trim()
      : '';
    const presenter = ep && (ep.presenter || ep.presenter_name || (ep.narration && ep.narration.presenter_name));
    const voiceId = ep && (ep.voice_id || ep.audio_voice || (ep.narration && ep.narration.voice_id));
    if (voiceLabel) {
      voiceEl.textContent = voiceLabel;
    } else if (ep && ep.is_seed_demo === true) {
      voiceEl.textContent = 'Gemini Studio TTS';
    } else if (presenter && voiceId) {
      voiceEl.textContent = 'Presenter: ' + presenter + ' (' + voiceId + ')';
    } else if (presenter) {
      voiceEl.textContent = 'Presenter: ' + presenter;
    } else if (ep && typeof ep.hosts === 'string' && ep.hosts.trim()) {
      voiceEl.textContent = 'Recorded hosts: ' + ep.hosts;
    } else {
      voiceEl.textContent = 'Presenter voice metadata unavailable';
    }
  }

  function isDemoEpisodeRecord(ep) {
    if (!ep || typeof ep !== 'object') return false;
    const tp = global.TechPulse || {};
    if (tp.episodes && typeof tp.episodes.isDemoEpisode === 'function') {
      return tp.episodes.isDemoEpisode(ep);
    }
    if (ep.is_seed_demo === true) return true;
    const isManaged = ep.is_managed === true || ep.schema === 'techpulse-managed-episode-v1';
    return !isManaged && /^ep-(?:139|140|141|142)$/.test(String(ep.id || ''));
  }

  function setRevoiceUi(opts) {
    const doc = global.document;
    if (!doc) return;
    const btn = doc.getElementById('regenerate-audio-btn');
    const spinner = doc.getElementById('revoice-spinner');
    const badge = doc.getElementById('revoice-status-badge');
    if (btn) {
      btn.disabled = Boolean(opts.disabled);
      if (typeof btn.setAttribute === 'function') {
        btn.setAttribute('aria-disabled', String(Boolean(opts.disabled)));
        if (opts.title) btn.setAttribute('title', opts.title);
      }
    }
    if (spinner && spinner.classList) {
      if (opts.spinning) spinner.classList.remove('hidden');
      else spinner.classList.add('hidden');
    }
    if (badge) {
      badge.textContent = opts.caption || '';
      if (badge.classList) {
        if (opts.caption) badge.classList.remove('hidden');
        else badge.classList.add('hidden');
      }
    }
  }

  function updateRevoiceControls(ep) {
    if (!ep || typeof ep !== 'object') {
      setRevoiceUi({ disabled: true, spinning: false, title: 'Select a live managed episode to re-voice', caption: '' });
      return;
    }
    if (isDemoEpisodeRecord(ep)) {
      setRevoiceUi({
        disabled: true,
        spinning: false,
        title: DEMO_REVOICE_TITLE,
        caption: DEMO_REVOICE_BADGE,
      });
      return;
    }
    const tp = global.TechPulse || {};
    const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
      ? tp.episodes.isManagedEpisode(ep)
      : ep.schema === 'techpulse-managed-episode-v1';
    if (!isManaged) {
      setRevoiceUi({
        disabled: true,
        spinning: false,
        title: DEMO_REVOICE_TITLE,
        caption: DEMO_REVOICE_BADGE,
      });
      return;
    }
    setRevoiceUi({
      disabled: false,
      spinning: false,
      title: 'Regenerate Studio Audio with configured Gemini Studio voices',
      caption: '',
    });
  }

  function hotSwapRevoicedEpisode(ep, statusData) {
    if (!ep || !statusData || typeof statusData !== 'object') return false;
    const epId = ep.id;
    const ver = statusData.version || (statusData.voiceover && statusData.voiceover.version) || 'v2';
    const candidateUrl = statusData.audio_url || ('/audio/' + epId + '.mp3?v=' + ver);
    const validUrl = mediaUrl(candidateUrl);
    if (!validUrl) return false;

    ep.audio_url = validUrl;
    if (!ep.audio_availability) ep.audio_availability = { podcast: { status: 'available' } };
    else if (!ep.audio_availability.podcast) ep.audio_availability.podcast = { status: 'available' };
    else ep.audio_availability.podcast.status = 'available';

    if (statusData.voiceover && typeof statusData.voiceover === 'object') {
      ep.voiceover = statusData.voiceover;
    }
    if (Array.isArray(statusData.chapters)) {
      ep.chapters = statusData.chapters;
    }
    if (typeof statusData.cue_alignment_status === 'string') {
      ep.cue_alignment_status = statusData.cue_alignment_status;
    }
    if (typeof statusData.duration === 'string') {
      ep.duration = statusData.duration;
      const doc = global.document;
      const totalEl = doc ? doc.getElementById('total-time') : null;
      if (totalEl) totalEl.textContent = statusData.duration;
    }
    if (typeof statusData.total_seconds === 'number' && Number.isFinite(statusData.total_seconds)) {
      ep.total_seconds = statusData.total_seconds;
    }

    const tp = global.TechPulse || {};
    const curId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    if (curId === epId) {
      if (tp.episodes && typeof tp.episodes.renderEpisodeContext === 'function') {
        tp.episodes.renderEpisodeContext(ep);
      }
      updateVoiceMetadata(ep);
    }

    const audio = getAudio();
    if (audio && curId === epId) {
      const wasPlaying = !audio.paused && isPlaying;
      const resumeAt = typeof audio.currentTime === 'number' && Number.isFinite(audio.currentTime) ? audio.currentTime : 0;
      audio.src = validUrl;
      if (typeof audio.load === 'function') audio.load();
      if (resumeAt > 0) applySafeCurrentTime(audio, resumeAt);
      const playBtn = global.document ? global.document.getElementById('play-btn') : null;
      if (playBtn) playBtn.disabled = false;
      if (wasPlaying && typeof audio.play === 'function') {
        Promise.resolve(audio.play()).catch(() => {});
      }
      renderChapters(ep);
    }
    return true;
  }

  async function pollRevoiceStatusOnce(epId) {
    const tp = global.TechPulse || {};
    const fetchApi = tp.api && typeof tp.api.apiFetch === 'function' ? tp.api.apiFetch : global.apiFetch;
    if (typeof fetchApi !== 'function') return null;
    try {
      const res = await fetchApi('/api/episodes/' + encodeURIComponent(epId) + '/revoice/status', {
        suppressErrorBanner: true,
      });
      let body = null;
      try { body = await res.json(); } catch (e) { body = null; }
      const curId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
      if (!res.ok) {
        clearRevoicePoll();
        if (curId === epId) {
          setRevoiceUi({ disabled: false, spinning: false, title: 'Regenerate Studio Audio', caption: 'Re-voice check failed' });
        }
        return { ok: false, status: res.status };
      }
      const st = (body && body.status) || '';
      const ver = (body && (body.target_version || body.version)) || 'v2';
      if (st === 'completed' || st === 'available' || (body && body.completed === true)) {
        clearRevoicePoll();
        const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
        if (ep) hotSwapRevoicedEpisode(ep, body);
        if (curId === epId) {
          setRevoiceUi({
            disabled: false,
            spinning: false,
            title: 'Regenerate Studio Audio',
            caption: 'Studio audio ' + ver + ' active',
          });
        }
        return { ok: true, status: 'completed', data: body };
      }
      if (st === 'failed' || st === 'error' || st === 'blocked') {
        clearRevoicePoll();
        if (curId === epId) {
          setRevoiceUi({
            disabled: false,
            spinning: false,
            title: 'Regenerate Studio Audio',
            caption: (body && body.message) || 'Re-voicing failed',
          });
        }
        return { ok: false, status: st, data: body };
      }
      if (curId === epId) {
        setRevoiceUi({
          disabled: true,
          spinning: true,
          title: 'Background re-voicing in progress',
          caption: 'Re-voicing ' + ver + '...',
        });
      }
      if (revoiceActiveEpisodeId === epId && typeof global.setTimeout === 'function') {
        revoicePollTimer = global.setTimeout(() => pollRevoiceStatusOnce(epId), 2000);
      }
      return { ok: true, status: st || 'running', data: body };
    } catch (e) {
      clearRevoicePoll();
      const curId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
      if (curId === epId) {
        setRevoiceUi({
          disabled: false,
          spinning: false,
          title: 'Regenerate Studio Audio',
          caption: 'Re-voice status unreachable',
        });
      }
      return { ok: false, reason: 'network_error' };
    }
  }

  async function regenerateEpisodeAudio() {
    const tp = global.TechPulse || {};
    const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    if (!epId || !ep) return { ok: false, reason: 'no_episode_selected' };
    if (isDemoEpisodeRecord(ep)) {
      setRevoiceUi({ disabled: true, spinning: false, title: DEMO_REVOICE_TITLE, caption: DEMO_REVOICE_BADGE });
      return { ok: false, status: 409, reason: 'demo_episode' };
    }
    const fetchApi = tp.api && typeof tp.api.apiFetch === 'function' ? tp.api.apiFetch : global.apiFetch;
    if (typeof fetchApi !== 'function') return { ok: false, reason: 'fetch_unavailable' };

    clearRevoicePoll();
    revoiceActiveEpisodeId = epId;
    setRevoiceUi({
      disabled: true,
      spinning: true,
      title: 'Background re-voicing in progress',
      caption: 'Re-voicing v2...',
    });

    const isStillSelected = () => {
      const curId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
      return curId === epId;
    };

    try {
      const res = await fetchApi('/api/episodes/' + encodeURIComponent(epId) + '/revoice', {
        method: 'POST',
        suppressErrorBanner: true,
      });
      let body = null;
      try { body = await res.json(); } catch (e) { body = null; }
      if (res.status === 409) {
        clearRevoicePoll();
        const detailCode = body && ((body.detail && body.detail.code) || body.code || body.detail);
        const isDemo409 = String(detailCode || '').includes('demo');
        if (isStillSelected()) {
          setRevoiceUi({
            disabled: isDemo409,
            spinning: false,
            title: isDemo409 ? DEMO_REVOICE_TITLE : 'Re-voicing unavailable',
            caption: isDemo409 ? DEMO_REVOICE_BADGE : 'Re-voicing already active or blocked',
          });
        }
        return { ok: false, status: 409, data: body };
      }
      if (!res.ok) {
        clearRevoicePoll();
        if (isStillSelected()) {
          setRevoiceUi({
            disabled: false,
            spinning: false,
            title: 'Regenerate Studio Audio',
            caption: 'Re-voicing unavailable (HTTP ' + res.status + ')',
          });
        }
        return { ok: false, status: res.status, data: body };
      }
      const ver = (body && (body.target_version || body.version)) || 'v2';
      if (body && (body.status === 'completed' || body.audio_url)) {
        clearRevoicePoll();
        hotSwapRevoicedEpisode(ep, body);
        if (isStillSelected()) {
          setRevoiceUi({
            disabled: false,
            spinning: false,
            title: 'Regenerate Studio Audio',
            caption: 'Studio audio ' + ver + ' active',
          });
        }
        return { ok: true, status: 'completed', data: body };
      }
      if (isStillSelected()) {
        setRevoiceUi({
          disabled: true,
          spinning: true,
          title: 'Background re-voicing in progress',
          caption: 'Re-voicing ' + ver + '...',
        });
      }
      if (revoiceActiveEpisodeId === epId && isStillSelected() && typeof global.setTimeout === 'function') {
        revoicePollTimer = global.setTimeout(() => pollRevoiceStatusOnce(epId), 1500);
      }
      return { ok: true, status: 'accepted', version: ver, data: body };
    } catch (e) {
      clearRevoicePoll();
      if (isStillSelected()) {
        setRevoiceUi({
          disabled: false,
          spinning: false,
          title: 'Regenerate Studio Audio',
          caption: 'Re-voicing request failed',
        });
      }
      return { ok: false, reason: 'network_error' };
    }
  }

  function initAudioSource(epId) {
    clearAudio();
    const seq = ++audioInitSeq;
    const tp = global.TechPulse || {};
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    const audio = getAudio();
    const url = episodeAudioUrl(ep);
    const doc = global.document;
    const playBtn = doc ? doc.getElementById('play-btn') : null;
    if (playBtn) playBtn.disabled = !url;
    const heroPlayBtn = doc ? doc.getElementById('hero-play-btn') : null;
    if (heroPlayBtn) heroPlayBtn.disabled = !url;
    const scrubber = doc ? doc.getElementById('audio-scrubber') : null;
    if (scrubber) {
      scrubber.disabled = !url;
      scrubber.value = '0';
    }
    syncScrubberVisualAndAria(0, '00:00', (ep && ep.duration) || '00:00');

    updateVoiceMetadata(ep);

    if (audio && url) {
      const attach = () => {
        if (seq !== audioInitSeq) return;
        audio.src = url;
        if (typeof audio.load === 'function') audio.load();
        hideAudioStatus();
      };
      if (readStoredKey()) {
        ensureAudioSession().then((ok) => {
          if (seq !== audioInitSeq) return;
          if (ok) attach();
          else showAudioStatus('Episode audio unavailable.', true);
        });
      } else {
        attach();
      }
    } else {
      const reason = ep && ep.audio_availability && ep.audio_availability.podcast && ep.audio_availability.podcast.reason;
      showAudioStatus(reason ? ('Episode audio unavailable: ' + reason) : 'Episode audio unavailable.', true);
    }
  }

  function togglePlay() {
    const tp = global.TechPulse || {};
    const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    const audio = getAudio();
    const url = episodeAudioUrl(ep);
    if (!audio || !epId || !url) return;
    if (!readStoredKey() && !audio.src) return;
    if (audio.paused) {
      userInitiatedPlay = true;
      const selected = epId;
      const playNow = () => {
        const nowId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
        if (selected !== nowId) return;
        if (!audio.src) {
          audio.src = url;
          if (typeof audio.load === 'function') audio.load();
        }
        Promise.resolve(audio.play()).catch(() => {
          const curId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
          if (selected === curId) showAudioStatus('Episode audio unavailable.', true);
        });
      };
      if (readStoredKey()) {
        ensureAudioSession().then(playNow);
      } else {
        playNow();
      }
    } else {
      audio.pause();
      isPlaying = false;
      setEqPlaying(false);
      showAudioStatus('Paused', false);
    }
  }

  function setSpeed(speed) {
    const a = getAudio();
    if (a) a.playbackRate = speed;
    const doc = global.document;
    if (!doc || typeof doc.querySelectorAll !== 'function') return;
    doc.querySelectorAll('.speed-btn').forEach((b) => {
      const match = b.textContent === speed + 'x' || b.innerText === speed + 'x' || Number(b.getAttribute('data-playback-speed')) === speed;
      b.className = match ? 'speed-btn is-active' : 'speed-btn';
      if (typeof b.setAttribute === 'function') {
        b.setAttribute('aria-pressed', match ? 'true' : 'false');
      }
    });
  }

  function jumpTo(seconds, label) {
    const tp = global.TechPulse || {};
    const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    const a = getAudio();
    const url = episodeAudioUrl(ep);
    if (!a || !url || !isSeekAlignedForEpisode(ep) || typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return;
    userInitiatedPlay = true;
    const runJump = () => {
      const nowId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
      if (nowId !== epId) return;
      if (!a.src || !a.src.endsWith(url)) {
        a.pause();
        a.src = url;
        if (typeof a.load === 'function') a.load();
      }
      const doc = global.document;
      const curTime = doc ? doc.getElementById('current-time') : null;
      if (curTime && label) curTime.textContent = label;
      const dur = (!isNaN(a.duration) && a.duration > 0)
        ? a.duration
        : (ep && typeof ep.total_seconds === 'number' && ep.total_seconds > 0 ? ep.total_seconds : 0);
      const pct = dur > 0 ? Math.max(0, Math.min(100, (seconds / dur) * 100)) : 0;
      const scrubber = doc ? doc.getElementById('audio-scrubber') : null;
      if (scrubber && dur > 0) scrubber.value = String(Math.round(pct * 10));
      syncScrubberVisualAndAria(pct, label || formatClockSeconds(seconds), dur > 0 ? formatClockSeconds(dur) : undefined);
      applySafeCurrentTime(a, seconds);
      syncActiveChapter(seconds, true);
      if (a.paused) {
        Promise.resolve(a.play()).catch(() => showAudioStatus('Episode audio unavailable.', true));
      }
    };
    if (readStoredKey()) {
      ensureAudioSession().then(runJump);
    } else {
      runJump();
    }
  }

  function seekAudio(event) {
    if (!event || !event.currentTarget || typeof event.currentTarget.getBoundingClientRect !== 'function') return;
    if (event.target && event.target.id === 'audio-scrubber') return;
    const tp = global.TechPulse || {};
    const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    if (!episodeAudioUrl(ep)) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect || !(rect.width > 0)) return;
    const clickX = event.clientX - rect.left;
    const pct = Math.max(0, Math.min(100, (clickX / rect.width) * 100));
    const doc = global.document;
    const prog = doc ? doc.getElementById('progress-bar') : null;
    if (prog) prog.style.width = pct + '%';
    const scrubber = doc ? doc.getElementById('audio-scrubber') : null;
    if (scrubber) scrubber.value = String(Math.round(pct * 10));
    const a = getAudio();
    const dur = (a && !isNaN(a.duration) && a.duration > 0)
      ? a.duration
      : (ep && typeof ep.total_seconds === 'number' && ep.total_seconds > 0 ? ep.total_seconds : 0);
    if (a && dur > 0) {
      const targetSecs = (pct / 100) * dur;
      syncScrubberVisualAndAria(pct, formatClockSeconds(targetSecs), formatClockSeconds(dur));
      applySafeCurrentTime(a, targetSecs);
    } else {
      syncScrubberVisualAndAria(pct);
    }
  }

  function seekFromScrubberValue(rawVal) {
    const tp = global.TechPulse || {};
    const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    if (!episodeAudioUrl(ep)) return;
    const val = Math.max(0, Math.min(1000, Number(rawVal) || 0));
    const pct = val / 10;
    const doc = global.document;
    const prog = doc ? doc.getElementById('progress-bar') : null;
    if (prog) prog.style.width = pct + '%';
    const a = getAudio();
    const dur = (a && !isNaN(a.duration) && a.duration > 0)
      ? a.duration
      : (ep && typeof ep.total_seconds === 'number' && ep.total_seconds > 0 ? ep.total_seconds : 0);
    if (a && dur > 0) {
      const targetSecs = (pct / 100) * dur;
      const curLabel = formatClockSeconds(targetSecs);
      const curTime = doc ? doc.getElementById('current-time') : null;
      if (curTime) curTime.textContent = curLabel;
      syncScrubberVisualAndAria(pct, curLabel, formatClockSeconds(dur));
      applySafeCurrentTime(a, targetSecs);
      syncActiveChapter(targetSecs, true);
    } else {
      syncScrubberVisualAndAria(pct);
    }
  }

  let renderedChapters = [];
  let activeChapterIndex = 0;
  let lastSyncedRenderKey = '';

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

  function stepNextChapter() {
    if (!renderedChapters.length) return -1;
    const nextIdx = (activeChapterIndex + 1) % renderedChapters.length;
    activeChapterIndex = nextIdx;
    lastSyncedRenderKey = '';
    const targetCh = renderedChapters[nextIdx];
    syncActiveChapter(null, true);
    if (targetCh && targetCh._seekable && typeof targetCh._seconds === 'number') {
      jumpTo(targetCh._seconds, targetCh._jumpTime || '');
    }
    return nextIdx;
  }

  function selectChapterIndex(idx, shouldSeek) {
    if (!Number.isInteger(idx) || idx < 0 || idx >= renderedChapters.length) return;
    activeChapterIndex = idx;
    lastSyncedRenderKey = '';
    const targetCh = renderedChapters[idx];
    syncActiveChapter(null, true);
    if (shouldSeek && targetCh && targetCh._seekable && typeof targetCh._seconds === 'number') {
      jumpTo(targetCh._seconds, targetCh._jumpTime || '');
    }
  }

  function syncActiveChapter(currentSeconds, notifyBriefing = true) {
    const doc = global.document;
    if (!renderedChapters.length) {
      activeChapterIndex = 0;
      if (doc) {
        const chCounter = doc.getElementById('console-ch-counter');
        if (chCounter) chCounter.textContent = 'Ch 0 of 0';
        const playerCh = doc.getElementById('player-active-chapter');
        if (playerCh) playerCh.textContent = 'No active chapter';
      }
      return;
    }
    let idx = 0;
    const hasTimedChapters = renderedChapters.some(
      (c) => c && typeof c._seconds === 'number' && Number.isFinite(c._seconds)
    );
    if (hasTimedChapters && typeof currentSeconds === 'number' && Number.isFinite(currentSeconds)) {
      for (let i = 0; i < renderedChapters.length; i++) {
        const start = renderedChapters[i]._seconds;
        if (typeof start === 'number' && Number.isFinite(start) && currentSeconds >= start) {
          idx = i;
        }
      }
    } else {
      idx = Math.min(Math.max(activeChapterIndex, 0), renderedChapters.length - 1);
    }
    activeChapterIndex = idx;
    if (doc) {
      const chCounter = doc.getElementById('console-ch-counter');
      if (chCounter) chCounter.textContent = 'Ch ' + (idx + 1) + ' of ' + renderedChapters.length;
      const activeCh = renderedChapters[idx];
      const playerCh = doc.getElementById('player-active-chapter');
      if (playerCh && activeCh) {
        playerCh.textContent = 'Ch ' + String(idx + 1).padStart(2, '0') + ' \u00b7 ' + cleanPlayerChapterTitle(activeCh._title || activeCh.title || 'Chapter');
      }
      const list = doc.getElementById('chapters-list');
      if (list && typeof list.querySelectorAll === 'function') {
        const segs = list.querySelectorAll('.bc-seg');
        segs.forEach((seg, segIdx) => {
          if (!seg || !seg.classList) return;
          seg.classList.remove('active', 'done');
          if (segIdx < idx) seg.classList.add('done');
          else if (segIdx === idx) seg.classList.add('active');
        });
      }
    }
    if (notifyBriefing) {
      const tp = global.TechPulse || {};
      const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
      const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
      const renderKey = epId + ':' + idx;
      if (ep && renderKey !== lastSyncedRenderKey && tp.briefings && typeof tp.briefings.renderSyncedBriefing === 'function') {
        lastSyncedRenderKey = renderKey;
        tp.briefings.renderSyncedBriefing(ep, idx, renderedChapters);
      }
    }
  }

  function renderChapters(ep) {
    const doc = global.document;
    if (!doc) return;
    const container = doc.getElementById('chapters-list');
    if (!container) return;
    const cueStatusEl = doc.getElementById('chapters-cue-status');
    const tp = global.TechPulse || {};
    const esc = safeEscapeHtml;
    const safe = tp.api && typeof tp.api.safeUrl === 'function' ? tp.api.safeUrl : () => '#';
    const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
      ? tp.episodes.isManagedEpisode(ep)
      : ep && ep.schema === 'techpulse-managed-episode-v1';
    const display = !isManaged && tp.episodes && typeof tp.episodes.readStoryDisplay === 'function'
      ? tp.episodes.readStoryDisplay(ep)
      : { state: 'absent', byId: new Map() };

    if (!isManaged && display.state === 'invalid') {
      renderedChapters = [];
      activeChapterIndex = 0;
      lastSyncedRenderKey = '';
      container.textContent = 'Chapter evidence unavailable: invalid story display contract.';
      if (cueStatusEl) cueStatusEl.textContent = 'Timing unavailable';
      if (tp.briefings && typeof tp.briefings.renderSyncedBriefing === 'function') {
        tp.briefings.renderSyncedBriefing(ep, 0, []);
      }
      syncActiveChapter(null, true);
      return;
    }

    const domainIds = tp.DOMAIN_IDS || ['ai', 'cloud', 'data', 'sec', 'devops', 'arch', 'finops', 'gov'];
    const rawChapters = Array.isArray(ep && ep.chapters) ? ep.chapters : [];
    const chapters = isManaged
      ? rawChapters.filter((c) => c && typeof c === 'object')
      : rawChapters.filter((c) => c && (
        display.state === 'valid'
          ? display.byId.has(c.story_id)
          : !ep.content_availability || (domainIds.includes(c.domain) && tp.episodes.hasDomainContent(ep, c.domain))
      )).map((c) => {
        const story = display.byId.get(c.story_id);
        return story ? { ...c, title: story.source_title, source_name: story.source_name, source_url: story.source_url } : c;
      });

    const audioPlayable = Boolean(episodeAudioUrl(ep));
    const aligned = isSeekAlignedForEpisode(ep);
    const cueStatus = getCueAlignmentStatus(ep);

    if (cueStatusEl) {
      if (!audioPlayable) {
        cueStatusEl.textContent = 'Audio unavailable — citations readable';
      } else if (!aligned) {
        cueStatusEl.textContent = 'Timing unestablished — plain audio only (' + (cueStatus || 'unaligned') + ')';
      } else {
        cueStatusEl.textContent = 'Tap timestamp';
      }
    }

    if (!chapters.length) {
      renderedChapters = [];
      activeChapterIndex = 0;
      lastSyncedRenderKey = '';
      container.textContent = 'No chapters recorded for this episode.';
      if (tp.briefings && typeof tp.briefings.renderSyncedBriefing === 'function') {
        tp.briefings.renderSyncedBriefing(ep, 0, []);
      }
      syncActiveChapter(null, true);
      return;
    }

    const enriched = [];
    container.innerHTML = chapters.map((c, idx) => {
      const title = c.chapter_title || c.title || 'Chapter';
      const sourceName = c.source_name || c.sourceName || c.publisher || 'Source';
      const sourceUrl = c.source_url || c.sourceUrl || (Array.isArray(c.publisher_urls) && c.publisher_urls[0]) || '#';
      let seconds = null;
      if (aligned) {
        const rawSec = Object.prototype.hasOwnProperty.call(c, 'measured_start_seconds')
          ? c.measured_start_seconds
          : c.seconds;
        if (rawSec !== undefined && rawSec !== null) {
          if (typeof rawSec === 'number' && Number.isFinite(rawSec) && rawSec >= 0) seconds = rawSec;
        } else if (typeof c.time === 'string' && /^(?:\d{1,2}:)?\d{1,2}:[0-5]\d$/.test(c.time)) {
          const parts = c.time.split(':').map(Number);
          if (parts.length === 2 || parts[1] < 60) seconds = parts.reduce((total, part) => total * 60 + part, 0);
        }
      }
      const totalSeconds = typeof ep.total_seconds === 'number' && Number.isFinite(ep.total_seconds) && ep.total_seconds > 0
        ? ep.total_seconds
        : null;
      const seekable = aligned && audioPlayable && seconds !== null && (totalSeconds === null || seconds < totalSeconds);
      const jumpTime = seekable
        ? String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(Math.floor(seconds % 60)).padStart(2, '0')
        : (audioPlayable && !aligned ? 'Timing unestablished' : 'Unavailable');

      enriched.push({ ...c, _seconds: seconds, _seekable: seekable, _jumpTime: jumpTime, _title: title, _sourceName: sourceName, _sourceUrl: sourceUrl });

      const citations = Array.isArray(c.citations) ? c.citations : [];
      const extraLinks = Array.isArray(c.publisher_urls) && c.publisher_urls.length > 1
        ? c.publisher_urls.slice(1).map((u, linkIdx) => {
          const safeHref = safe(u);
          return safeHref !== '#'
            ? '<a href="' + esc(safeHref) + '" target="_blank" rel="noopener noreferrer" class="theme-accent-text hover:underline">Read #' + (linkIdx + 2) + '</a>'
            : '';
        }).join('')
        : '';

      const inspectBtns = citations.filter((cit) => cit && cit.article_id && cit.version_id && cit.passage_id).slice(0, 2).map((cit) =>
        '<button type="button" data-passage-article="' + esc(cit.article_id) + '" data-passage-version="' + esc(cit.version_id) + '" data-passage-id="' + esc(cit.passage_id) + '" class="tp-inspect-passage theme-accent-text hover:underline">Passage</button>'
      ).join('');

      const safeMainHref = safe(sourceUrl);
      const readLinkHtml = safeMainHref !== '#'
        ? '<a href="' + esc(safeMainHref) + '" target="_blank" rel="noopener noreferrer" class="theme-accent-text hover:underline">Read</a>'
        : '';

      const chapterLabel = /^\d+\.\s/.test(String(title).trim())
        ? String(title)
        : (idx + 1) + '. ' + String(title);

      return '<div ' + (c.story_id ? 'data-story-id="' + esc(c.story_id) + '" ' : '') +
        'data-chapter-index="' + idx + '" class="bc-seg cursor-pointer' + (idx === 0 ? ' active' : '') + '">' +
        '<div class="bc-seg-head">' +
        '<button type="button" ' + (seekable ? 'data-seek-seconds="' + String(seconds) + '" data-seek-label="' + esc(jumpTime) + '"' : 'disabled aria-disabled="true"') +
        ' class="bc-seg-t">' + esc(jumpTime) + '</button>' +
        '<span class="text-[9px] font-mono text-[var(--fg-dim)] truncate">' + esc(sourceName) + '</span>' +
        '</div>' +
        '<div class="bc-seg-lbl" title="' + esc(title) + '">' + esc(chapterLabel) + '</div>' +
        (inspectBtns || readLinkHtml || extraLinks
          ? '<div class="bc-seg-meta">' + inspectBtns + readLinkHtml + extraLinks + '</div>'
          : '') +
        '</div>';
    }).join('');

    renderedChapters = enriched;
    activeChapterIndex = 0;
    lastSyncedRenderKey = '';
    syncActiveChapter(null, true);
  }

  function bindAudioEvents() {
    const audio = getAudio();
    const doc = global.document;
    const scrubber = doc ? doc.getElementById('audio-scrubber') : null;
    if (scrubber && typeof scrubber.addEventListener === 'function') {
      scrubber.addEventListener('input', () => seekFromScrubberValue(scrubber.value));
      scrubber.addEventListener('change', () => seekFromScrubberValue(scrubber.value));
    }
    const chList = doc ? doc.getElementById('chapters-list') : null;
    if (chList && typeof chList.addEventListener === 'function') {
      chList.addEventListener('click', (event) => {
        const seekBtn = event.target && typeof event.target.closest === 'function'
          ? event.target.closest('button[data-seek-seconds]')
          : null;
        if (seekBtn && !seekBtn.disabled) {
          const sec = Number(seekBtn.getAttribute('data-seek-seconds'));
          const label = seekBtn.getAttribute('data-seek-label') || '';
          if (Number.isFinite(sec) && sec >= 0 && typeof jumpTo === 'function') {
            jumpTo(sec, label);
          }
          return;
        }
        if (event.target && typeof event.target.closest === 'function' && event.target.closest('a, button')) return;
        const seg = event.target && typeof event.target.closest === 'function' ? event.target.closest('[data-chapter-index]') : null;
        if (!seg) return;
        const idx = Number(seg.getAttribute('data-chapter-index'));
        if (Number.isInteger(idx) && idx >= 0 && idx < renderedChapters.length) {
          activeChapterIndex = idx;
          syncActiveChapter(null, true);
          const cardSeekBtn = typeof seg.querySelector === 'function'
            ? seg.querySelector('button[data-seek-seconds]')
            : null;
          if (cardSeekBtn && !cardSeekBtn.disabled) {
            const sec = Number(cardSeekBtn.getAttribute('data-seek-seconds'));
            const label = cardSeekBtn.getAttribute('data-seek-label') || '';
            if (Number.isFinite(sec) && sec >= 0 && typeof jumpTo === 'function') {
              jumpTo(sec, label);
            }
          }
        }
      });
    }
    if (!audio || typeof audio.addEventListener !== 'function') return;
    const tp = global.TechPulse || {};

    audio.addEventListener('play', () => {
      isPlaying = true;
      setEqPlaying(true);
      const playIcon = doc.getElementById('play-icon');
      const pauseIcon = doc.getElementById('pause-icon');
      if (playIcon) playIcon.classList.add('hidden');
      if (pauseIcon) pauseIcon.classList.remove('hidden');
      const heroPlayLabel = doc.getElementById('hero-play-label');
      if (heroPlayLabel) heroPlayLabel.textContent = '\u275a\u275a Pause Episode';
      const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
      showAudioStatus('Playing: ' + epId, false);
    });

    audio.addEventListener('pause', () => {
      isPlaying = false;
      setEqPlaying(false);
      const playIcon = doc.getElementById('play-icon');
      const pauseIcon = doc.getElementById('pause-icon');
      if (playIcon) playIcon.classList.remove('hidden');
      if (pauseIcon) pauseIcon.classList.add('hidden');
      const heroPlayLabel = doc.getElementById('hero-play-label');
      if (heroPlayLabel) heroPlayLabel.textContent = '\u25b6 Play Episode';
      showAudioStatus('Paused', false);
    });

    audio.addEventListener('error', () => {
      isPlaying = false;
      setEqPlaying(false);
      if (!userInitiatedPlay) return;
      showAudioStatus('Episode audio playback failed; article evidence remains readable.', true);
    });

    audio.addEventListener('loadedmetadata', () => {
      if (!isNaN(audio.duration) && audio.duration > 0) {
        const totLabel = formatClockSeconds(audio.duration);
        const totalEl = doc ? doc.getElementById('total-time') : null;
        if (totalEl && (!totalEl.textContent || totalEl.textContent === '00:00')) {
          totalEl.textContent = totLabel;
        }
        syncScrubberVisualAndAria(0, formatClockSeconds(audio.currentTime || 0), totLabel);
      }
    });

    audio.addEventListener('timeupdate', () => {
      if (!isNaN(audio.duration) && audio.duration > 0) {
        const curLabel = formatClockSeconds(audio.currentTime);
        const totLabel = formatClockSeconds(audio.duration);
        const curTime = doc.getElementById('current-time');
        if (curTime) curTime.textContent = curLabel;
        const pct = Math.max(0, Math.min(100, (audio.currentTime / audio.duration) * 100));
        const prog = doc.getElementById('progress-bar');
        if (prog) prog.style.width = pct + '%';
        const range = doc.getElementById('audio-scrubber');
        if (range) range.value = String(Math.round(pct * 10));
        syncScrubberVisualAndAria(pct, curLabel, totLabel);
        syncActiveChapter(audio.currentTime, true);
      }
    });

    audio.addEventListener('ended', () => {
      isPlaying = false;
      setEqPlaying(false);
      const playIcon = doc.getElementById('play-icon');
      const pauseIcon = doc.getElementById('pause-icon');
      if (playIcon) playIcon.classList.remove('hidden');
      if (pauseIcon) pauseIcon.classList.add('hidden');
      const heroPlayLabel = doc.getElementById('hero-play-label');
      if (heroPlayLabel) heroPlayLabel.textContent = '\u25b6 Play Episode';
      const prog = doc.getElementById('progress-bar');
      if (prog) prog.style.width = '0%';
      const range = doc.getElementById('audio-scrubber');
      if (range) range.value = '0';
      syncScrubberVisualAndAria(0, '00:00');
    });
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.audio = {
    getAudio,
    showAudioStatus,
    clearAudio,
    mediaUrl,
    episodeAudioUrl,
    ensureAudioSession,
    getCueAlignmentStatus,
    isSeekAlignedForEpisode,
    initAudioSource,
    togglePlay,
    setSpeed,
    jumpTo,
    seekAudio,
    seekFromScrubberValue,
    stepNextChapter,
    selectChapterIndex,
    renderChapters,
    syncActiveChapter,
    updateRevoiceControls,
    regenerateEpisodeAudio,
    pollRevoiceStatusOnce,
    bindAudioEvents,
    getRenderedChapters: () => renderedChapters.slice(),
    getActiveChapterIndex: () => activeChapterIndex,
    isPlaying: () => isPlaying,
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), audio: true };
  global.TechPulse = TechPulse;

  global.getAudio = getAudio;
  global.showAudioStatus = showAudioStatus;
  global.clearAudio = clearAudio;
  global.mediaUrl = mediaUrl;
  global.episodeAudioUrl = episodeAudioUrl;
  global.initAudioSource = initAudioSource;
  global.togglePlay = togglePlay;
  global.setSpeed = setSpeed;
  global.jumpTo = jumpTo;
  global.seekAudio = seekAudio;
  global.stepNextChapter = stepNextChapter;
  global.regenerateEpisodeAudio = regenerateEpisodeAudio;
  global.renderChapters = renderChapters;
})(typeof globalThis !== 'undefined' ? globalThis : window);
