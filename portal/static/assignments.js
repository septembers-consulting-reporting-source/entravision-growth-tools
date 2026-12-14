/* Assignments (round 129): the Assign to list, the New client popup, the
   selection and the bulk bar on a platform's Assignments page.
   Everything is bound once on the document, so a page Turbo swaps in works
   the same. Without this script every control still works: Assign to opens
   its own page, and the forms post as they are. */
(function () {
  if (window.__asBound) return;
  window.__asBound = true;
  var doc = document;
  doc.documentElement.classList.add('as-js');

  function data() {
    var el = doc.getElementById('as-data');
    if (!el) return null;
    try { return JSON.parse(el.textContent || '{}'); } catch (e) { return null; }
  }
  function norm(s) { return String(s || '').toLowerCase().replace(/\s+/g, ' ').trim(); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  // ------------------------------------------------------------ the picker
  var pop = null, state = null;

  function close() {
    if (pop) { pop.remove(); pop = null; }
    if (state && state.trigger) {
      state.trigger.setAttribute('aria-expanded', 'false');
      state.trigger.focus();
    }
    state = null;
  }

  function items(q) {
    var d = data() || {clients: []};
    var p = d.platform, from = state.from, sug = state.suggest;
    var want = norm(q), out = [{kind: 'new', label: 'New client'}];
    var first = [], rest = [];
    (d.clients || []).forEach(function (c) {
      if (want && norm(c.name).indexOf(want) < 0) return;
      var busy = (c.has || []).indexOf(p) >= 0 && c.slug !== from;
      // Round 130: a client that reads an account of this platform already
      // takes another one; it is offered with a note, never out of reach.
      var more = !busy && (c.reads || []).indexOf(p) >= 0 && c.slug !== from;
      var it = {kind: 'client', slug: c.slug, label: c.name, busy: busy, more: more, current: c.slug === from};
      (sug.indexOf(c.slug) >= 0 ? first : rest).push(it);
    });
    if (first.length) out.push({kind: 'head', label: 'Same website'});
    out = out.concat(first);
    if (first.length && rest.length) out.push({kind: 'head', label: 'Every client'});
    return out.concat(rest);
  }

  function draw() {
    var list = pop.querySelector('[role=listbox]');
    var q = pop.querySelector('input').value;
    var all = items(q), html = '', n = 0;
    state.options = [];
    all.forEach(function (it) {
      if (it.kind === 'head') { html += '<li class="as-pop-head" role="presentation">' + esc(it.label) + '</li>'; return; }
      var id = 'as-opt-' + (n++);
      var dis = it.busy || it.current;
      state.options.push({id: id, it: it, disabled: dis});
      html += '<li id="' + id + '" role="option" aria-disabled="' + (dis ? 'true' : 'false') + '" class="as-opt' +
        (it.kind === 'new' ? ' as-opt-new' : '') + (dis ? ' as-opt-off' : '') + '">' +
        (it.kind === 'new' ? '<span class="as-plus" aria-hidden="true">+</span>' : '') + esc(it.label) +
        (it.current ? ' <small>now</small>' : it.busy ? ' <small>reads one already</small>' :
          it.more ? ' <small>adds another account</small>' : '') + '</li>';
    });
    if (!state.options.length || (state.options.length === 1 && q)) {
      html += '<li class="as-pop-empty" role="presentation">No client has that name. Make it with New client.</li>';
    }
    list.innerHTML = html;
    state.active = -1;
    for (var i = 0; i < state.options.length; i++) {
      if (!state.options[i].disabled) { state.active = i; break; }
    }
    mark();
  }

  function mark() {
    var input = pop.querySelector('input');
    state.options.forEach(function (o, i) {
      var el = doc.getElementById(o.id);
      if (el) el.classList.toggle('on', i === state.active);
    });
    var cur = state.options[state.active];
    if (cur) {
      input.setAttribute('aria-activedescendant', cur.id);
      var el = doc.getElementById(cur.id);
      if (el && el.scrollIntoView) el.scrollIntoView({block: 'nearest'});
    } else input.removeAttribute('aria-activedescendant');
  }

  function move(step) {
    var n = state.options.length, i = state.active;
    for (var k = 0; k < n; k++) {
      i = (i + step + n) % n;
      if (!state.options[i].disabled) { state.active = i; break; }
    }
    mark();
  }

  function choose(o) {
    if (!o || o.disabled) return;
    var s = state;
    if (o.it.kind === 'new') { close(); openNew(s); return; }
    var f = doc.getElementById('as-do');
    if (!f) return;
    f.querySelector('[name=acct]').value = s.acct;
    f.querySelector('[name=to]').value = 'c:' + o.it.slug;
    f.querySelector('[name=from]').value = s.from || '';
    back(f);
    close();
    if (f.requestSubmit) f.requestSubmit(); else f.submit();
  }

  function back(form) {
    var b = form.querySelector('[name=back]');
    if (!b) { b = doc.createElement('input'); b.type = 'hidden'; b.name = 'back'; form.appendChild(b); }
    b.value = window.location.search || '';
  }

  function open(trigger) {
    close();
    state = {trigger: trigger, acct: trigger.getAttribute('data-acct') || '',
             name: trigger.getAttribute('data-name') || '', from: trigger.getAttribute('data-from') || '',
             suggest: (trigger.getAttribute('data-suggest') || '').split(',').filter(Boolean), options: [], active: -1};
    pop = doc.createElement('div');
    pop.className = 'as-pop';
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-label', 'Assign ' + state.name + ' to a client');
    pop.innerHTML = '<input type="text" role="combobox" aria-expanded="true" aria-autocomplete="list" ' +
      'aria-controls="as-pop-list" placeholder="Type a client name" autocomplete="off">' +
      '<ul id="as-pop-list" role="listbox"></ul>';
    doc.body.appendChild(pop);
    trigger.setAttribute('aria-expanded', 'true');
    draw();
    place(trigger);
    var input = pop.querySelector('input');
    input.addEventListener('input', draw);
    input.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); move(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
      else if (e.key === 'Enter') { e.preventDefault(); choose(state.options[state.active]); }
      else if (e.key === 'Escape') { e.preventDefault(); close(); }
      else if (e.key === 'Tab') { close(); }
    });
    pop.addEventListener('mousedown', function (e) { e.preventDefault(); });
    pop.addEventListener('click', function (e) {
      var li = e.target.closest ? e.target.closest('[role=option]') : null;
      if (!li || !state) return;
      var hit = null;
      state.options.forEach(function (o) { if (o.id === li.id) hit = o; });
      if (hit) choose(hit);
    });
    input.focus();
  }

  function place(trigger) {
    if (window.matchMedia && window.matchMedia('(max-width: 560px)').matches) {
      pop.classList.add('as-pop-sheet');
      return;
    }
    var r = trigger.getBoundingClientRect();
    var w = Math.max(280, r.width);
    var left = Math.min(r.left + window.scrollX, window.scrollX + doc.documentElement.clientWidth - w - 12);
    pop.style.width = w + 'px';
    pop.style.left = Math.max(12, left) + 'px';
    // Below the row when it fits, above it when the row is near the bottom.
    var h = pop.offsetHeight || 0, room = window.innerHeight - r.bottom;
    var up = h && room < h + 8 && r.top > room;
    pop.style.top = (up ? r.top + window.scrollY - h - 4 : r.bottom + window.scrollY + 4) + 'px';
  }

  // ------------------------------------------------------------ New client
  function openNew(s) {
    var dlg = doc.getElementById('as-new');
    if (!dlg) return;
    dlg.querySelector('[data-new-acct]').value = s.acct;
    dlg.querySelector('[data-new-from]').value = s.from || '';
    var name = dlg.querySelector('[data-new-name]');
    name.value = s.name;
    // Round 393: the popup is reused per account, so a vertical picked and
    // cancelled never carries over to the next account.
    var vert = dlg.querySelector('select[name=vertical]');
    if (vert) vert.value = '';
    var form = dlg.querySelector('form');
    back(form);
    if (dlg.showModal) dlg.showModal(); else dlg.setAttribute('open', '');
    name.focus();
    name.select();
  }

  doc.addEventListener('click', function (e) {
    var t = e.target;
    if (!t.closest) return;
    var pick = t.closest('[data-pick]');
    if (pick && data()) {
      e.preventDefault();
      open(pick);
      return;
    }
    if (pop && !t.closest('.as-pop')) close();
    var x = t.closest('[data-close]');
    if (x) {
      var dlg = x.closest('dialog');
      if (dlg) { e.preventDefault(); if (dlg.close) dlg.close(); else dlg.removeAttribute('open'); }
    }
    if (t.closest('[data-show-selected]')) {
      var btn = t.closest('[data-show-selected]');
      var on = btn.getAttribute('aria-pressed') !== 'true';
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.classList.toggle('on', on);
      doc.querySelectorAll('tr[data-acct]').forEach(function (tr) {
        var c = tr.querySelector('[data-row-check]');
        tr.hidden = on && !(c && c.checked);
      });
    }
  });

  doc.addEventListener('change', function (e) {
    var t = e.target;
    if (t.matches && t.matches('[data-user-toggle]')) {
      var box = t.closest('form').querySelector('[data-user-fields]');
      if (box) box.classList.toggle('on', t.checked);
      var email = box && box.querySelector('[name=user_email]');
      if (email) email.required = t.checked;
    }
    if (t.matches && t.matches('[data-logo-input]')) {
      var shown = t.closest('label') && t.closest('label').querySelector('[data-logo-name]');
      if (shown) shown.textContent = (t.files && t.files[0]) ? t.files[0].name : 'PNG, JPEG or WebP';
    }
    if (t.matches && t.matches('[data-all]')) {
      doc.querySelectorAll('tr[data-acct]:not([hidden]) [data-row-check]').forEach(function (c) { c.checked = t.checked; });
      count();
    }
    if (t.matches && t.matches('[data-row-check]')) count();
    if (t.matches && t.matches('[data-autosubmit]') && t.form) {
      if (t.form.requestSubmit) t.form.requestSubmit(); else t.form.submit();
    }
  });

  function count() {
    var n = doc.querySelectorAll('[data-row-check]:checked').length;
    doc.querySelectorAll('[data-selected-count]').forEach(function (el) { el.textContent = String(n); });
    var bulk = doc.querySelector('[data-bulk]');
    if (bulk) bulk.classList.toggle('on', n > 0);
    var all = doc.querySelector('[data-all]');
    var rows = doc.querySelectorAll('tr[data-acct]:not([hidden]) [data-row-check]');
    if (all) {
      var on = 0;
      rows.forEach(function (c) { if (c.checked) on++; });
      all.checked = rows.length > 0 && on === rows.length;
      all.indeterminate = on > 0 && on < rows.length;
    }
  }

  doc.addEventListener('submit', function (e) {
    var f = e.target;
    var ask = (e.submitter && e.submitter.getAttribute('data-confirm')) || f.getAttribute('data-confirm');
    if (ask && !window.confirm(ask)) { e.preventDefault(); return; }
    if (f.id === 'as-bulk' || f.classList.contains('as-un')) back(f);
  });

  doc.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && pop) close();
  });
  window.addEventListener('resize', function () { if (pop && state) place(state.trigger); });
  doc.addEventListener('turbo:before-render', close);
})();
