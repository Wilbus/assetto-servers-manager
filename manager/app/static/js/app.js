// Page-wide behaviour: toasts, confirmation dialogs, request feedback and the
// small Alpine components the templates use. Loaded before Alpine so the
// components are registered by the time it starts.

(function () {
  'use strict';

  // -- toasts ---------------------------------------------------------------
  //
  // Server-rendered toasts (after a redirect or a plain form post) are already in
  // the region; HTMX responses announce theirs in an HX-Trigger `toast` event.
  // Both kinds are the same element, so they behave the same way.

  const LIFETIME = { success: 4500, info: 7000 };  // errors stay until closed

  function showToast(item) {
    const region = document.getElementById('toasts');
    const template = document.getElementById('toast-template');
    if (!region || !template) return;
    const node = template.content.firstElementChild.cloneNode(true);
    const kind = item.kind || 'success';
    node.classList.add('toast-' + kind);
    node.dataset.kind = kind;
    node.querySelector('.message').textContent = item.message;
    node.querySelector('use').setAttribute(
      'href', node.querySelector('use').getAttribute('href').replace(
        /#.*$/, '#' + (kind === 'error' ? 'alert' : kind === 'info' ? 'info' : 'check')));
    region.appendChild(node);  // Alpine initialises it as it lands
  }

  document.addEventListener('toast', function (event) {
    (event.detail.items || []).forEach(showToast);
  });

  // A request that failed without saying why: say something rather than nothing.
  document.addEventListener('htmx:responseError', function (event) {
    const xhr = event.detail.xhr;
    if (xhr.getResponseHeader('HX-Trigger')) return;  // it brought its own toast
    if (event.detail.elt.closest('[data-own-errors]')) return;
    showToast({ kind: 'error',
                message: xhr.responseText || 'Request failed (' + xhr.status + ').' });
  });
  document.addEventListener('htmx:sendError', function () {
    showToast({ kind: 'error', message: 'Could not reach the manager.' });
  });

  // -- confirmation ---------------------------------------------------------
  //
  // hx-confirm opens a styled dialog instead of window.confirm. The question is
  // plain attribute text, so a name with a quote in it cannot break it.

  document.addEventListener('htmx:confirm', function (event) {
    const question = event.detail.question;
    const dialog = document.getElementById('confirm-dialog');
    if (!question || !dialog) return;
    event.preventDefault();

    const elt = event.detail.elt;
    const ok = dialog.querySelector('[data-confirm-ok]');
    dialog.querySelector('[data-confirm-title]').textContent =
      elt.dataset.confirmTitle || 'Are you sure?';
    dialog.querySelector('[data-confirm-text]').textContent = question;
    ok.textContent = elt.dataset.confirmLabel || 'Confirm';
    dialog.returnValue = '';
    dialog.addEventListener('close', function onClose() {
      dialog.removeEventListener('close', onClose);
      if (dialog.returnValue === 'ok') event.detail.issueRequest(true);
    });
    dialog.showModal();
    ok.focus();
  });

  // -- players dialog -------------------------------------------------------
  //
  // A card's Players button swaps the list into the dialog; open it once the
  // list has landed. Closing it empties it, which also stops the list's polling:
  // HTMX does not poll an element that has left the page.

  const playersDialog = document.getElementById('players-dialog');
  if (playersDialog) {
    document.addEventListener('htmx:afterSwap', function (event) {
      if (event.detail.target.id === 'players-dialog-body' && !playersDialog.open) {
        playersDialog.showModal();
      }
    });
    playersDialog.addEventListener('close', function () {
      document.getElementById('players-dialog-body').replaceChildren();
    });
    // The dialog has no padding of its own, so a click landing on it directly
    // is a click on the backdrop.
    playersDialog.addEventListener('click', function (event) {
      if (event.target === playersDialog) playersDialog.close();
    });
  }

  // -- uploads --------------------------------------------------------------

  document.addEventListener('htmx:xhr:progress', function (event) {
    const bar = event.target.querySelector && event.target.querySelector('progress');
    if (!bar || !event.detail.lengthComputable) return;
    bar.hidden = false;
    bar.max = event.detail.total;
    bar.value = event.detail.loaded;
  });
  document.addEventListener('htmx:afterRequest', function (event) {
    const form = event.detail.elt;
    if (!(form instanceof HTMLFormElement) || !form.hasAttribute('data-reset-on-success')) return;
    const bar = form.querySelector('progress');
    if (bar) bar.hidden = true;
    if (event.detail.successful) form.reset();
  });

  // -- unsaved changes ------------------------------------------------------
  //
  // The edit form carries data-dirty while what is on screen is not saved. A save
  // replaces the whole form, so everything here reads the page as it is now: one
  // window listener, never one per form that could outlive it.

  const unsaved = () => !!document.querySelector('#edit-form[data-dirty]');

  window.addEventListener('beforeunload', function (event) {
    if (!unsaved()) return;
    event.preventDefault();
    event.returnValue = '';
  });

  // Start and Restart run the saved config, so hold them until there is nothing
  // unsaved. An observer rather than events: the status poll swaps in new buttons.
  function holdActions() {
    const hold = unsaved();
    document.querySelectorAll('#edit-page [data-needs-saved]').forEach(function (button) {
      button.disabled = hold;
      button.title = hold ? 'Save your changes first' : '';
    });
  }
  new MutationObserver(holdActions).observe(document.documentElement, {
    subtree: true, childList: true, attributes: true, attributeFilter: ['data-dirty'],
  });

  // -- Alpine components ----------------------------------------------------

  document.addEventListener('alpine:init', function () {
    const Alpine = window.Alpine;

    Alpine.data('toast', function () {
      return {
        open: true,
        init() {
          const life = LIFETIME[this.$el.dataset.kind];
          if (life) setTimeout(() => this.close(), life);
        },
        close() {
          this.open = false;
          setTimeout(() => this.$el.remove(), 200);
        },
      };
    });

    // The edit form: tracks whether what is on screen has been saved. A rejected
    // save comes back already unsaved.
    Alpine.data('dirtyForm', function (unsavedAlready) {
      return {
        dirty: unsavedAlready,
        mark() { this.dirty = true; },
      };
    });

    // The car table: filter, bulk select of what is visible, and a live count.
    Alpine.data('carTable', function () {
      return {
        query: '',
        selectedOnly: false,
        selected: 0,
        total: 0,
        rows: [],
        init() {
          this.rows = Array.from(this.$refs.body.rows);
          this.total = this.rows.length;
          this.count();
        },
        box(row) { return row.querySelector('input[name=cars]'); },
        count() {
          this.selected = this.rows.filter((row) => this.box(row).checked).length;
        },
        filter() {
          const q = this.query.toLowerCase().trim();
          this.rows.forEach((row) => {
            row.hidden = !((!q || row.dataset.name.includes(q)) &&
                           (!this.selectedOnly || this.box(row).checked));
          });
        },
        // Acts on what is currently shown: the useful behaviour when picking,
        // say, every GT3.
        setVisible(on) {
          this.rows.filter((row) => !row.hidden).forEach((row) => {
            this.box(row).checked = on;
          });
          this.count();
          // Programmatic changes fire nothing; tell the form it is dirty.
          this.$el.dispatchEvent(new Event('change', { bubbles: true }));
        },
        get summary() { return this.selected + ' of ' + this.total + ' selected'; },
      };
    });
  });
})();
