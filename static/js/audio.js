/**
 * TechPulse OS — In-App Main Audio & Measured Chapter Seek Engine (TP22, TP30, T24, T39)
 * Uses <audio id="native-audio" src="/audio/..."> directly (no fetch-to-Blob,
 * preserving Range 206 seeking and session-cookie media auth).
 * Domain audio UI and per-domain listen controls are permanently removed (Option 4A).
 */
(function (global) {
  'use strict';

  let isPlaying = false;
  let audioInitSeq = 0;
  let audioSessionKey = '';
  let audioSessionAt = 0;
  let audioSessionInflight = null;
  const AUDIO_SESSION_REFRESH_MS = 45 * 60 * 1000;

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
      ? 'text-[10px] font-mono text-rose-400 mt-1'
      : 'text-[10px] font-mono text-cyan-400 mt-1';
    el.textContent = msg;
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

  function clearAudio() {
    const audio = getAudio();
    if (audio) {
      audio.pause();
      audio.removeAttribute('src');
      if (typeof audio.load === 'function') audio.load();
    }
    isPlaying = false;
    setEqPlaying(false);
    const doc = global.document;
    if (!doc) return;
    const playIcon = doc.getElementById('play-icon');
    const pauseIcon = doc.getElementById('pause-icon');
    if (playIcon) playIcon.classList.remove('hidden');
    if (pauseIcon) pauseIcon.classList.add('hidden');
  }

  function mediaUrl(value) {
    if (typeof value !== 'string') return '';
    const path = value.startsWith('/audio/') ? value : '/audio/' + value;
    return /^\/audio\/ep-[0-9]+\.mp3$/.test(path) ? path : '';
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
      // Legacy retained episodes without cue_alignment_status follow numeric/time validation.
      const tp = global.TechPulse || {};
      const isManaged = tp.episodes && typeof tp.episodes.isManagedEpisode === 'function'
        ? tp.episodes.isManagedEpisode(ep)
        : ep.schema === 'techpulse-managed-episode-v1';
      return !isManaged;
    }
    return status === 'measured_aligned';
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

    const voiceEl = doc ? doc.getElementById('audio-voice-info') : null;
    if (voiceEl) {
      const presenter = ep && (ep.presenter || ep.presenter_name || (ep.narration && ep.narration.presenter_name));
      const voiceId = ep && (ep.voice_id || ep.audio_voice || (ep.narration && ep.narration.voice_id));
      if (presenter && voiceId) {
        voiceEl.textContent = 'Presenter: ' + presenter + ' (' + voiceId + ')';
      } else if (presenter) {
        voiceEl.textContent = 'Presenter: ' + presenter;
      } else if (ep && typeof ep.hosts === 'string' && ep.hosts.trim()) {
        voiceEl.textContent = 'Recorded hosts: ' + ep.hosts;
      } else {
        voiceEl.textContent = 'Presenter voice metadata unavailable';
      }
    }

    if (audio && url) {
      const attach = () => {
        if (seq !== audioInitSeq) return;
        audio.src = url;
        if (typeof audio.load === 'function') audio.load();
        showAudioStatus('Ready: ' + epId + ' — Main episode briefing', false);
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
      b.className = 'speed-btn px-2 sm:px-2.5 py-1 rounded-lg text-slate-400 hover:text-white text-[11px]';
      if (b.textContent === speed + 'x' || b.innerText === speed + 'x') {
        b.className = 'speed-btn px-2 sm:px-2.5 py-1 rounded-lg text-white font-bold bg-white/15 text-[11px]';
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
      if (curTime) curTime.textContent = label;
      a.currentTime = seconds;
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
    const tp = global.TechPulse || {};
    const epId = tp.state && typeof tp.state.getCurrentEpisodeId === 'function' ? tp.state.getCurrentEpisodeId() : '';
    const ep = tp.state && typeof tp.state.getEpisode === 'function' ? tp.state.getEpisode(epId) : null;
    if (!episodeAudioUrl(ep)) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const clickX = event.clientX - rect.left;
    const pct = Math.max(0, Math.min(100, (clickX / rect.width) * 100));
    const doc = global.document;
    const prog = doc ? doc.getElementById('progress-bar') : null;
    if (prog) prog.style.width = pct + '%';
    const a = getAudio();
    if (a && !isNaN(a.duration) && a.duration > 0) {
      a.currentTime = (pct / 100) * a.duration;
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

  function syncActiveChapter(currentSeconds, notifyBriefing = true) {
    const doc = global.document;
    if (!renderedChapters.length) {
      activeChapterIndex = 0;
      if (doc) {
        const chCounter = doc.getElementById('console-ch-counter');
        if (chCounter) chCounter.textContent = 'Ch 0 of 0';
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
      showAudioStatus('Paused', false);
    });

    audio.addEventListener('error', () => {
      isPlaying = false;
      setEqPlaying(false);
      showAudioStatus('Episode audio playback failed; article evidence remains readable.', true);
    });

    audio.addEventListener('timeupdate', () => {
      if (!isNaN(audio.duration) && audio.duration > 0) {
        const curSecs = Math.floor(audio.currentTime);
        const mins = Math.floor(curSecs / 60).toString().padStart(2, '0');
        const secs = (curSecs % 60).toString().padStart(2, '0');
        const curTime = doc.getElementById('current-time');
        if (curTime) curTime.textContent = mins + ':' + secs;
        const pct = (audio.currentTime / audio.duration) * 100;
        const prog = doc.getElementById('progress-bar');
        if (prog) prog.style.width = pct + '%';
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
      const prog = doc.getElementById('progress-bar');
      if (prog) prog.style.width = '0%';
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
    renderChapters,
    syncActiveChapter,
    bindAudioEvents,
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
  global.renderChapters = renderChapters;
})(typeof globalThis !== 'undefined' ? globalThis : window);
