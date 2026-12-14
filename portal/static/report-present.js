/* Round 161 (docket 6c, slice 1): Present and Export on the read only report
   (the agency's view and a private link's).

   Present opens a full screen overlay (a dialog) that shows one page of the
   report at a time, scaled to fit the screen. Previous, Next and Close are
   always on screen, with "Page 2 of 5". The arrow keys and Page Up and Page
   Down move, Home and End go to the first and last page, Escape closes, and
   focus goes back to Present. The browser's full screen is asked for when
   there is one; the overlay works the same without it. Each page shown is a
   copy of the page as drawn, so widgets already drawn with real data show.

   Export, PDF (print), opens the browser's print window; report-studio.css
   prints each page on a landscape sheet of its own. */
(function () {
  'use strict';
  if (window.SeptReportPresent) return;
  var state = null;   // {box, stage, count, prev, next, pages, at, opener, full}

  function pages() {
    return Array.prototype.slice.call(document.querySelectorAll('.rs-view [data-rs-pages] section.rs-page'));
  }

  function button(label, attr) {
    var b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.setAttribute(attr, '');
    return b;
  }

  function build() {
    var box = document.createElement('div');
    box.className = 'rs-present';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    var h1 = document.querySelector('.rs-view h1');
    box.setAttribute('aria-label', 'Presenting ' + (h1 ? h1.textContent : 'the report'));
    box.setAttribute('data-rs-presenting', '');
    box.tabIndex = -1;
    var bar = document.createElement('div');
    bar.className = 'rs-present-bar';
    var count = document.createElement('span');
    count.className = 'rs-present-count';
    count.setAttribute('aria-live', 'polite');
    count.setAttribute('data-rs-count', '');
    var moves = document.createElement('div');
    moves.className = 'rs-present-moves';
    var prev = button('Previous', 'data-rs-prev');
    var next = button('Next', 'data-rs-next');
    var close = button('Close', 'data-rs-close');
    moves.appendChild(prev);
    moves.appendChild(next);
    moves.appendChild(close);
    bar.appendChild(count);
    bar.appendChild(moves);
    var stage = document.createElement('div');
    stage.className = 'rs-present-stage';
    box.appendChild(bar);
    box.appendChild(stage);
    prev.addEventListener('click', function () { go(-1); });
    next.addEventListener('click', function () { go(1); });
    close.addEventListener('click', function () { shut(); });
    // A tap on the page (not a button) keeps the keys with the dialog.
    stage.addEventListener('click', function () { box.focus(); });
    return { box: box, stage: stage, count: count, prev: prev, next: next, close: close };
  }

  function show() {
    var s = state;
    var src = s.pages[s.at];
    var copy = src.cloneNode(true);
    // A copy keeps no ids (the page's own stay unique) and is not read again.
    copy.removeAttribute('id');
    Array.prototype.forEach.call(copy.querySelectorAll('[id]'), function (el) { el.removeAttribute('id'); });
    Array.prototype.forEach.call(copy.querySelectorAll('[data-rs-live]'), function (el) {
      el.removeAttribute('data-rs-live');
    });
    copy.removeAttribute('data-rs-page');
    s.stage.innerHTML = '';
    s.stage.appendChild(copy);
    s.count.textContent = 'Page ' + (s.at + 1) + ' of ' + s.pages.length;
    s.prev.disabled = s.at === 0;
    s.next.disabled = s.at === s.pages.length - 1;
    // Focus never rests on a button that just turned off.
    if (document.activeElement && document.activeElement.disabled) s.close.focus();
  }

  function go(step) {
    if (!state) return;
    var to = Math.max(0, Math.min(state.pages.length - 1, state.at + step));
    if (to === state.at) return;
    state.at = to;
    show();
  }

  function onKey(e) {
    // Heard on the document while presenting (round 161 corrections,
    // SR-161-2): the keys work wherever focus has gone.
    if (!state) return;
    var k = e.key;
    if (k === 'Escape' || k === 'Esc') { e.preventDefault(); e.stopPropagation(); shut(); return; }
    if (k === 'ArrowRight' || k === 'ArrowDown' || k === 'PageDown') { e.preventDefault(); go(1); return; }
    if (k === 'ArrowLeft' || k === 'ArrowUp' || k === 'PageUp') { e.preventDefault(); go(-1); return; }
    if (k === 'Home') { e.preventDefault(); go(-state.at); return; }
    if (k === 'End') { e.preventDefault(); go(state.pages.length); return; }
    if (k === 'Tab') {
      // Focus stays in the dialog.
      var list = [state.prev, state.next, state.close].filter(function (b) { return !b.disabled; });
      var i = list.indexOf(document.activeElement);
      e.preventDefault();
      var j = e.shiftKey ? (i <= 0 ? list.length - 1 : i - 1) : (i === -1 || i === list.length - 1 ? 0 : i + 1);
      list[j].focus();
    }
  }

  function onFull() {
    // Leaving the browser's full screen (its own Escape) closes the overlay too.
    if (state && state.full && !document.fullscreenElement) shut();
  }

  function open(opener) {
    if (state) return;
    var list = pages();
    if (!list.length) return;
    var b = build();
    state = { box: b.box, stage: b.stage, count: b.count, prev: b.prev, next: b.next, close: b.close,
      pages: list, at: 0, opener: opener || null, full: false };
    document.body.appendChild(b.box);
    document.documentElement.classList.add('rs-presenting');
    show();
    b.next.disabled ? b.close.focus() : b.next.focus();
    var s = state;
    try {
      if (b.box.requestFullscreen) {
        var p = b.box.requestFullscreen();
        if (p && p.then) {
          p.then(function () { if (state === s) s.full = true; }, function () { /* the overlay alone */ });
        }
      }
    } catch (e) { /* the overlay alone */ }
  }

  function shut() {
    if (!state) return;
    var s = state;
    state = null;
    try {
      if (s.full && document.fullscreenElement && document.exitFullscreen) {
        var p = document.exitFullscreen();
        if (p && p.catch) p.catch(function () {});
      }
    } catch (e) { /* nothing to undo */ }
    if (s.box.parentNode) s.box.parentNode.removeChild(s.box);
    document.documentElement.classList.remove('rs-presenting');
    if (s.opener && s.opener.isConnected && s.opener.focus) s.opener.focus();
  }

  document.addEventListener('click', function (e) {
    var t = e.target && e.target.closest ? e.target : null;
    if (!t) return;
    var present = t.closest('[data-rs-present]');
    if (present) { e.preventDefault(); open(present); return; }
    var print = t.closest('[data-rs-print]');
    if (print) {
      e.preventDefault();
      var d = print.closest('details');
      if (d) d.open = false;
      printWhenDrawn(print);
    }
  });
  // A page drawn while it is shown is copied again (round 161 corrections,
  // SR-161-3): figures that land after Present opened show.
  document.addEventListener('rs:page-drawn', function (e) {
    if (state && state.pages[state.at] === e.target) show();
  });

  function pending() {
    return document.querySelectorAll('.rs-view [data-rs-pages] [data-rs-live]:not([data-rs-drawn])').length;
  }
  // Export waits for the figures still loading, and says so, then prints.
  var waitingPrint = null;
  function cancelPrint() {
    if (!waitingPrint) return;
    var job = waitingPrint;
    waitingPrint = null;
    if (job.note.parentNode) job.note.parentNode.removeChild(job.note);
  }
  function printWhenDrawn(control) {
    var owner = control.closest('.rs-view');
    if (waitingPrint && waitingPrint.owner === owner) return;
    var run = window.SeptReportView && window.SeptReportView.current && window.SeptReportView.current();
    if (!pending() || !run || !run.done || !run.done.then) { if (window.print) window.print(); return; }
    var note = document.querySelector('[data-rs-print-wait]');
    if (!note) {
      note = document.createElement('p');
      note.className = 'cd-note';
      note.setAttribute('role', 'status');
      note.setAttribute('data-rs-print-wait', '');
      var head = control.closest('.dash-home-head') || document.querySelector('.rs-view .dash-home-head');
      if (head && head.parentNode) head.parentNode.insertBefore(note, head.nextSibling);
    }
    note.textContent = 'Figures are still loading. The print window opens when they are in.';
    var job = { owner: owner, note: note };
    waitingPrint = job;
    // Round 309: a reader's new filter value starts a new run; Export waits
    // for whichever run is current until every card is drawn.
    (function wait(done) {
      done.then(function () {
        if (waitingPrint !== job) return;
        var now = window.SeptReportView && window.SeptReportView.current && window.SeptReportView.current();
        if (pending() && now && now.done && now.done !== done) { wait(now.done); return; }
        cancelPrint();
        if (owner && owner.isConnected && window.print) window.print();
      }, function () {
        if (waitingPrint === job) cancelPrint();
      });
    })(run.done);
  }
  document.addEventListener('turbo:before-visit', cancelPrint);
  document.addEventListener('turbo:before-cache', cancelPrint);
  document.addEventListener('keydown', onKey, true);
  document.addEventListener('fullscreenchange', onFull);
  document.addEventListener('turbo:before-visit', shut);
  document.addEventListener('turbo:before-cache', shut);
  window.SeptReportPresent = { open: open, close: shut, current: function () { return state; } };
})();
