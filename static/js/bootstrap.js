/**
 * Asset Error Bootstrap (loaded before critical.css, styles.css, and api.js)
 * Uses capture-phase error listening so zero inline script or onerror handlers are needed under strict CSP.
 */
(function () {
  var queue = [];
  function activateBanner(kind, name) {
    var doc = document;
    var banner = doc.getElementById('asset-error-banner');
    if (!banner) return false;
    banner.textContent = kind === 'css'
      ? 'Local stylesheet failed to load; showing critical fallback layout. Content remains readable.'
      : 'Local interactive script failed to load (' + (name || 'module') + '); interactive features are unavailable.';
    banner.classList.remove('hidden');
    return true;
  }
  window.__tpAssetErrorQueue = queue;
  window.__tpAssetError = function (kind, name) {
    var item = { kind: String(kind || 'asset'), name: String(name || '') };
    queue.push(item);
    activateBanner(item.kind, item.name);
  };
  if (window.addEventListener) {
    window.addEventListener('error', function (event) {
      var target = event && event.target;
      if (!target || typeof target.getAttribute !== 'function') return;
      var tag = target.tagName ? String(target.tagName).toUpperCase() : '';
      var assetKind = target.getAttribute('data-tp-asset-kind');
      if (tag === 'LINK' && assetKind === 'css') {
        window.__tpAssetError('css', target.getAttribute('data-tp-asset-name') || target.getAttribute('href') || 'styles.css');
      } else if (tag === 'SCRIPT' && assetKind === 'js') {
        window.__tpAssetError('js', target.getAttribute('data-tp-asset-name') || target.getAttribute('src') || 'module');
      }
    }, true);
  }
  if (document.addEventListener) {
    document.addEventListener('DOMContentLoaded', function () {
      if (queue.length) {
        var last = queue[queue.length - 1];
        activateBanner(last.kind, last.name);
      }
    });
  }
})();
