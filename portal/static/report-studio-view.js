/* Round 159 (docket 6b, slice 2): the read only report draws its widgets with
   real data. Each page's widgets are read once, for the report's client, its
   saved dates and its report filter, and drawn by the dashboards' own engine
   (report-builder.js, hosted). A widget whose read fails, or whose drawing
   fails, shows the engine's own words; nothing is made up.

   Round 159 corrections: one run per page drawn. A run stops (its request
   aborted, no later page read) when the page is left (turbo:before-visit,
   turbo:before-render) or its holder is gone, and a restored page starts a
   run of its own instead of a second one beside the first. A page that
   fails never holds up the pages after it. */
(function () {
  'use strict';
  var FAILED = 'This source could not be read. Reconnect or retry; no zero values have been substituted.';
  var run = null;

  function sampled(body, reason) {
    body.innerHTML = '';
    var note = document.createElement('span');
    note.className = 'rs-w-note';
    note.textContent = reason || '';
    var tag = document.createElement('span');
    tag.className = 'rs-sample';
    tag.textContent = 'Sample';
    body.appendChild(note);
    body.appendChild(tag);
  }
  function failed(body, words) {
    body.innerHTML = '';
    var p = document.createElement('span');
    p.className = 'rs-w-note';
    p.textContent = words || FAILED;
    body.appendChild(p);
  }

  // Round 161 corrections (SR-161-3): a page whose read has landed says so
  // (data-rs-drawn on each widget, rs:page-drawn on the page), so Present
  // copies it again and Export waits for it.
  function drawn(section, bodies) {
    bodies.forEach(function (body) { body.setAttribute('data-rs-drawn', ''); });
    var ev;
    try { ev = new CustomEvent('rs:page-drawn', { bubbles: true }); } catch (e) { ev = null; }
    if (ev) section.dispatchEvent(ev);
  }

  function readPage(r, section) {
    var bodies = Array.prototype.slice.call(section.querySelectorAll('[data-rs-live]'));
    if (!bodies.length || r.stopped) return Promise.resolve();
    // Round 309: a read a newer value replaced draws nothing and says nothing.
    var sig = r.ctl.signal;
    var gone = function () { return r.stopped || (sig && sig.aborted); };
    return fetch(r.conf.url, {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', signal: r.ctl.signal,
      headers: { 'Content-Type': 'application/json', 'X-Report-Token': r.conf.token },
      body: JSON.stringify({ page: section.getAttribute('data-rs-page'), rules: pageRules(r, section) })
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (j) { return { ok: res.ok, j: j }; });
    }).then(function (res) {
      if (gone()) return;
      var j = res.j || {};
      bodies.forEach(function (body) {
        if (res.ok && j.mode === 'sample') { sampled(body, j.reason); return; }
        var el = body.closest('[data-rs-el]');
        var id = el ? el.getAttribute('data-rs-el') : '';
        var result = (res.ok && j.results && j.results[id]) || { status: 'unavailable', message: j.error || FAILED };
        var w = null;
        try { w = JSON.parse(body.getAttribute('data-rs-live')); } catch (e) { w = null; }
        try {
          if (r.builder && w) r.builder.draw(body, w, result);
          else failed(body, result.message);
        } catch (e) {
          failed(body, FAILED);
        }
      });
      drawn(section, bodies);
    }).catch(function (e) {
      // Round 309: a read a newer value replaced says nothing.
      if (gone() || (e && e.name === 'AbortError')) return;
      // A page that could not be read (or could not be drawn) says so and
      // the next page is read all the same; a stopped run says nothing.
      if (r.stopped) return;
      bodies.forEach(function (body) { failed(body, FAILED); });
      drawn(section, bodies);
    });
  }

  // Round 309 (TapClicks parity P4, part 3): chart rules the report's
  // editor let viewers change show above the report. A reader's value is
  // sent with each page read; the server changes only that rule's value,
  // checks the card again, and never saves it.
  var WORDS = { eq: 'is', ne: 'is not', 'in': 'is one of', nin: 'is not one of', contains: 'contains',
    ncontains: 'does not contain', starts: 'starts with', ends: 'ends with', gt: 'is more than',
    gte: 'is at least', lt: 'is less than', lte: 'is at most', between: 'is between' };
  function parse(op, text) {
    text = String(text || '');
    if (op === 'in' || op === 'nin') {
      var list = text.split(',').map(function (x) { return x.trim(); }).filter(Boolean);
      if (!list.length) throw new Error('Give a value.');
      return list;
    }
    if (op === 'between') {
      var pair = text.split(/,|\band\b/i).map(function (x) { return x.trim(); }).filter(Boolean);
      if (pair.length !== 2 || pair.some(function (x) { return !/^-?\d+(\.\d+)?$/.test(x); }))
        throw new Error('Between needs two numbers, for example 10, 50.');
      return pair;
    }
    if (!text.trim()) throw new Error('Give a value.');
    return text.trim();
  }
  function shown(r) {
    var cat = (r.conf.builder && r.conf.builder.catalog) || {};
    var out = [];
    Array.prototype.slice.call(document.querySelectorAll('[data-rs-live]')).forEach(function (body) {
      var w = null;
      try { w = JSON.parse(body.getAttribute('data-rs-live')); } catch (e) { w = null; }
      var el = body.closest('[data-rs-el]');
      if (!w || !el) return;
      (w.filters || []).forEach(function (f, i) {
        var fd = cat[w.dataset] && cat[w.dataset].fields && cat[w.dataset].fields[f.field];
        if (f.show === true && WORDS[f.op]) out.push({ id: el.getAttribute('data-rs-el'), i: i, f: f, title: w.title || '',
          field: (fd && fd.label) || f.field.replace(/_/g, ' ') });
      });
    });
    return out;
  }
  function pageRules(r, section) {
    var out = {};
    Array.prototype.slice.call(section.querySelectorAll('[data-rs-el]')).forEach(function (el) {
      var id = el.getAttribute('data-rs-el');
      if (r.rules[id]) out[id] = r.rules[id];
    });
    return out;
  }
  function bar(r) {
    var list = shown(r);
    if (!list.length) return;
    var box = document.createElement('div');
    box.className = 'rs-viewrules';
    box.setAttribute('role', 'group');
    box.setAttribute('aria-label', 'Chart filters you can change');
    var note = document.createElement('small');
    note.id = 'rs-viewrule-error';
    note.setAttribute('role', 'alert');
    list.forEach(function (x) {
      var label = document.createElement('label');
      label.textContent = (x.title ? x.title + ': ' : '') + x.field + ' ' + WORDS[x.f.op];
      var input = document.createElement('input');
      input.value = Array.isArray(x.f.value) ? x.f.value.join(', ') : String(x.f.value);
      input.setAttribute('aria-describedby', 'rs-viewrule-error');
      input.addEventListener('change', function () {
        var value;
        try { value = parse(x.f.op, input.value); } catch (e) {
          input.setAttribute('aria-invalid', 'true');
          note.textContent = e.message;
          return;
        }
        input.removeAttribute('aria-invalid');
        note.textContent = '';
        var mine = r.rules[x.id] || (r.rules[x.id] = {});
        if (JSON.stringify(value) === JSON.stringify(x.f.value)) delete mine[x.i];
        else mine[x.i] = value;
        if (!Object.keys(mine).length) delete r.rules[x.id];
        input.classList.toggle('rs-changed', mine[x.i] !== undefined);
        reread(r);
      });
      label.appendChild(input);
      box.appendChild(label);
    });
    box.appendChild(note);
    var first = document.querySelector('section[data-rs-page]');
    if (first && first.closest) first = first.closest('.rs-page-wrap') || first;
    if (!first || !first.parentNode) return;
    first.parentNode.insertBefore(box, first);
    r.bar = box;
  }
  function reread(r) {
    // A new value aborts what is still being read and reads every page again.
    if (r.ctl.abort) r.ctl.abort();
    r.ctl = window.AbortController ? new window.AbortController() : {};
    // Every card is loading again, so Export waits for the new figures.
    Array.prototype.slice.call(document.querySelectorAll('[data-rs-live][data-rs-drawn]')).forEach(function (b) {
      b.removeAttribute('data-rs-drawn');
    });
    var sections = Array.prototype.slice.call(document.querySelectorAll('section[data-rs-page]'));
    var mine = r.ctl;
    r.done = sections.reduce(function (p, s) {
      return p.then(function () {
        if (r.stopped || mine !== r.ctl || !r.holder.isConnected) return null;
        return readPage(r, s);
      });
    }, Promise.resolve());
  }

  function stop() {
    if (!run) return;
    run.stopped = true;
    if (run.ctl.abort) run.ctl.abort();
    if (run.bar && run.bar.parentNode) run.bar.parentNode.removeChild(run.bar);
    run = null;
  }

  function boot() {
    var holder = document.getElementById('rs-view-conf');
    if (!holder) { stop(); return; }
    if (run && run.holder === holder) return;
    stop();
    var conf = null;
    try { conf = JSON.parse(holder.textContent); } catch (e) { conf = null; }
    if (!conf) return;
    var r = { holder: holder, conf: conf, stopped: false, builder: null, rules: {}, bar: null,
      ctl: window.AbortController ? new window.AbortController() : {} };
    run = r;
    if (window.DashboardBuilder && window.DashboardBuilder.host) {
      var spot = document.createElement('div');
      spot.hidden = true;
      holder.parentNode.appendChild(spot);
      try { r.builder = window.DashboardBuilder.host(spot, conf.builder, {}); } catch (e) { r.builder = null; }
    }
    bar(r);
    var sections = Array.prototype.slice.call(document.querySelectorAll('section[data-rs-page]'));
    var first = r.ctl;
    r.done = sections.reduce(function (p, s) {
      return p.then(function () {
        if (r.stopped || !holder.isConnected) { r.stopped = true; return null; }
        if (first !== r.ctl) return null;  // a reader's new value started a run of its own
        return readPage(r, s);
      });
    }, Promise.resolve());
  }
  window.SeptReportView = { boot: boot, stop: stop, current: function () { return run; } };
  document.addEventListener('turbo:before-visit', stop);
  document.addEventListener('turbo:before-render', stop);
  document.addEventListener('turbo:before-cache', stop);
  document.addEventListener('DOMContentLoaded', boot);
  document.addEventListener('turbo:load', boot);
  if (document.readyState !== 'loading') boot();
})();
