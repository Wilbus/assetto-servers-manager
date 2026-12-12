// Word-wrap toggles for <pre class="log"> panes.
//
// A checkbox with data-wrap-target="<pane id>" starts in the wrapped state and
// the choice is remembered per pane, so unwrapping one busy log survives
// reloads and navigation.
document.addEventListener('DOMContentLoaded', function () {
  document.querySelectorAll('input[data-wrap-target]').forEach(function (box) {
    const pane = document.getElementById(box.dataset.wrapTarget);
    if (!pane) return;
    const key = 'log-wrap-' + box.dataset.wrapTarget;
    const stored = localStorage.getItem(key);
    if (stored !== null) box.checked = stored === 'on';

    function apply() {
      pane.classList.toggle('nowrap', !box.checked);
    }
    apply();
    box.addEventListener('change', function () {
      localStorage.setItem(key, box.checked ? 'on' : 'off');
      apply();
    });
  });
});

// A <pre> that log lines are appended to.
//
// Lines are batched and written once per animation frame: replaying a
// 2000-line job one textContent update at a time re-lays out the page
// for every line and freezes the tab. The pane only follows new output
// while the follow box is ticked and the reader is already near the bottom,
// so scrolling up to read is not undone by the next line.
window.createLogPane = function (pane, followBox) {
  const MAX_CHARS = 400000;
  const KEEP_CHARS = 300000;
  let pending = [];
  let scheduled = false;

  function flush() {
    scheduled = false;
    if (!pending.length) return;
    const stick = followBox.checked &&
      pane.scrollHeight - pane.scrollTop - pane.clientHeight < 40;
    let text = pane.textContent + pending.join('\n') + '\n';
    pending = [];
    // Trim at a line break so a long run does not grow the DOM without bound.
    if (text.length > MAX_CHARS) {
      text = text.slice(-KEEP_CHARS);
      text = text.slice(text.indexOf('\n') + 1);
    }
    pane.textContent = text;
    if (stick) pane.scrollTop = pane.scrollHeight;
  }

  return {
    append: function (line) {
      pending.push(line);
      // Background tabs get no animation frames, so a long-open page would
      // queue lines without limit; write them out in bulk instead.
      if (pending.length >= 1000) {
        flush();
        return;
      }
      if (!scheduled) {
        scheduled = true;
        requestAnimationFrame(flush);
      }
    },
    flush: flush,
    clear: function () {
      pending = [];
      pane.textContent = '';
    },
  };
};
