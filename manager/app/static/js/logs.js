// The container log page: follow the SSE stream into the pane.
(function () {
  'use strict';
  const pane = document.getElementById('log');
  if (!pane) return;
  const state = document.getElementById('log-state');
  const reconnect = document.getElementById('log-reconnect');
  const log = createLogPane(pane, document.getElementById('follow'));
  const source = new EventSource(pane.dataset.stream);
  let closedOnPurpose = false;

  function setState(text, cls) {
    state.textContent = text;
    state.className = 'pill ' + (cls || '');
  }

  source.onopen = function () { setState('live', 'pill-running'); };
  source.addEventListener('line', function (event) { log.append(event.data); });

  // The container stopped: there is nothing more to follow.
  source.addEventListener('end', function () {
    closedOnPurpose = true;
    source.close();
    log.append('');
    log.append('[log ended — reload to follow again]');
    setState('ended');
    reconnect.hidden = false;
  });

  source.onerror = function () {
    // Never auto-reconnect: it would replay the tail on top of itself.
    source.close();
    if (closedOnPurpose) return;
    log.append('');
    log.append('[stream closed — reload to reconnect]');
    setState('disconnected', 'pill-failed');
    reconnect.hidden = false;
  };
})();
