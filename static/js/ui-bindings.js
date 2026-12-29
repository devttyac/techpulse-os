/**
 * TechPulse OS — Strict-CSP DOM Event Bindings
 * Replaces all inline onclick/onchange/onsubmit attributes in static/index.html.
 * Uses a static null-prototype dispatch table (no dynamic global[name] lookup).
 */
(function (global) {
  'use strict';

  var ACTION_HANDLERS = Object.create(null);
  ACTION_HANDLERS.openAuthModal = function () {
    if (typeof global.openAuthModal === 'function') global.openAuthModal();
  };
  ACTION_HANDLERS.openSettingsModal = function () {
    if (typeof global.openSettingsModal === 'function') global.openSettingsModal();
  };
  ACTION_HANDLERS.toggleLeftDrawer = function () {
    if (typeof global.toggleLeftDrawer === 'function') global.toggleLeftDrawer();
  };
  ACTION_HANDLERS.toggleRightDrawer = function () {
    if (typeof global.toggleRightDrawer === 'function') global.toggleRightDrawer();
  };
  ACTION_HANDLERS.toggleProducerExpand = function () {
    if (typeof global.toggleProducerExpand === 'function') global.toggleProducerExpand();
  };
  ACTION_HANDLERS.closeMobileDrawers = function () {
    if (typeof global.closeMobileDrawers === 'function') global.closeMobileDrawers();
  };
  ACTION_HANDLERS.toggleProvenanceDrawer = function () {
    if (typeof global.toggleProvenanceDrawer === 'function') global.toggleProvenanceDrawer();
  };
  ACTION_HANDLERS.closeProvenanceDrawer = function () {
    if (typeof global.closeProvenanceDrawer === 'function') global.closeProvenanceDrawer();
  };
  ACTION_HANDLERS.togglePlay = function () {
    if (typeof global.togglePlay === 'function') global.togglePlay();
  };
  ACTION_HANDLERS.openReadingView = function () {
    if (typeof global.switchConsoleView === 'function') global.switchConsoleView('domains');
  };
  ACTION_HANDLERS.seekAudio = function (event) {
    if (typeof global.seekAudio === 'function') global.seekAudio(event);
  };
  ACTION_HANDLERS.stepNextChapter = function () {
    if (typeof global.stepNextChapter === 'function') global.stepNextChapter();
  };
  ACTION_HANDLERS.regenerateEpisodeAudio = function () {
    if (typeof global.regenerateEpisodeAudio === 'function') global.regenerateEpisodeAudio();
  };
  ACTION_HANDLERS.purgeDemoEpisodes = function () {
    if (typeof global.purgeDemoEpisodes === 'function') global.purgeDemoEpisodes();
  };
  ACTION_HANDLERS.exportEpisodeZip = function () {
    if (typeof global.exportEpisodeZip === 'function') global.exportEpisodeZip();
  };
  ACTION_HANDLERS.retryEpisodeZipExport = function () {
    if (typeof global.retryEpisodeZipExport === 'function') global.retryEpisodeZipExport();
  };
  ACTION_HANDLERS.triggerManualRun = function () {
    if (typeof global.triggerManualRun === 'function') global.triggerManualRun();
  };
  ACTION_HANDLERS.cancelManualRun = function () {
    if (typeof global.cancelManualRun === 'function') global.cancelManualRun();
  };
  ACTION_HANDLERS.prevFlashcard = function (event) {
    if (typeof global.prevFlashcard === 'function') global.prevFlashcard(event);
  };
  ACTION_HANDLERS.nextFlashcard = function (event) {
    if (typeof global.nextFlashcard === 'function') global.nextFlashcard(event);
  };
  ACTION_HANDLERS.flipFlashcard = function () {
    if (typeof global.flipFlashcard === 'function') global.flipFlashcard();
  };
  ACTION_HANDLERS.clearChat = function () {
    if (typeof global.clearChat === 'function') global.clearChat();
  };
  ACTION_HANDLERS.toggleChatMic = function () {
    if (typeof global.toggleChatMic === 'function') global.toggleChatMic();
  };
  ACTION_HANDLERS.closePassageModal = function () {
    if (typeof global.closePassageModal === 'function') global.closePassageModal();
  };
  ACTION_HANDLERS.closeAuthModal = function () {
    if (typeof global.closeAuthModal === 'function') global.closeAuthModal();
  };
  ACTION_HANDLERS.closeSettingsModal = function () {
    if (typeof global.closeSettingsModal === 'function') global.closeSettingsModal();
  };
  ACTION_HANDLERS.runStorageCleanup = function () {
    if (typeof global.runStorageCleanup === 'function') global.runStorageCleanup();
  };
  ACTION_HANDLERS.resetPipelineState = function () {
    if (typeof global.resetPipelineState === 'function') global.resetPipelineState();
  };
  ACTION_HANDLERS.saveSettings = function () {
    if (typeof global.saveSettings === 'function') global.saveSettings();
  };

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
        if (!action || !Object.prototype.hasOwnProperty.call(ACTION_HANDLERS, action)) return;
        ACTION_HANDLERS[action](event);
      });
    });

    var episodeSelect = doc.getElementById('episode-select');
    if (episodeSelect) {
      episodeSelect.addEventListener('change', function () {
        if (typeof global.changeEpisode === 'function') global.changeEpisode(episodeSelect.value);
      });
    }
  }

  if (global.document && global.document.readyState === 'loading') {
    global.document.addEventListener('DOMContentLoaded', bindUi);
  } else {
    bindUi();
  }
})(typeof globalThis !== 'undefined' ? globalThis : window);
