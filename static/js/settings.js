/**
 * TechPulse OS — Versioned Settings, Gemini Studio Host Voices, Keygate & Providers
 * (TP23, TP26, TP38, TP40)
 * Never stores provider secrets in browser storage or reads back plaintext keys.
 * Preserves volatile provider key inputs on error and clears them on commit.
 */
(function (global) {
  'use strict';

  const STORAGE_CLASSES = ['episodes', 'audio', 'evidence', 'staging', 'audit_control', 'other'];
  const PROVIDERS = ['gemini', 'openrouter'];
  const DEFAULT_STUDIO_VOICES = [
    'Puck', 'Kore', 'Charon', 'Fenrir', 'Aoede', 'Leda', 'Orus', 'Zephyr',
    'Achernar', 'Achird', 'Algenib', 'Algieba', 'Alnilam', 'Autonoe', 'Callirrhoe',
    'Despina', 'Enceladus', 'Erinome', 'Gacrux', 'Iapetus', 'Laomedeia',
    'Pulcherrima', 'Rasalgethi', 'Sadachbia', 'Sadaltager', 'Schedar', 'Sulafat',
    'Umbriel', 'Vindemiatrix', 'Zubenelgenubi'
  ];

  let currentRevision = 0;
  let currentConfig = null;
  let homelabChatEnabled = false;
  let studioVoicesSupported = false;
  let keygateManaged = false;
  let initializationMode = null; // null | 'fresh' | 'migrate' | 'blocked'
  let providerCredentials = {};
  let handlersBound = false;

  function el(id) {
    return global.document ? global.document.getElementById(id) : null;
  }

  function setText(id, text) {
    const node = el(id);
    if (node) {
      const value = text == null ? '' : String(text);
      node.textContent = value;
      if ('innerText' in node && typeof node.innerText === 'string') {
        node.innerText = value;
      }
    }
  }

  function show(id, visible) {
    const node = el(id);
    if (!node || !node.classList) return;
    if (visible) node.classList.remove('hidden');
    else node.classList.add('hidden');
  }

  function apiFetchFn() {
    const tp = global.TechPulse || {};
    if (tp.api && typeof tp.api.apiFetch === 'function') return tp.api.apiFetch;
    return global.apiFetch;
  }

  function getCsrfToken() {
    const tp = global.TechPulse || {};
    if (tp.auth && typeof tp.auth.getCsrfToken === 'function') {
      return tp.auth.getCsrfToken() || '';
    }
    return '';
  }

  async function readJsonSafe(res) {
    try {
      return await res.json();
    } catch (e) {
      return null;
    }
  }

  function formatApiError(body, status, fallback) {
    if (!body) return fallback || ('Request failed (HTTP ' + status + ').');
    const d = body.detail;
    if (typeof d === 'string' && d) return d;
    if (d && typeof d === 'object') {
      if (d.fields && typeof d.fields === 'object') {
        const pairs = Object.entries(d.fields).map(([k, v]) => k + ': ' + v);
        if (pairs.length) return pairs.join('; ');
      }
      if (typeof d.message === 'string' && d.message) return d.message;
      if (typeof d.detail === 'string' && d.detail) return d.detail;
      if (typeof d.reason === 'string' && d.reason) return d.reason;
    }
    return fallback || ('Request failed (HTTP ' + status + ').');
  }

  function parseProviderRevision(cred) {
    if (!cred || typeof cred !== 'object') return 0;
    if (Number.isInteger(cred.revision) && cred.revision >= 0) return cred.revision;
    if (typeof cred.credential_revision === 'string') {
      const m = /:rev-([0-9]+)$/.exec(cred.credential_revision);
      if (m) return Number(m[1]);
    }
    return 0;
  }

  function normalizeVoiceList(rawList) {
    const source = Array.isArray(rawList) && rawList.length ? rawList : DEFAULT_STUDIO_VOICES;
    return source.map((entry) => {
      if (typeof entry === 'string' && entry.trim()) {
        return { id: entry.trim(), label: entry.trim() };
      }
      if (entry && typeof entry === 'object' && typeof (entry.id || entry.voice_id || entry.name) === 'string') {
        const id = String(entry.id || entry.voice_id || entry.name).trim();
        const label = typeof entry.label === 'string' && entry.label.trim()
          ? entry.label.trim()
          : (entry.tone ? id + ' — ' + entry.tone : id);
        return { id, label };
      }
      return null;
    }).filter(Boolean);
  }

  function populateVoiceSelect(selectEl, voices, selectedVoice) {
    if (!selectEl) return;
    if (global.document && typeof global.document.createElement === 'function' && typeof selectEl.replaceChildren === 'function') {
      const opts = voices.map((v) => {
        const opt = global.document.createElement('option');
        opt.value = v.id;
        opt.textContent = v.label;
        if (v.id === selectedVoice) opt.selected = true;
        return opt;
      });
      selectEl.replaceChildren(...opts);
    }
    if (selectedVoice) {
      selectEl.value = selectedVoice;
    }
  }

  function renderStudioVoices(data) {
    const cfg = (data && data.config) || {};
    const hasBackendVoices = Boolean(
      (data && Array.isArray(data.available_studio_voices)) ||
      ('voice_male' in cfg) ||
      ('voice_female' in cfg)
    );
    studioVoicesSupported = hasBackendVoices;

    const voices = normalizeVoiceList(data && data.available_studio_voices);
    const maleEl = el('setting-voice-male');
    const femaleEl = el('setting-voice-female');

    if (hasBackendVoices) {
      const maleVal = (typeof cfg.voice_male === 'string' && cfg.voice_male.trim()) ? cfg.voice_male.trim() : 'Puck';
      const femaleVal = (typeof cfg.voice_female === 'string' && cfg.voice_female.trim()) ? cfg.voice_female.trim() : 'Kore';
      populateVoiceSelect(maleEl, voices, maleVal);
      populateVoiceSelect(femaleEl, voices, femaleVal);
    } else if (global.document && typeof global.document.createElement === 'function') {
      populateVoiceSelect(maleEl, voices, (maleEl && maleEl.value) || '');
      populateVoiceSelect(femaleEl, voices, (femaleEl && femaleEl.value) || '');
    }
  }

  function detectKeygateMode(data) {
    if (!data || typeof data !== 'object') return false;
    if (data.keygate_managed === true) return true;
    if (data.providers && typeof data.providers === 'object' && data.providers.keygate_managed === true) return true;
    const creds = data.provider_credentials;
    if (creds && typeof creds === 'object') {
      if (creds.keygate_managed === true) return true;
      for (const prov of PROVIDERS) {
        const entry = creds[prov];
        if (entry && typeof entry === 'object' && (
          entry.keygate_managed === true ||
          entry.source === 'keygate' ||
          entry.source === 'llm-keygate'
        )) {
          return true;
        }
      }
    }
    return false;
  }

  function renderStorage(data) {
    const badgeEl = el('storage-stats-badge');
    const detailEl = el('storage-stats-detail');
    const classesEl = el('storage-bytes-by-class');

    if (data && data.storage_status === 'unavailable') {
      if (badgeEl) badgeEl.textContent = 'Unavailable';
      if (detailEl) detailEl.textContent = 'Storage statistics are currently unavailable.';
      if (classesEl) classesEl.textContent = '';
      return;
    }

    const storage = data && data.storage && typeof data.storage === 'object' ? data.storage : null;
    if (!storage) {
      if (badgeEl) badgeEl.textContent = 'Unavailable';
      if (detailEl) detailEl.textContent = 'No storage usage metrics recorded.';
      if (classesEl) classesEl.textContent = '';
      return;
    }

    const mb = typeof storage.disk_usage_mb === 'number' ? storage.disk_usage_mb : 0;
    if (badgeEl) badgeEl.textContent = mb + ' MB';
    const epCount = storage.total_episodes != null ? storage.total_episodes : 0;
    const audioCount = storage.total_audio != null ? storage.total_audio : 0;
    const limit = storage.max_episodes_retained != null
      ? storage.max_episodes_retained
      : (currentConfig && currentConfig.max_episodes_retained);
    if (detailEl) {
      detailEl.textContent = epCount + ' episodes · ' + audioCount + ' audio files' +
        (limit != null ? ' · Retention limit: ' + limit : '');
    }

    if (classesEl) {
      const byClass = storage.bytes_by_class && typeof storage.bytes_by_class === 'object'
        ? storage.bytes_by_class
        : null;
      if (!byClass) {
        classesEl.textContent = '';
      } else {
        const parts = STORAGE_CLASSES.map((cls) => cls + ': ' + (byClass[cls] != null ? byClass[cls] : 0) + ' B');
        classesEl.textContent = 'Bytes by class — ' + parts.join(' | ');
      }
    }
  }

  function renderModelRegistry(data) {
    const selectEl = el('setting-model');
    const regEl = el('settings-model-registry');
    const statusLabelEl = el('setting-model-status-label');
    const selectedStatus = (data && data.selected_model_status) || 'disabled';
    const registry = data && Array.isArray(data.model_registry) ? data.model_registry : [];
    const homelabEnabled = Boolean(data && data.homelab_chat_enabled === true);
    homelabChatEnabled = homelabEnabled;

    if (statusLabelEl) {
      statusLabelEl.textContent = homelabEnabled
        ? 'Active (homelab opt-in)'
        : 'Provider calls disabled pending approval';
    }

    if (selectEl) {
      if (homelabEnabled && data.homelab_chat_models && typeof data.homelab_chat_models === 'object') {
        const curProvider = (currentConfig && currentConfig.chat_provider) || 'gemini';
        const curModel = (currentConfig && currentConfig.chat_model) || 'gemini-3.6-flash';
        const desiredVal = curProvider + '::' + curModel;
        selectEl.disabled = false;
        if (typeof selectEl.replaceChildren === 'function') selectEl.replaceChildren();
        Object.keys(data.homelab_chat_models).forEach((prov) => {
          const models = Array.isArray(data.homelab_chat_models[prov]) ? data.homelab_chat_models[prov] : [];
          models.forEach((m) => {
            if (!global.document || typeof global.document.createElement !== 'function') return;
            const opt = global.document.createElement('option');
            opt.value = prov + '::' + m;
            opt.textContent = prov + ' / ' + m;
            if (opt.value === desiredVal) opt.selected = true;
            selectEl.appendChild(opt);
          });
        });
        selectEl.value = desiredVal;
      } else {
        const primary = registry[0];
        const modelName = (primary && primary.model) || (currentConfig && currentConfig.chat_model) || 'gemini-3.6-flash';
        selectEl.disabled = true;
        if (selectEl.options && selectEl.options[0]) {
          selectEl.options[0].value = modelName;
          selectEl.options[0].textContent = modelName + ' (' + selectedStatus + ')';
        } else {
          selectEl.value = modelName;
        }
      }
    }

    if (!regEl) return;
    if (!registry.length) {
      regEl.textContent = 'Model registry unavailable (selected status: ' + selectedStatus + ').';
      return;
    }

    const lines = registry.map((entry) => {
      const b = entry.budget && typeof entry.budget === 'object' ? entry.budget : {};
      const budgetText = 'bounds: ' +
        (b.max_calls != null ? b.max_calls + ' call' : '1 call') + ', ' +
        (b.max_input_tokens != null ? b.max_input_tokens + ' in' : '20000 in') + ', ' +
        (b.max_output_and_thinking_tokens != null ? b.max_output_and_thinking_tokens + ' out+thinking' : '2048 out+thinking') + ', ' +
        (b.max_usd != null ? 'US$' + b.max_usd : 'US$0.05');
      return (entry.provider || 'gemini') + '/' + (entry.model || 'gemini-3.6-flash') +
        ' · status=' + (entry.status || selectedStatus) +
        ' · approval=' + (entry.approval_status || 'pending') +
        (entry.reason ? ' (' + entry.reason + ')' : '') +
        ' · ' + budgetText +
        (entry.evaluation_reference ? ' · ref: ' + entry.evaluation_reference : '');
    });
    regEl.textContent = lines.join(' | ');
  }

  function renderScheduleAndTimezone(data) {
    const cfg = (data && data.config) || {};
    const appStatus = (data && data.application_status) || {};
    const zone = cfg.timezone_id || '';
    const cron = cfg.cron_schedule || '';
    const scheduleState = appStatus.schedule || 'committed_pending_scheduler_observation';

    const statusEl = el('settings-effective-schedule-status');
    if (statusEl) {
      statusEl.textContent = zone
        ? 'Effective timezone: ' + zone + ' · Cron: ' + (cron || 'unset') + ' · Schedule state: ' + scheduleState
        : 'Schedule and timezone are not initialized.';
    }

    const epEffectiveEl = el('ep-effective-timezone');
    if (epEffectiveEl) {
      epEffectiveEl.textContent = zone ? ('Current Settings zone: ' + zone) : '';
    }
  }

  function renderProviderCredentials(creds, fullData) {
    providerCredentials = creds && typeof creds === 'object' ? { ...creds } : {};
    keygateManaged = detectKeygateMode(fullData || { provider_credentials: providerCredentials });

    show('keygate-managed-card', keygateManaged);
    show('legacy-provider-keys-container', !keygateManaged);
    setText(
      'providers-mode-caption',
      keygateManaged ? 'Zero-secret host daemon' : 'Encrypted server-side; never read back'
    );

    PROVIDERS.forEach((provider) => {
      const info = providerCredentials[provider];
      const statusEl = el('provider-' + provider + '-status');
      if (!statusEl) return;
      if (!info || typeof info !== 'object') {
        statusEl.textContent = 'unconfigured (missing)';
        statusEl.className = 'font-mono text-[10px] text-[var(--status-err)]';
        return;
      }
      const status = info.status || 'missing';
      const parts = [info.source || 'unconfigured', status];
      if (info.credential_revision) parts.push(info.credential_revision);
      if (info.key_version) parts.push('key:' + info.key_version);
      if (info.reason) parts.push('(' + info.reason + ')');
      statusEl.textContent = parts.join(' · ');
      const okStatus = status === 'present_unverified' || status === 'configured' || status === 'verified' || status === 'keygate_managed';
      statusEl.className = 'font-mono text-[10px] ' + (okStatus ? 'text-[var(--status-ok)]' : 'text-[var(--status-err)]');
    });
  }

  function applySettingsSnapshot(data) {
    currentRevision = Number.isInteger(data.revision) ? data.revision : 0;
    currentConfig = data.config && typeof data.config === 'object' ? { ...data.config } : null;
    initializationMode = null;

    show('setting-init-row', false);
    const initSelect = el('setting-initialization');
    if (initSelect) initSelect.value = '';

    if (currentConfig) {
      const retEl = el('setting-retention');
      if (retEl) retEl.value = currentConfig.max_episodes_retained != null ? String(currentConfig.max_episodes_retained) : '';
      const cronEl = el('setting-cron');
      if (cronEl) cronEl.value = currentConfig.cron_schedule || '';
      const tzEl = el('setting-timezone');
      if (tzEl) tzEl.value = currentConfig.timezone_id || '';
    }

    renderStudioVoices(data);
    renderStorage(data);
    renderModelRegistry(data);
    renderScheduleAndTimezone(data);
    renderProviderCredentials(data.provider_credentials, data);

    const lifecycleEl = el('settings-lifecycle-status');
    if (lifecycleEl) {
      const appStatus = data.application_status || {};
      lifecycleEl.textContent = appStatus.retention
        ? 'Retention status: ' + appStatus.retention
        : '';
    }
  }

  async function loadSettings() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return null;
    try {
      const res = await fetchApi('/api/settings', { suppressErrorBanner: true });
      const body = await readJsonSafe(res);
      if (res.ok && body && typeof body === 'object') {
        applySettingsSnapshot(body);
        setText('settings-status-msg', '');
        return body;
      }

      if (res.status === 409 && body && body.detail && typeof body.detail === 'object') {
        const detail = body.detail;
        const kind = detail.initialization || 'blocked';
        initializationMode = kind;
        currentRevision = 0;
        currentConfig = null;
        show('setting-init-row', kind === 'fresh' || kind === 'migrate');

        const initSelect = el('setting-initialization');
        if (initSelect) initSelect.value = '';
        const cronEl = el('setting-cron');
        if (cronEl) cronEl.value = '';
        const retEl = el('setting-retention');
        const tzEl = el('setting-timezone');

        if (kind === 'fresh' && detail.fresh_defaults) {
          if (retEl) {
            retEl.value = detail.fresh_defaults.max_episodes_retained != null
              ? String(detail.fresh_defaults.max_episodes_retained)
              : '';
          }
          if (tzEl) tzEl.value = detail.fresh_defaults.timezone_id || '';
        } else {
          if (retEl) retEl.value = '';
          if (tzEl) tzEl.value = '';
        }

        renderStudioVoices(null);
        renderStorage(null);
        renderModelRegistry({ selected_model_status: 'disabled', model_registry: [] });
        renderScheduleAndTimezone(null);
        renderProviderCredentials({}, null);
        setText('settings-status-msg', detail.message || 'Settings require explicit initialization or migration.');
        return null;
      }

      setText('settings-status-msg', formatApiError(body, res.status, 'Unable to load Settings.'));
      return null;
    } catch (e) {
      setText('settings-status-msg', 'Unable to reach Settings API.');
      return null;
    }
  }

  async function saveSettings() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return { ok: false };

    const retentionRaw = (el('setting-retention') && el('setting-retention').value || '').trim();
    const cronRaw = (el('setting-cron') && el('setting-cron').value || '').trim();
    const tzRaw = (el('setting-timezone') && el('setting-timezone').value || '').trim();
    const maleVoiceRaw = (el('setting-voice-male') && el('setting-voice-male').value || '').trim();
    const femaleVoiceRaw = (el('setting-voice-female') && el('setting-voice-female').value || '').trim();
    const initSelect = el('setting-initialization');
    const selectedInit = initSelect ? String(initSelect.value || '').trim() : '';

    let initToSend = null;
    if (initializationMode === 'fresh' || initializationMode === 'migrate') {
      if (!selectedInit) {
        setText('settings-status-msg', 'Select an initialization mode (new installation or retained migration) before saving.');
        return { ok: false, reason: 'initialization_required' };
      }
      initToSend = selectedInit;
    } else if (initializationMode === 'blocked') {
      setText('settings-status-msg', 'Settings cannot be saved while stored Settings integrity is blocked.');
      return { ok: false, reason: 'blocked' };
    }

    const retentionVal = Number(retentionRaw);
    if (!retentionRaw || !Number.isInteger(retentionVal) || retentionVal < 1) {
      setText('settings-status-msg', 'Choose a valid positive integer retention limit.');
      return { ok: false, reason: 'invalid_retention' };
    }
    if (!cronRaw || cronRaw.split(/\s+/).length !== 5) {
      setText('settings-status-msg', 'Enter a valid five-field cron schedule (e.g. 0 7 * * *).');
      return { ok: false, reason: 'invalid_cron' };
    }
    if (!tzRaw) {
      setText('settings-status-msg', 'Enter a valid IANA business timezone (e.g. Asia/Singapore).');
      return { ok: false, reason: 'invalid_timezone' };
    }

    const baseConfig = currentConfig ? { ...currentConfig } : {
      chat_provider: 'gemini',
      chat_model: 'gemini-3.6-flash',
    };
    baseConfig.max_episodes_retained = retentionVal;
    baseConfig.cron_schedule = cronRaw;
    baseConfig.timezone_id = tzRaw;
    if (studioVoicesSupported || maleVoiceRaw || femaleVoiceRaw) {
      baseConfig.voice_male = maleVoiceRaw || baseConfig.voice_male || 'Puck';
      baseConfig.voice_female = femaleVoiceRaw || baseConfig.voice_female || 'Kore';
    }
    if (homelabChatEnabled) {
      const modelSelect = el('setting-model');
      const rawVal = modelSelect && typeof modelSelect.value === 'string' ? modelSelect.value : '';
      const sepIdx = rawVal.indexOf('::');
      if (sepIdx > 0) {
        baseConfig.chat_provider = rawVal.slice(0, sepIdx);
        baseConfig.chat_model = rawVal.slice(sepIdx + 2);
      }
    }
    if (!baseConfig.chat_provider) baseConfig.chat_provider = 'gemini';
    if (!baseConfig.chat_model) baseConfig.chat_model = 'gemini-3.6-flash';

    const payload = {
      config: baseConfig,
      expected_revision: initToSend ? 0 : currentRevision,
    };
    if (initToSend) payload.initialization = initToSend;

    setText('settings-status-msg', 'Saving Settings...');
    try {
      let res = await fetchApi('/api/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        suppressErrorBanner: true,
      });
      if (res && res.status === 405) {
        res = await fetchApi('/api/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          suppressErrorBanner: true,
        });
      }
      const body = await readJsonSafe(res);
      if (!res.ok) {
        if (res.status === 409) {
          const detailMsg = formatApiError(body, res.status, 'stale Settings revision');
          setText('settings-status-msg', 'Settings conflict (' + detailMsg + '). Entered values preserved; reload Settings to refresh revision.');
        } else {
          setText('settings-status-msg', formatApiError(body, res.status, 'Failed to save Settings.'));
        }
        return { ok: false, status: res.status };
      }

      applySettingsSnapshot(body);
      setText(
        'settings-status-msg',
        'Settings saved (revision ' + body.revision + '). Retention applies at the next approved cleanup; schedule applies to future triggers.'
      );
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-status-msg', 'Failed to reach Settings API; entered values preserved.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function providerPost(url, payload) {
    const tp = global.TechPulse || {};
    const fetchApi = apiFetchFn();
    const headers = {
      'Content-Type': 'application/json',
      Accept: 'application/json',
    };
    const csrf = getCsrfToken();
    if (csrf) headers['X-CSRF-Token'] = csrf;

    let res;
    if (typeof fetchApi === 'function') {
      res = await fetchApi(url, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload || {}),
        credentials: 'same-origin',
        skipKeyPrompt: true,
        suppressErrorBanner: true,
      });
    } else if (typeof global.fetch === 'function') {
      res = await global.fetch(url, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload || {}),
        credentials: 'same-origin',
      });
    } else {
      throw new Error('fetch is unavailable');
    }

    if (res && res.status === 401 && tp.auth && typeof tp.auth.handleUnauthorized === 'function') {
      tp.auth.handleUnauthorized(url, res);
    }
    return res;
  }

  function surfaceProviderTransportWarning(body) {
    if (!body || typeof body.transport_warning !== 'string' || !body.transport_warning.trim()) return;
    setText('transport-warning-banner', body.transport_warning.trim());
    show('transport-warning-banner', true);
    setText('auth-transport-warning', body.transport_warning.trim());
    show('auth-transport-warning', true);
  }

  async function saveProviderKey(provider) {
    const input = el('provider-' + provider + '-key-input');
    const rawKey = input ? String(input.value || '').trim() : '';
    if (!rawKey) {
      setText('settings-providers-msg', 'Enter a ' + provider + ' API key before saving.');
      return { ok: false, reason: 'empty_api_key' };
    }
    const expectedRevision = parseProviderRevision(providerCredentials[provider]);
    try {
      const res = await providerPost('/auth/providers/' + encodeURIComponent(provider) + '/managed', {
        api_key: rawKey,
        expected_revision: expectedRevision,
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-providers-msg', formatApiError(body, res.status, 'Provider key save failed.'));
        return { ok: false, status: res.status };
      }
      if (input) input.value = '';
      if (body && body.provider_credentials) {
        renderProviderCredentials(body.provider_credentials, body);
      } else if (body && body.credential) {
        renderProviderCredentials({ ...providerCredentials, [provider]: body.credential }, body);
      }
      surfaceProviderTransportWarning(body);
      const cred = (body && body.credential) || providerCredentials[provider] || {};
      setText(
        'settings-providers-msg',
        provider + ' managed key committed (' + (cred.credential_revision || cred.status || 'configured') + ').'
      );
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-providers-msg', 'Provider key save request failed; entered value preserved.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function useEnvironmentProviderKey(provider) {
    const expectedRevision = parseProviderRevision(providerCredentials[provider]);
    try {
      const res = await providerPost('/auth/providers/' + encodeURIComponent(provider) + '/environment', {
        expected_revision: expectedRevision,
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-providers-msg', formatApiError(body, res.status, 'Environment provider switch failed.'));
        return { ok: false, status: res.status };
      }
      if (body && body.provider_credentials) {
        renderProviderCredentials(body.provider_credentials, body);
      } else if (body && body.credential) {
        renderProviderCredentials({ ...providerCredentials, [provider]: body.credential }, body);
      }
      surfaceProviderTransportWarning(body);
      const cred = (body && body.credential) || providerCredentials[provider] || {};
      setText(
        'settings-providers-msg',
        provider + ' switched to environment source (' + (cred.status || 'present_unverified') + ').'
      );
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-providers-msg', 'Environment provider switch request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function testProviderConnection(provider) {
    setText('settings-providers-msg', 'Testing ' + provider + ' connection...');
    try {
      const res = await providerPost('/auth/providers/' + encodeURIComponent(provider) + '/test', {});
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-providers-msg', formatApiError(body, res.status, 'Connection test failed.'));
        return { ok: false, status: res.status };
      }
      const ok = Boolean(body && body.ok === true);
      const msg = (body && body.message) || (ok ? (provider + ' API key verified.') : (provider + ' connection test failed.'));
      setText('settings-providers-msg', msg);
      const statusEl = el('provider-' + provider + '-status');
      if (statusEl && ok) {
        statusEl.className = 'font-mono text-[10px] text-[var(--status-ok)]';
      }
      return { ok, data: body };
    } catch (e) {
      setText('settings-providers-msg', 'Provider connection test request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function disableProviderKey(provider) {
    const expectedRevision = parseProviderRevision(providerCredentials[provider]);
    const input = el('provider-' + provider + '-key-input');
    try {
      const res = await providerPost('/auth/providers/' + encodeURIComponent(provider) + '/disable', {
        expected_revision: expectedRevision,
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-providers-msg', formatApiError(body, res.status, 'Provider disable failed.'));
        return { ok: false, status: res.status };
      }
      if (input) input.value = '';
      if (body && body.provider_credentials) {
        renderProviderCredentials(body.provider_credentials, body);
      } else if (body && body.credential) {
        renderProviderCredentials({ ...providerCredentials, [provider]: body.credential }, body);
      }
      surfaceProviderTransportWarning(body);
      setText('settings-providers-msg', provider + ' credential disabled (silent environment fallback blocked).');
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-providers-msg', 'Provider disable request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function rotateProviderEncryptionKey() {
    const versionInput = el('provider-rotate-key-version');
    const newVersion = versionInput ? String(versionInput.value || '').trim() : '';
    try {
      const res = await providerPost('/auth/providers/rotate-key', {
        new_key_version: newVersion || null,
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-providers-msg', formatApiError(body, res.status, 'Provider protection key rotation failed.'));
        return { ok: false, status: res.status };
      }
      if (versionInput) versionInput.value = '';
      if (body && body.provider_credentials) {
        renderProviderCredentials(body.provider_credentials, body);
      }
      surfaceProviderTransportWarning(body);
      const count = Array.isArray(body && body.rotated_providers) ? body.rotated_providers.length : 0;
      setText(
        'settings-providers-msg',
        'Provider protection key rotated (' + count + ' managed provider(s)' +
        (body && body.key_version ? ', key_version: ' + body.key_version : '') + ').'
      );
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-providers-msg', 'Provider protection key rotation request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  async function runStorageCleanup() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return { ok: false };
    const btn = el('btn-purge-storage');
    if (btn) btn.disabled = true;

    try {
      const res = await fetchApi('/api/settings/cleanup', {
        method: 'POST',
        suppressErrorBanner: true,
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-status-msg', formatApiError(body, res.status, 'Retention cleanup failed.'));
        return { ok: false, status: res.status };
      }

      if (body && body.storage) renderStorage(body);
      const cleanup = (body && body.cleanup) || {};
      const status = (body && body.status) || cleanup.status || 'unknown';
      const removed = cleanup.purged_episodes != null ? cleanup.purged_episodes : (cleanup.removed || 0);
      const blockedLegacy = cleanup.blocked_legacy || 0;
      const blocked = cleanup.blocked || 0;
      const pending = cleanup.pending || 0;

      if (status === 'pending' || pending > 0) {
        setText(
          'settings-status-msg',
          'Retention pending reconciliation (' + pending + ' pending audit, ' + blockedLegacy + ' legacy blocked). No additional unlink permitted.'
        );
      } else if (status === 'blocked' || status === 'blocked_unknown_ownership' || status === 'blocked_unknown_store' || blockedLegacy > 0 || blocked > 0) {
        setText(
          'settings-status-msg',
          'Retention blocked (' + status + '): ' + blockedLegacy + ' legacy files untouched, ' + blocked + ' blocked.'
        );
      } else if (status === 'no_managed_store') {
        setText('settings-status-msg', 'No managed episode store present; nothing removed.');
      } else if (removed > 0) {
        setText('settings-status-msg', 'Retention completed: removed ' + removed + ' managed episode(s).');
      } else {
        setText('settings-status-msg', 'Retention completed: 0 excess managed episodes to remove.');
      }
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-status-msg', 'Retention cleanup request failed.');
      return { ok: false, reason: 'network_error' };
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function resetPipelineState() {
    const fetchApi = apiFetchFn();
    if (typeof fetchApi !== 'function') return { ok: false };
    try {
      const res = await fetchApi('/api/refresh/reset', {
        method: 'POST',
        suppressErrorBanner: true,
      });
      const body = await readJsonSafe(res);
      if (!res.ok) {
        setText('settings-status-msg', formatApiError(body, res.status, 'Ingestion reset blocked.'));
        return { ok: false, status: res.status };
      }
      setText('settings-status-msg', (body && body.message) || 'Pipeline state reset.');
      return { ok: true, data: body };
    } catch (e) {
      setText('settings-status-msg', 'Ingestion reset request failed.');
      return { ok: false, reason: 'network_error' };
    }
  }

  function openSettingsModal(opts = {}) {
    const tp = global.TechPulse || {};
    const modal = el('settings-modal');
    if (modal && tp.dialog && typeof tp.dialog.openModal === 'function') {
      tp.dialog.openModal(modal, {
        triggerEl: opts.triggerEl,
        initialFocusEl: opts.initialFocusEl,
        onClose: closeSettingsModal,
      });
    } else {
      show('settings-modal', true);
    }
    return loadSettings();
  }

  function closeSettingsModal() {
    const tp = global.TechPulse || {};
    const modal = el('settings-modal');
    if (modal && tp.dialog && typeof tp.dialog.closeModal === 'function') {
      tp.dialog.closeModal(modal);
    } else {
      show('settings-modal', false);
    }
    PROVIDERS.forEach((provider) => {
      const input = el('provider-' + provider + '-key-input');
      if (input) input.value = '';
    });
  }

  function bindHandlers() {
    if (handlersBound || !global.document) return;
    handlersBound = true;

    PROVIDERS.forEach((provider) => {
      const saveBtn = el('provider-' + provider + '-save-btn');
      if (saveBtn && typeof saveBtn.addEventListener === 'function') {
        saveBtn.addEventListener('click', () => saveProviderKey(provider));
      }
      const envBtn = el('provider-' + provider + '-env-btn');
      if (envBtn && typeof envBtn.addEventListener === 'function') {
        envBtn.addEventListener('click', () => useEnvironmentProviderKey(provider));
      }
      const testBtn = el('provider-' + provider + '-test-btn');
      if (testBtn && typeof testBtn.addEventListener === 'function') {
        testBtn.addEventListener('click', () => testProviderConnection(provider));
      }
      const disableBtn = el('provider-' + provider + '-disable-btn');
      if (disableBtn && typeof disableBtn.addEventListener === 'function') {
        disableBtn.addEventListener('click', () => disableProviderKey(provider));
      }
      const kgTestBtn = el('keygate-' + provider + '-test-btn');
      if (kgTestBtn && typeof kgTestBtn.addEventListener === 'function') {
        kgTestBtn.addEventListener('click', () => testProviderConnection(provider));
      }
    });

    const rotateBtn = el('provider-rotate-key-btn');
    if (rotateBtn && typeof rotateBtn.addEventListener === 'function') {
      rotateBtn.addEventListener('click', rotateProviderEncryptionKey);
    }

    const tp = global.TechPulse || {};
    if (typeof global.document.addEventListener === 'function' &&
        !(tp.dialog && typeof tp.dialog.openModal === 'function')) {
      global.document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
          const modal = el('settings-modal');
          if (modal && modal.classList && !modal.classList.contains('hidden')) {
            closeSettingsModal();
          }
        }
      });
    }
  }

  function initSettings() {
    bindHandlers();
    return loadSettings();
  }

  const TechPulse = global.TechPulse || {};
  TechPulse.settings = {
    DEFAULT_STUDIO_VOICES,
    initSettings,
    openSettingsModal,
    closeSettingsModal,
    loadSettings,
    saveSettings,
    runStorageCleanup,
    resetPipelineState,
    saveProviderKey,
    useEnvironmentProviderKey,
    testProviderConnection,
    disableProviderKey,
    rotateProviderEncryptionKey,
    isKeygateManaged: () => keygateManaged,
    getState: () => ({
      revision: currentRevision,
      config: currentConfig,
      initializationMode,
      providerCredentials,
      keygateManaged,
    }),
  };
  TechPulse.modules = { ...(TechPulse.modules || {}), settings: true };
  global.TechPulse = TechPulse;

  global.openSettingsModal = openSettingsModal;
  global.closeSettingsModal = closeSettingsModal;
  global.loadSettings = loadSettings;
  global.saveSettings = saveSettings;
  global.runStorageCleanup = runStorageCleanup;
  global.resetPipelineState = resetPipelineState;
})(typeof globalThis !== 'undefined' ? globalThis : window);
