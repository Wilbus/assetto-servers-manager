// The Steam page: follow the steamcmd job over SSE, and answer Steam Guard.
//
// The page never repaints itself while a job runs -- which is what keeps the log
// scroll position and a half-typed Guard code alive. Starting a job announces
// itself with a `steam-job-started` event, and the stream is simply reopened.
(function () {
  'use strict';
  const root = document.getElementById('steam-job');
  if (!root) return;

  const $ = (id) => document.getElementById(id);
  const title = $('job-title');
  const badge = $('job-badge');
  const idle = $('job-idle');
  const guard = $('guard-form');
  const guardMsg = $('guard-msg');
  const code = $('code');
  const logEl = $('joblog');
  const tools = $('log-tools');
  const cancelForm = $('cancel-form');
  const installs = Array.from(document.querySelectorAll('[data-install]'));
  const pane = createLogPane(logEl, $('follow'));
  let source = null;

  function setBadge(text, cls) {
    badge.hidden = !text;
    badge.textContent = text;
    badge.className = 'pill ' + cls;
  }

  // exit_code is null when the job never got as far as running steamcmd.
  function showExit(exitCode) {
    setBadge(exitCode === 0 ? 'done' : exitCode === null ? 'failed' : 'exit ' + exitCode,
             exitCode === 0 ? 'pill-running' : 'pill-failed');
  }

  function setRunning(running) {
    cancelForm.hidden = !running;
    installs.forEach(function (button) {
      button.disabled = running || button.hasAttribute('data-locked');
    });
  }

  function showGuard() {
    guard.hidden = false;
    code.focus();
  }

  function hideGuard() {
    guard.hidden = true;
    code.value = '';
    guardMsg.textContent = '';
  }

  function connect() {
    if (source) source.close();
    const stream = new EventSource(root.dataset.stream);
    source = stream;
    // Once the stream ends on purpose, a racing server-side close must not
    // print the reconnect hint under a finished or absent job.
    let closedOnPurpose = false;

    function closeStream() {
      closedOnPurpose = true;
      stream.close();
      pane.flush();
    }

    stream.addEventListener('status', function (event) {
      const status = JSON.parse(event.data);
      if (status.title) title.textContent = status.title;
      const isIdle = status.state === 'idle';
      idle.hidden = !isIdle;
      logEl.hidden = tools.hidden = isIdle;
      setRunning(status.state === 'running');
      if (status.state === 'running') {
        setBadge('running', 'pill-running');
        if (status.needs_guard) showGuard();
      } else if (status.state === 'finished') {
        // Keep listening: the replayed log follows this frame, then 'done'
        // closes the stream. Closing here would drop the replay.
        showExit(status.exit_code);
      } else {
        setBadge('', '');
        closeStream();
      }
    });

    stream.addEventListener('line', function (event) { pane.append(event.data); });
    stream.addEventListener('guard', showGuard);
    stream.addEventListener('guard-accepted', hideGuard);

    stream.addEventListener('done', function (event) {
      showExit(event.data === 'None' ? null : Number(event.data));
      setRunning(false);
      hideGuard();
      closeStream();
    });

    stream.onerror = function () {
      // A dropped stream would otherwise reconnect and replay the whole log.
      stream.close();
      if (closedOnPurpose || stream !== source) return;
      pane.append('');
      pane.append('[stream closed — reload to reconnect]');
    };
  }

  document.addEventListener('steam-job-started', function () {
    pane.clear();
    hideGuard();
    connect();
  });

  // Surface Guard errors (bad/expired code) without disturbing the input.
  $('guard').addEventListener('htmx:responseError', function (event) {
    guardMsg.textContent = event.detail.xhr.responseText ||
      'The manager refused that code.';
  });

  connect();
})();
