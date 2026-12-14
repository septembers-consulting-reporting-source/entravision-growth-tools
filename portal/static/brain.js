// Round 112: the Brain's only script. A button that starts server work says
// so and cannot be pressed twice (the server is replay safe anyway, Codex R01);
// everything else on the page is plain HTML and works without this file.
(function () {
  function wire(root) {
    root.querySelectorAll('.bn form').forEach(function (form) {
      if (form.dataset.bnWired) return;
      form.dataset.bnWired = '1';
      form.addEventListener('submit', function () {
        var b = form.querySelector('button[data-busy]');
        if (!b) return;
        // A refresh keeps the last briefing on screen, dated, until the new
        // one arrives (Codex answers): nothing blanks while the work runs.
        var act = form.querySelector("input[name='action']");
        if (act && act.value === 'refresh' && !document.querySelector('.bn-refreshing')) {
          var stamp = document.querySelector('.bn-stamp');
          var note = document.createElement('p');
          note.className = 'bn-busy bn-refreshing';
          note.setAttribute('role', 'status');
          note.textContent = 'Refreshing from the platforms. The briefing below stays until the new one is ready'
            + (stamp ? ' (' + stamp.textContent.trim() + ').' : '.');
          var main = document.querySelector('.bn-hero-main');
          if (main) main.appendChild(note);
        }
        b.dataset.label = b.textContent;
        b.textContent = b.getAttribute('data-busy') + '…';
        // Disabled after the submit is dispatched, so the value still posts.
        setTimeout(function () { b.disabled = true; }, 0);
      });
    });
  }
  // A link to a closed drawer opens it (not every browser does on its own).
  function openTarget() {
    var id = (location.hash || '').slice(1);
    var el = id && document.getElementById(id);
    if (el && el.tagName === 'DETAILS') { el.open = true; }
  }
  window.addEventListener('hashchange', openTarget);
  document.addEventListener('DOMContentLoaded', function () { wire(document); openTarget(); });
  document.addEventListener('turbo:load', function () { wire(document); openTarget(); });
  // Round 559: the fresh briefing arrives in its own frame; its forms are
  // wired the same way when it lands. Review N2: a drawer the person opened
  // and a value they typed while it was on its way stay as they were.
  var kept = null;
  // Codex C559-1 (round 577): several finding forms post to the same URL and
  // each has a field named reason, so a field is known by its form's action,
  // that form's own hidden fields (which action, which finding) and its name.
  // A typed value goes back only to that exact form. Review N577-1: the
  // page's own token rides in the form's action URL (the same in the held and
  // the fresh briefing); a hidden field named like a token is still left out,
  // in case a later form carries a rotating one.
  function fieldKey(el) {
    var form = el.form, parts = [];
    if (form) {
      form.querySelectorAll("input[type='hidden'][name]").forEach(function (h) {
        if (!/csrf|token/i.test(h.name)) parts.push(h.name + '=' + h.value);
      });
    }
    parts.sort();
    return JSON.stringify([(form && form.getAttribute('action')) || '', parts, el.name]);
  }
  // Round 668 (review N2): a link to a drawer (#learned) that arrives with the
  // briefing in its frame is scrolled to when it lands, since the browser
  // looked for it before it existed. Only then: a briefing replacing one that
  // already had it leaves the page where the person put it.
  var hadTarget = true;
  document.addEventListener('turbo:before-frame-render', function (e) {
    if (!e.target || e.target.id !== 'brain-live') return;
    var hash = (location.hash || '').slice(1);
    hadTarget = !hash || !!document.getElementById(hash);
    var f = e.target, open = [], typed = [];
    var all = f.querySelectorAll('details');
    all.forEach(function (d, i) { if (d.open) open.push(d.id ? '#' + d.id : i); });
    f.querySelectorAll('input[name], textarea[name], select[name]').forEach(function (el) {
      if (el.type === 'hidden' || el.type === 'submit') return;
      // Review N577-4: a ticked box (the acknowledgement) is kept as well.
      if (el.type === 'checkbox' || el.type === 'radio') {
        if (el.checked !== el.defaultChecked) typed.push([fieldKey(el) + '=' + el.value, el.checked, 'checked']);
      } else if (el.value !== el.defaultValue) typed.push([fieldKey(el), el.value]);
    });
    var active = document.activeElement && f.contains(document.activeElement) && document.activeElement.name
      ? fieldKey(document.activeElement) : '';
    kept = { open: open, typed: typed, active: active, count: all.length };
  });
  // Review R559-N4: when the fresh briefing cannot be fetched, the held one
  // stays on screen and its note says so, with a way to try again. Caught
  // before the workspace's own section error replaces the frame.
  window.addEventListener('turbo:frame-missing', function (e) {
    var f = e.target;
    if (!f || f.id !== 'brain-live') return;
    e.preventDefault();
    e.stopPropagation();
    f.removeAttribute('src');
    var note = f.querySelector('.bn-busy');
    if (note) {
      note.textContent = 'The fresh briefing could not be built just now, so this one stays. ';
      var a = document.createElement('a');
      a.href = location.pathname + location.search;
      a.textContent = 'Try again';
      a.setAttribute('data-turbo', 'false');
      note.appendChild(a);
    }
  }, true);
  document.addEventListener('turbo:frame-load', function (e) {
    if (!e.target || e.target.id !== 'brain-live') return;
    var f = e.target;
    if (kept) {
      var now = f.querySelectorAll('details');
      kept.open.forEach(function (k) {
        // A drawer with an id by its id; one without, by its place, only when
        // the fresh briefing has the same drawers.
        var d = typeof k === 'string' ? document.getElementById(k.slice(1)) : (now.length === kept.count ? now[k] : null);
        if (d && d.tagName === 'DETAILS') d.open = true;
      });
      f.querySelectorAll('input[name], textarea[name], select[name]').forEach(function (el) {
        if (el.type === 'hidden' || el.type === 'submit') return;
        var key = fieldKey(el), box = el.type === 'checkbox' || el.type === 'radio';
        kept.typed.forEach(function (t) {
          if (box && t[2] === 'checked' && t[0] === key + '=' + el.value) el.checked = t[1];
          else if (!box && t[2] !== 'checked' && t[0] === key) {
            // A select gets the value back only when the fresh one still offers it.
            if (el.tagName !== 'SELECT' || [].some.call(el.options, function (o) { return o.value === t[1]; })) el.value = t[1];
          }
        });
        if (kept.active && key === kept.active) el.focus({ preventScroll: true });
      });
      kept = null;
    }
    wire(f); openTarget();
    if (!hadTarget) {
      var spot = document.getElementById((location.hash || '').slice(1));
      if (spot && f.contains(spot)) { try { spot.scrollIntoView({block: 'start'}); } catch (err) { /* older engines */ } }
      hadTarget = true;
    }
  });
})();
