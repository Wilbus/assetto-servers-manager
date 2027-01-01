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

  // The browser refuses a form with a number out of range and points at the field.
  // When that is out of sight it does nothing at all, so bring it in sight, or say
  // what is wrong.
  document.addEventListener('invalid', function (event) {
    const input = event.target;
    const details = input.closest('details');
    if (details) details.open = true;
    if (input.checkVisibility()) return;
    const label = input.labels[0] ? input.labels[0].firstChild.textContent.trim()
      : input.getAttribute('aria-label') || input.name;
    showToast({ kind: 'error', message: label + ': ' + input.validationMessage });
  }, true);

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

  // -- edit-form card collapse -----------------------------------------------
  //
  // Every card on the edit form collapses to its heading. The state is
  // remembered per server in sessionStorage and re-applied after every swap:
  // the mode/track fragment and a save both replace the cards, and the fresh
  // markup always renders expanded, so without the re-apply the state would be
  // lost exactly when it matters.
  //
  // Collapsing hides the body with CSS display:none and nothing is removed or
  // disabled: a field the POST does not carry reads as unset, and a missing
  // checkbox reads as false, so a collapsed card that dropped its fields would
  // quietly flip settings off on the next save. display:none also takes them
  // out of the tab order, which visibility:hidden or opacity:0 would not.

  const COLLAPSE_PREFIX = 'acevo:edit-collapse:';
  let collapseState = {};        // collapse key -> true when collapsed
  let collapseStoreKey = null;   // sessionStorage key, null away from the form

  function loadCollapseState() {
    const page = document.getElementById('edit-page');
    const scope = page && page.dataset.collapseScope;
    collapseStoreKey = scope ? COLLAPSE_PREFIX + scope : null;
    if (!collapseStoreKey) return;
    try {
      const raw = window.sessionStorage.getItem(collapseStoreKey);
      collapseState = raw ? JSON.parse(raw) : {};
    } catch (e) {
      collapseState = {};  // storage refused or unreadable: everything expanded
    }
  }

  function saveCollapseState() {
    if (!collapseStoreKey) return;
    try {
      window.sessionStorage.setItem(collapseStoreKey, JSON.stringify(collapseState));
    } catch (e) {
      // Storage refused: the state lives for this page load only.
    }
  }

  function applyCollapse(cards) {
    cards.forEach(function (card) {
      const collapsed = !!collapseState[card.dataset.collapseKey];
      card.classList.toggle('collapsed', collapsed);
      const toggle = card.querySelector('[data-collapse-toggle]');
      if (!toggle) return;
      const heading = card.querySelector('h2');
      const name = heading ? heading.textContent.trim() : 'card';
      toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      toggle.setAttribute('aria-label', (collapsed ? 'Expand ' : 'Collapse ') + name);
      toggle.title = collapsed ? 'Expand' : 'Collapse';
    });
  }

  function collapseCards(root) {
    applyCollapse(Array.from(root.querySelectorAll('[data-collapse-key]')));
  }

  // -- section menu --------------------------------------------------------
  //
  // The settings page lists its cards beside the form on a wide screen (app.css
  // decides when). The list is read off the cards, so it is right for each game
  // and for the AC EVO mode picked, and is rebuilt whenever a swap brings cards.

  const sectionMenu = () => document.querySelector('.section-menu');
  const sectionCards = () =>
    Array.from(document.querySelectorAll('#edit-form [data-collapse-key]'));
  let pickedSection = null;   // just clicked: stays marked until the user scrolls

  function buildSectionMenu() {
    const menu = sectionMenu();
    if (!menu) return;
    menu.replaceChildren(...sectionCards().map(function (card) {
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.section = card.dataset.collapseKey;
      button.textContent = card.querySelector('h2').textContent.trim();
      return button;
    }));
    markSection();
  }

  // Marks the section being read: the last one whose top is in the upper third of
  // the window. A short last card never gets that high, hence pickedSection.
  function markSection() {
    const menu = sectionMenu();
    if (!menu || !menu.children.length) return;
    let current = pickedSection;
    if (!current) {
      const cards = sectionCards();
      const above = cards.filter(
        (card) => card.getBoundingClientRect().top < window.innerHeight / 3);
      current = (above.pop() || cards[0]).dataset.collapseKey;
    }
    Array.from(menu.children).forEach(function (button) {
      if (button.dataset.section === current) button.setAttribute('aria-current', 'true');
      else button.removeAttribute('aria-current');
    });
  }

  let marking = false;
  window.addEventListener('scroll', function () {
    if (marking) return;
    marking = true;
    requestAnimationFrame(function () { marking = false; markSection(); });
  }, { passive: true });
  ['wheel', 'touchmove', 'keydown'].forEach(function (type) {
    window.addEventListener(type, function () { pickedSection = null; }, { passive: true });
  });

  document.addEventListener('click', function (event) {
    const button = event.target.closest('.section-menu button');
    if (!button) return;
    const key = button.dataset.section;
    const card = sectionCards().find((one) => one.dataset.collapseKey === key);
    if (!card) return;
    if (collapseState[key]) {
      delete collapseState[key];
      saveCollapseState();
      applyCollapse([card]);
    }
    pickedSection = key;
    markSection();
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    card.scrollIntoView({ behavior: still ? 'auto' : 'smooth', block: 'start' });
  });

  loadCollapseState();
  collapseCards(document);
  buildSectionMenu();

  // The toggle is a <button type="button">, so this never submits the form; the
  // form's input/change listeners are what mark it dirty, and a click fires
  // neither. Collapsing is not an edit.
  document.addEventListener('click', function (event) {
    const toggle = event.target.closest('[data-collapse-toggle]');
    if (!toggle) return;
    const card = toggle.closest('[data-collapse-key]');
    if (!card) return;
    const key = card.dataset.collapseKey;
    if (collapseState[key]) delete collapseState[key];
    else collapseState[key] = true;
    saveCollapseState();
    applyCollapse([card]);
  });

  // Swapped-in markup renders expanded, so re-apply what is stored. The guard
  // keeps swaps that carry no cards -- the 5 s status poll, the zone hint, the
  // players list -- from doing anything. An outerHTML swap can hand back the
  // element htmx just replaced, so re-apply from the document if it is detached.
  document.addEventListener('htmx:afterSwap', function (event) {
    const target = event.detail.target;
    if (!target || !target.querySelector('[data-collapse-key]')) return;
    collapseCards(target.isConnected ? target : document);
    buildSectionMenu();
  });

  // -- remembered <details> ------------------------------------------------
  //
  // The Mods page is rows that open. Which ones are is kept for the tab, as an
  // action in a row swaps the whole list for a fresh, closed one.

  const OPEN_PREFIX = 'acevo:open:';

  function restoreOpen() {
    document.querySelectorAll('details[data-remember]').forEach(function (one) {
      try {
        const stored = window.sessionStorage.getItem(OPEN_PREFIX + one.dataset.remember);
        if (stored) one.open = stored === 'open';
      } catch (e) {
        // Storage refused: they start as the page has them.
      }
    });
  }

  // Before listening: a <details> that starts open reports that too, and would
  // overwrite what is stored.
  restoreOpen();
  document.addEventListener('htmx:afterSwap', restoreOpen);
  document.addEventListener('toggle', function (event) {  // it does not bubble
    const key = event.target.dataset && event.target.dataset.remember;
    if (!key) return;
    try {
      window.sessionStorage.setItem(OPEN_PREFIX + key, event.target.open ? 'open' : 'closed');
    } catch (e) {
      // As above.
    }
  }, true);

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

    // An Assetto Corsa server's settings: slots against the track's pits, the
    // choices that only apply to some setups, and which mods need a link.
    Alpine.data('acServer', function () {
      const input = (name) => document.getElementById(name);
      const aiParam = (name) => input('Extra.AiParams.' + name);
      return {
        query: '',
        usedOnly: false,
        rows: [],
        slots: 0,
        pits: 0,
        track: '',
        trackHasAi: false,
        weatherFx: false,
        csp: false,
        traffic: false,
        trafficSlots: 0,
        trafficWanted: 0, // cars per player
        presets: [],      // [key, label, {setting: value}]
        cars: [],         // ids with a slot
        modsInUse: false,
        init() {
          this.rows = this.$refs.cars ? Array.from(this.$refs.cars.rows) : [];
          this.presets = JSON.parse(this.$refs.preset.dataset.presets);
          this.update();
        },
        slotsOf(row) {
          return Math.max(0, parseInt(row.querySelector('input').value, 10) || 0);
        },
        update() {
          const choice = this.$refs.track.selectedOptions[0];
          this.track = choice.value.split('|')[0];
          this.pits = Number(choice.dataset.pits) || 0;
          this.trackHasAi = !!choice.dataset.ai;
          this.weatherFx = input('Event.WeatherFx').checked;
          this.csp = input('Csp.Required').checked;
          this.traffic = input('Options.Ai').checked;
          const used = this.rows.filter((row) => this.slotsOf(row) > 0);
          this.cars = used.map((row) => row.dataset.car);
          this.slots = used.reduce((sum, row) => sum + this.slotsOf(row), 0);
          this.trafficSlots = used.reduce((sum, row) => sum +
            (row.querySelector('select').value === 'none' ? 0 : this.slotsOf(row)), 0);
          this.trafficWanted = Number(aiParam('AiPerPlayerTargetCount').value);
          const preset = this.presets.find(([, , values]) => Object.entries(values)
            .every(([name, value]) => aiParam(name).value !== '' &&
                                      Number(aiParam(name).value) === value));
          this.$refs.preset.value = preset ? preset[0] : 'custom';
          const links = this.$refs.downloads ? Array.from(this.$refs.downloads.rows) : [];
          this.modsInUse = links.some((row) => this.uses(row));
        },
        // Fill in what the preset stands for. "Custom" is for whoever wants to do that
        // themselves, so show them where.
        pickPreset() {
          const preset = this.presets.find(([key]) => key === this.$refs.preset.value);
          if (!preset) { this.$refs.density.open = true; return; }
          Object.entries(preset[2]).forEach(([name, value]) => {
            aiParam(name).value = value;
          });
          aiParam('AiPerPlayerTargetCount').dispatchEvent(
            new Event('change', { bubbles: true }));
        },
        uses(row) {
          return row.dataset.kind === 'Tracks' ? row.dataset.id === this.track
            : this.cars.includes(row.dataset.id);
        },
        filter() {
          const q = this.query.toLowerCase().trim();
          this.rows.forEach((row) => {
            row.hidden = !((!q || row.dataset.name.includes(q)) &&
                           (!this.usedOnly || this.slotsOf(row) > 0));
          });
        },
        get full() { return this.pits > 0 && this.slots > this.pits; },
        get summary() {
          const cars = this.cars.length + (this.cars.length === 1 ? ' car, ' : ' cars, ');
          return cars + (this.pits ? this.slots + ' of ' + this.pits + ' pits'
            : this.slots + (this.slots === 1 ? ' slot' : ' slots'));
        },
      };
    });
  });
})();
