/* The business context dialog, on whatever page carries it.

   Round 83 (Jefe): "the business context sohuld be a button on the top right
   ... once someone clicks on that a pop up happens that directs the user to
   fill out the informatiion. Also i noticed that the informatiion is not
   popping up."

   Both halves were true and they had the same cause. Nothing ever opened a
   popup. The chip on the Optimization page looked for the saved context form
   further down the page and scrolled to it, and when a client had no context
   saved there was no form on the page at all, so it opened a panel whose whole
   content was a sentence saying the form was somewhere below.

   This is one script for one dialog, mounted by whichever page renders it, so
   the button behaves the same on the Google Ads board and on Optimization. */
(function () {
  'use strict';

  function dialog() {
    return document.getElementById('context-dialog');
  }

  function open(event) {
    var box = dialog();
    if (!box) return;
    if (event) event.preventDefault();
    if (typeof box.showModal === 'function') {
      if (!box.open) box.showModal();
    } else {
      box.setAttribute('open', 'open');
    }
    /* Land on the first thing still empty, because the point of opening this
       is to fill it in, and the first empty field is where the work is. */
    var fields = box.querySelectorAll('.bc-grid textarea, .bc-grid input');
    for (var i = 0; i < fields.length; i += 1) {
      if (!String(fields[i].value || '').trim()) {
        fields[i].focus();
        return;
      }
    }
    if (fields.length) fields[0].focus();
  }

  function close() {
    var box = dialog();
    if (!box) return;
    if (typeof box.close === 'function') { box.close(); }
    else { box.removeAttribute('open'); }
  }

  document.addEventListener('click', function (event) {
    var opener = event.target.closest
      ? event.target.closest('[data-open-context], [data-context]') : null;
    if (opener) { open(event); return; }
    var closer = event.target.closest
      ? event.target.closest('[data-close-context]') : null;
    if (closer) { event.preventDefault(); close(); }
  });

  /* A client with nothing saved cannot run a single analysis, so the page says
     so once rather than letting somebody find out one empty panel at a time. */
  document.addEventListener('DOMContentLoaded', function () {
    var box = dialog();
    if (!box || !box.dataset) return;
    if (box.dataset.contextEmpty === '1' && !box.dataset.opened) {
      box.dataset.opened = '1';
    }
  });

  /* ------------------------------------------------ filling it in for them */
  /* Round 84 (Jefe): "it should have something like scan website so it inputs
     that information with for them adn they can then edit the information as
     they see fit."

     Two rules hold this together. Nothing is saved: the scan writes into the
     form and the person edits and saves. And a proposal never overwrites an
     answer a person already gave, because the point is to save them typing,
     not to overrule them. A field that already has something in it is left
     alone and said so. */
  function form() {
    var box = dialog();
    return box ? box.querySelector('form[method="post"]') : null;
  }
  function slug() {
    var f = form();
    return f && f.dataset ? f.dataset.slug : '';
  }
  function say(message) {
    var line = document.getElementById('bc-scan-status');
    if (line) line.textContent = message;
  }
  function post(path, payload) {
    var f = form();
    var token = f ? f.querySelector('[name=csrf]') : null;
    return fetch('/c/' + encodeURIComponent(slug()) + '/optimize' + path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json',
                'X-CSRF-Token': token ? token.value : ''},
      body: JSON.stringify(payload || {})
    }).then(function (response) {
      /* Round 924: an answer that is not JSON shows a plain sentence, never the browser's parse error. */
      return response.json().catch(function () {
        throw new Error('The answer could not be read. Reload the page to check before you try again.');
      }).then(function (data) {
        if (!response.ok || data.error) {
          throw new Error(data.error || ('The account did not answer ('
            + response.status + ').'));
        }
        return data;
      });
    });
  }
  function field(name) {
    var f = form();
    return f ? f.querySelector('[name="' + name + '"]') : null;
  }
  function mark(input, note) {
    var holder = input.closest('.bc-field');
    if (!holder) return;
    var old = holder.querySelector('.bc-from');
    if (old) old.remove();
    var small = document.createElement('small');
    small.className = 'bc-from';
    small.textContent = note;
    holder.appendChild(small);
  }

  var scan = document.getElementById('bc-scan-run');
  if (scan) scan.onclick = function () {
    var url = (document.getElementById('bc-scan-url') || {}).value || '';
    if (!url.trim()) { say('Give the website address to read.'); return; }
    scan.disabled = true;
    say('Reading the site\u2026');
    post('/context-scan', {url: url.trim()}).then(function (data) {
      var result = (data.results || [])[0] || {};
      if (result.state !== 'complete') {
        say(result.reason || result.error || 'The site could not be read, so '
          + 'nothing was proposed.');
        return;
      }
      var filled = 0, kept = 0;
      (result.fields || []).forEach(function (item) {
        var input = field(item.name);
        if (!input) return;
        if (String(input.value || '').trim()) { kept += 1; return; }
        input.value = item.value;
        filled += 1;
        mark(input, (item.confidence === 'stated' ? 'From your site: \u201c'
          : 'Read off your site, not stated outright: \u201c')
          + item.quote + '\u201d');
      });
      var missed = (result.skipped || []).map(function (x) { return x.name; });
      say(filled + ' field' + (filled === 1 ? '' : 's') + ' filled in from '
        + ((result.page || {}).url || 'the site') + '. '
        + (kept ? kept + ' already had an answer and were left alone. ' : '')
        + (missed.length ? 'The site did not establish: ' + missed.join(', ')
           + '. ' : '')
        + 'Nothing is saved until you press save.');
    }).catch(function (e) { say(e.message); })
      .finally(function () { scan.disabled = false; });
  };

  var numbers = document.getElementById('bc-numbers-run');
  if (numbers) numbers.onclick = function () {
    numbers.disabled = true;
    say('Reading what this account actually recorded\u2026');
    post('/context-numbers', {}).then(function (data) {
      if (data.state !== 'complete') {
        say(data.reason || 'This account has no numbers of its own to offer.');
        return;
      }
      var filled = 0, kept = 0;
      [['target_cpa', data.target_cpa], ['max_cpc', data.max_cpc],
       ['min_cvr', data.min_cvr]].forEach(function (pair) {
        var input = field(pair[0]);
        if (!input || pair[1] === null || pair[1] === undefined) return;
        if (String(input.value || '').trim()) { kept += 1; return; }
        input.value = pair[1];
        filled += 1;
        mark(input, 'What this account recorded over the last ' + data.days
          + ' days. Not a target.');
      });
      say(filled + ' field' + (filled === 1 ? '' : 's') + ' filled from '
        + data.days + ' days of this account\u2019s own recorded performance'
        + (kept ? ', ' + kept + ' left alone because they already had an answer'
                : '') + '. ' + (data.unavailable ? data.unavailable + ' ' : '')
        + data.note);
    }).catch(function (e) { say(e.message); })
      .finally(function () { numbers.disabled = false; });
  };

  window.SeptemberBusinessContext = {open: open, close: close};
}());
