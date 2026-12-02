(function () {
  'use strict';

  if (!window.TenantLive || !window.WebSocket) return;
  var match = window.location.pathname.match(/^\/t\/([^/]+)\/(\d+)\/([A-Za-z0-9]{20})(?:\/|$)/);
  if (!match) return;

  var path = '/t/' + match[1] + '/' + match[2] + '/' + match[3] + '/ws/realtime/';
  var socket = null;
  var retryTimer = null;
  var retryDelay = 1000;
  var openedAt = 0;
  var intentionallyClosed = false;
  var acceptedResources = new Set([
    'members', 'groups', 'posts', 'properties', 'table-records',
    'slider-images', 'countdown-cards', 'signup-setting'
  ]);

  function connect() {
    if (document.hidden || socket || !window.TenantLive) return;
    intentionallyClosed = false;
    var scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    var current = new WebSocket(scheme + '//' + window.location.host + path);
    socket = current;
    current.onopen = function () { openedAt = Date.now(); };
    current.onmessage = function (event) {
      var message;
      try { message = JSON.parse(event.data); } catch (_error) { return; }
      if (message.type === 'heartbeat') {
        if (current.readyState === WebSocket.OPEN) current.send(JSON.stringify({ type: 'heartbeat' }));
        return;
      }
      if (message.type === 'changed' && acceptedResources.has(message.resource)) {
        window.TenantLive.refreshNow(message.resource);
      }
    };
    current.onclose = function () {
      if (socket === current) socket = null;
      if (intentionallyClosed || document.hidden) return;
      if (openedAt && Date.now() - openedAt > 15000) retryDelay = 1000;
      openedAt = 0;
      if (retryTimer) clearTimeout(retryTimer);
      var delay = retryDelay;
      retryDelay = Math.min(30000, retryDelay * 2);
      retryTimer = setTimeout(function () {
        retryTimer = null;
        connect();
      }, delay);
    };
  }

  function closeWhileHidden() {
    intentionallyClosed = true;
    if (retryTimer) clearTimeout(retryTimer);
    retryTimer = null;
    if (socket) {
      var current = socket;
      socket = null;
      current.close(1000, 'page hidden');
    }
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) closeWhileHidden();
    else connect();
  });
  window.addEventListener('pagehide', closeWhileHidden);
  connect();
}());
