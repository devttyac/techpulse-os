/**
 * TechPulse OS — Strict-CSP DOM Event Bindings
 * Replaces all inline onclick/onchange/onsubmit attributes in static/index.html.
 */
(function (global) {
  'use strict';

  var ACTIONS_WITH_EVENT = new Set(['seekAudio', 'prevFlashcard', 'nextFlashcard']);
  var ALLOWED_ACTIONS = new Set([
    'openAuthModal',
    'openSettingsModal',
    'togglePlay',
    'seekAudio',
    'exportEpisodeZip',
    'retryEpisodeZipExport',
    'triggerManualRun',
    'cancelManualRun',
    'prevFlashcard',
    'nextFlashcard',
    'flipFlashcard',
    'clearChat',
    'toggleChatMic',
    'closePassageModal',
    'closeAuthModal',
    'closeSettingsModal',
    'runStorageCleanup',
    'resetPipelineState',
    'saveSettings',
  ]);

  function bindUi() {
    var doc = global.document;
    if (!doc) return;

    doc.querySelectorAll('[data-theme-choice]').forEach(function (el) {
      el.addEventListener('click', function () {
        var theme = el.getAttribute('data-theme-choice');
        if (theme && typeof global.setTheme === 'function') global.setTheme(theme);
      });
    });

    doc.querySelectorAll('[data-playback-speed]').forEach(function (el) {
      el.addEventListener('click', function () {
        var speed = Number(el.getAttribute('data-playback-speed'));
        if (Number.isFinite(speed) && typeof global.setSpeed === 'function') global.setSpeed(speed);
      });
    });

    doc.querySelectorAll('[data-console-view]').forEach(function (el) {
      el.addEventListener('click', function () {
        var view = el.getAttribute('data-console-view');
        if (view && typeof global.switchConsoleView === 'function') global.switchConsoleView(view);
      });
    });

    doc.querySelectorAll('[data-domain-tab]').forEach(function (el) {
      el.addEventListener('click', function () {
        var domain = el.getAttribute('data-domain-tab');
        if (domain && typeof global.switchTab === 'function') global.switchTab(domain);
      });
    });

    doc.querySelectorAll('[data-tp-action]').forEach(function (el) {
      el.addEventListener('click', function (event) {
        var action = el.getAttribute('data-tp-action');
        if (!action || !ALLOWED_ACTIONS.has(action)) return;
        var fn = global[action];
        if (typeof fn !== 'function') return;
        if (ACTIONS_WITH_EVENT.has(action)) {
          fn(event);
        } else {
          fn();
        }
      });
    });

    var episodeSelect = doc.getElementById('episode-select');
    if (episodeSelect) {
      episodeSelect.addEventListener('change', function () {
        if (typeof global.changeEpisode === 'function') global.changeEpisode(episodeSelect.value);
      });
    }

    var chatForm = doc.getElementById('chat-form');
    if (chatForm) {
      chatForm.addEventListener('submit', function (event) {
        if (typeof global.handleChatSubmit === 'function') {
          return global.handleChatSubmit(event);
        }
        if (event && typeof event.preventDefault === 'function') event.preventDefault();
        return false;
      });
    }
  }

  if (global.document && global.document.readyState === 'loading') {
    global.document.addEventListener('DOMContentLoaded', bindUi);
  } else {
    bindUi();
  }
})(typeof globalThis !== 'undefined' ? globalThis : window);
