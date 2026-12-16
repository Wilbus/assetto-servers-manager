// The History tab's chart: one server's player count over time, from the numbers
// _history.html puts in data-chart (unix seconds). Drawn here rather than on the
// server so that every time reads in the viewer's own time zone.
//
// One series, so no legend: a step line (counts are whole numbers that jump) over
// a light wash, broken wherever a step has no count, with a dot on the peak. The
// pointer or the arrow keys move a crosshair that snaps to a step and reads it out.
// Labels are set with textContent throughout.

(function () {
  'use strict';

  const NS = 'http://www.w3.org/2000/svg';
  const PLOT = 180;           // plot height, px
  const TOP = 10;             // room above the highest line for the peak dot
  const AXIS = 24;            // the time labels' band, under the plot
  const LEFT = 34;            // the count labels
  const RIGHT = 10;
  const HEIGHT = TOP + PLOT + AXIS;
  const MIN_TICK_GAP = 84;    // px between time labels, at the least
  const HOUR = 3600e3;
  const DAY = 24 * HOUR;

  const RANGE_WORDS = {
    '24h': 'the last 24 hours', '7d': 'the last 7 days', '30d': 'the last 30 days',
    '90d': 'the last 90 days', all: 'all recorded time',
  };

  function node(name, attrs, parent) {
    const el = document.createElementNS(NS, name);
    for (const key in attrs) el.setAttribute(key, attrs[key]);
    if (parent) parent.appendChild(el);
    return el;
  }

  // 1px lines land on whole pixels.
  const crisp = (v) => Math.round(v) + 0.5;

  // Whole-number ticks from 0: at most five lines, and never less than 0 to 4, so
  // one player does not fill the whole height.
  function countScale(peak) {
    const most = Math.max(peak, 4);
    const step = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000]
      .find((s) => most / s <= 4) || Math.ceil(most / 4);
    return { top: Math.ceil(most / step) * step, step };
  }

  // -- time labels: local midnights, hours, Mondays, months -------------------

  // Smallest first: [unit, how many, roughly how long].
  const SPACINGS = [
    ['hour', 1, HOUR], ['hour', 2, 2 * HOUR], ['hour', 3, 3 * HOUR],
    ['hour', 6, 6 * HOUR], ['hour', 12, 12 * HOUR],
    ['day', 1, DAY], ['day', 2, 2 * DAY], ['week', 1, 7 * DAY], ['week', 2, 14 * DAY],
    ['month', 1, 30.4 * DAY], ['month', 2, 61 * DAY], ['month', 3, 91 * DAY],
    ['month', 6, 183 * DAY], ['year', 1, 365 * DAY], ['year', 2, 730 * DAY],
    ['year', 5, 1826 * DAY], ['year', 10, 3652 * DAY],
  ];

  // The first `count` x `unit` boundary in local time at or after `from`.
  function firstTick(from, unit, count) {
    const d = new Date(from);
    if (unit === 'hour') {
      d.setMinutes(0, 0, 0);
      while (d.getTime() < from || d.getHours() % count) d.setTime(d.getTime() + HOUR);
      return d;
    }
    d.setHours(0, 0, 0, 0);
    if (unit === 'month') d.setDate(1);
    if (unit === 'year') d.setMonth(0, 1);
    for (let guard = 0; guard < 400; guard++) {
      const aligned = unit === 'day' ? true
        : unit === 'week' ? d.getDay() === 1
        : unit === 'month' ? d.getMonth() % count === 0
        : d.getFullYear() % count === 0;
      if (d.getTime() >= from && aligned) break;
      if (unit === 'day' || unit === 'week') d.setDate(d.getDate() + 1);
      else if (unit === 'month') d.setMonth(d.getMonth() + 1);
      else d.setFullYear(d.getFullYear() + 1);
    }
    return d;
  }

  function nextTick(d, unit, count) {
    const n = new Date(d.getTime());
    if (unit === 'hour') n.setTime(n.getTime() + count * HOUR);
    else if (unit === 'day') n.setDate(n.getDate() + count);
    else if (unit === 'week') n.setDate(n.getDate() + 7 * count);
    else if (unit === 'month') n.setMonth(n.getMonth() + count);
    else n.setFullYear(n.getFullYear() + count);
    return n;
  }

  const format = (options) => new Intl.DateTimeFormat(undefined, options);
  const FORMATS = {
    time: format({ hour: '2-digit', minute: '2-digit' }),
    weekday: format({ weekday: 'short', day: 'numeric' }),
    date: format({ day: 'numeric', month: 'short' }),
    month: format({ month: 'short' }),
    monthYear: format({ month: 'short', year: 'numeric' }),
    year: format({ year: 'numeric' }),
    step: format({ weekday: 'short', day: 'numeric', month: 'short',
                   hour: '2-digit', minute: '2-digit' }),
    longStep: format({ day: 'numeric', month: 'short', year: 'numeric',
                       hour: '2-digit', minute: '2-digit' }),
  };

  function tickLabel(d, unit, first) {
    if (unit === 'hour') return d.getHours() === 0 ? FORMATS.date.format(d) : FORMATS.time.format(d);
    if (unit === 'day') return FORMATS.weekday.format(d);
    if (unit === 'week') return FORMATS.date.format(d);
    if (unit === 'month') {
      return first || d.getMonth() === 0 ? FORMATS.monthYear.format(d) : FORMATS.month.format(d);
    }
    return FORMATS.year.format(d);
  }

  function timeTicks(start, end, width) {
    const most = Math.max(2, Math.floor(width / MIN_TICK_GAP));
    const [unit, count] = SPACINGS.find(([, , ms]) => (end - start) / ms <= most) ||
      SPACINGS[SPACINGS.length - 1];
    const ticks = [];
    for (let d = firstTick(start, unit, count); d.getTime() <= end && ticks.length < 60;
         d = nextTick(d, unit, count)) {
      ticks.push({ t: d.getTime(), label: tickLabel(d, unit, ticks.length === 0) });
    }
    return ticks;
  }

  // When a step was, e.g. "Sat 14 Dec, 20:00 – 20:05".
  function stepText(from, to, bucket) {
    const f = bucket >= DAY ? FORMATS.longStep : FORMATS.step;
    return f.formatRange ? f.formatRange(new Date(from), new Date(to))
                         : f.format(from) + ' – ' + f.format(to);
  }

  // -- the chart ---------------------------------------------------------------

  function createChart(host) {
    const data = JSON.parse(host.dataset.chart);
    const start = data.start * 1000;
    const end = data.end * 1000;
    const bucket = data.bucket * 1000;
    const times = data.points.map(([t]) => t * 1000);
    const counts = new Map(data.points.map(([t, n]) => [t * 1000, n]));
    let peak = 0;
    let peakAt = null;
    counts.forEach((n, t) => { if (peakAt === null || n > peak) { peak = n; peakAt = t; } });
    const latest = data.points.length ? data.points[data.points.length - 1][1] : null;
    // The step `end` (now) falls in: the last one there is.
    const lastStep = start + Math.floor((end - 1 - start) / bucket) * bucket;

    const svg = node('svg', {
      class: 'history-svg', role: 'img', tabindex: '0', height: HEIGHT,
      'data-testid': 'history-svg',
      'aria-label': 'Player count over ' + (RANGE_WORDS[data.range] || 'time') +
        ': peak ' + peak + ', most recent count ' + latest +
        '. Use the arrow keys to read each step.',
    });
    const tip = document.createElement('div');
    tip.className = 'history-tip';
    tip.dataset.testid = 'history-tip';
    tip.setAttribute('role', 'status');
    tip.hidden = true;
    const tipCount = tip.appendChild(document.createElement('strong'));
    const tipUnit = tip.appendChild(document.createElement('span'));
    const tipWhen = tip.appendChild(document.createElement('div'));
    tipWhen.className = 'when';
    host.replaceChildren(svg, tip);

    let width = 0;
    let plotWidth = 0;
    let shown = null;           // the step being read out, if any
    let crosshair = null;
    let x = () => 0;
    let y = () => 0;

    function draw() {
      const available = host.clientWidth;
      if (!available || available === width) return;  // hidden, or unchanged
      width = available;
      plotWidth = width - LEFT - RIGHT;
      svg.setAttribute('width', width);
      svg.setAttribute('viewBox', '0 0 ' + width + ' ' + HEIGHT);
      svg.replaceChildren();

      const scale = countScale(peak);
      x = (t) => LEFT + ((Math.min(Math.max(t, start), end) - start) / (end - start)) * plotWidth;
      y = (n) => TOP + PLOT - (n / scale.top) * PLOT;

      const grid = node('g', { class: 'grid' }, svg);
      for (let v = 0; v <= scale.top; v += scale.step) {
        node('line', { x1: LEFT, x2: width - RIGHT, y1: crisp(y(v)), y2: crisp(y(v)),
                       class: v === 0 ? 'baseline' : '' }, grid);
        node('text', { x: LEFT - 8, y: y(v), 'text-anchor': 'end',
                       'dominant-baseline': 'middle' }, grid).textContent = String(v);
      }
      let lastRight = -Infinity;
      for (const tick of timeTicks(start, end, plotWidth)) {
        const label = node('text', { x: x(tick.t), y: TOP + PLOT + 17, 'text-anchor': 'middle' }, grid);
        label.textContent = tick.label;
        // Keep a label inside the chart, and drop one that would touch the last.
        const half = label.getComputedTextLength() / 2;
        const middle = Math.min(Math.max(x(tick.t), half), width - half);
        label.setAttribute('x', middle);
        if (middle - half < lastRight + 8) { label.remove(); continue; }
        lastRight = middle + half;
        node('line', { x1: crisp(x(tick.t)), x2: crisp(x(tick.t)), y1: TOP + PLOT,
                       y2: TOP + PLOT + 4, class: 'baseline' }, grid);
      }

      // One path per unbroken run of steps; a step with no count breaks the line.
      const marks = node('g', { class: 'marks' }, svg);
      let run = [];
      const flush = () => {
        if (!run.length) return;
        let line = '';
        run.forEach((t, i) => {
          line += (i ? 'V' : 'M' + x(t) + ',') + y(counts.get(t)) + 'H' + x(t + bucket);
        });
        node('path', { class: 'area', d: line + 'V' + y(0) + 'H' + x(run[0]) + 'Z' }, marks);
        node('path', { class: 'line', d: line }, marks);
        run = [];
      };
      times.forEach((t) => {
        if (run.length && t !== run[run.length - 1] + bucket) flush();
        run.push(t);
      });
      flush();
      if (peakAt !== null) {
        node('circle', { class: 'peak', r: 4, cx: x(peakAt + bucket / 2), cy: y(peak),
                         'data-testid': 'history-peak-dot' }, marks);
      }

      crosshair = node('g', { class: 'crosshair', visibility: 'hidden' }, svg);
      node('line', { y1: TOP, y2: TOP + PLOT }, crosshair);
      node('circle', { r: 4 }, crosshair);
      if (shown !== null) show(shown);
    }

    function show(step) {
      shown = step;
      const n = counts.get(step);
      const cx = x(step + bucket / 2);
      const [line, dot] = crosshair.children;
      line.setAttribute('x1', crisp(cx));
      line.setAttribute('x2', crisp(cx));
      dot.setAttribute('cx', cx);
      dot.setAttribute('cy', n === undefined ? 0 : y(n));
      dot.setAttribute('visibility', n === undefined ? 'hidden' : 'inherit');
      crosshair.setAttribute('visibility', 'visible');

      tipCount.textContent = n === undefined ? '' : String(n);
      tipUnit.textContent = n === undefined ? 'No count recorded'
        : n === 1 ? ' player' : ' players';
      tipWhen.textContent = stepText(step, Math.min(step + bucket, end), bucket);
      tip.hidden = false;
      // Beside the crosshair, on whichever side has room.
      const right = cx + 12;
      const left = right + tip.offsetWidth > width ? cx - 12 - tip.offsetWidth : right;
      tip.style.left = Math.max(0, left) + 'px';
      tip.style.top = TOP + 'px';
    }

    function hide() {
      shown = null;
      tip.hidden = true;
      if (crosshair) crosshair.setAttribute('visibility', 'hidden');
    }

    const clampStep = (t) => Math.min(Math.max(t, start), lastStep);

    function stepAt(clientX) {
      const t = start + ((clientX - svg.getBoundingClientRect().left - LEFT) / plotWidth) * (end - start);
      return clampStep(start + Math.floor((t - start) / bucket) * bucket);
    }

    svg.addEventListener('pointermove', (event) => { if (width) show(stepAt(event.clientX)); });
    svg.addEventListener('pointerleave', () => { if (document.activeElement !== svg) hide(); });
    svg.addEventListener('focus', () => {
      if (width && shown === null) show(times.length ? times[times.length - 1] : lastStep);
    });
    svg.addEventListener('blur', hide);
    svg.addEventListener('keydown', (event) => {
      const from = shown === null ? lastStep : shown;
      const to = { ArrowLeft: from - bucket, ArrowRight: from + bucket,
                   Home: start, End: lastStep }[event.key];
      if (event.key === 'Escape') { hide(); return; }
      if (to === undefined || !width) return;
      event.preventDefault();
      show(clampStep(to));
    });

    const observer = new ResizeObserver(draw);
    observer.observe(host);
    draw();
    return { destroy() { observer.disconnect(); } };
  }

  document.addEventListener('alpine:init', function () {
    window.Alpine.data('historyChart', function () {
      let chart = null;
      return {
        init() { chart = createChart(this.$el); },
        destroy() { if (chart) chart.destroy(); },
      };
    });
  });
})();
