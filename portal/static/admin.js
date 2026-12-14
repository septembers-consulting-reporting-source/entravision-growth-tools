/* Round 146: the admin area's pages. A select marked data-ac-autosubmit sends
   its form (the per page choice, the filters), one row menu is open at a time
   and opens on screen (panels.js closes it, round 152a). Everything still works without this
   script: the forms keep their buttons. */
(function () {
  if (window.SeptAdmin) return;
  window.SeptAdmin = true;
  document.documentElement.classList.add('ac-js');
  document.addEventListener('change', function (e) {
    var s = e.target.closest && e.target.closest('select[data-ac-autosubmit]');
    if (!s || !s.form) return;
    var page = s.form.querySelector('input[name=page]');
    if (page) page.value = '1';
    if (s.form.requestSubmit) s.form.requestSubmit(); else s.form.submit();
  });
  function place(d) {
    var pop = d.querySelector('.ac-more-pop'), s = d.querySelector('summary');
    if (!pop || !s) return;
    var r = s.getBoundingClientRect(), w = Math.min(300, document.documentElement.clientWidth - 32);
    var left = Math.max(16, Math.min(r.right - w, document.documentElement.clientWidth - w - 16));
    pop.style.left = left + 'px';
    pop.style.top = (r.bottom + 6) + 'px';
    var h = pop.getBoundingClientRect().height;
    if (r.bottom + 6 + h > window.innerHeight - 8 && r.top - 6 - h > 8) pop.style.top = (r.top - 6 - h) + 'px';
  }
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (!d || !d.matches || !d.matches('details[data-ac-more]') || !d.open) return;
    document.querySelectorAll('details[data-ac-more][open]').forEach(function (o) { if (o !== d) o.open = false; });
    place(d);
  }, true);
  // Round 152a: Close, Escape and a click outside close a row menu through
  // the one shared script (panels.js), focus back on its button.
  // An open menu follows its row while the page (or the table's own box)
  // scrolls, and closes only once its row has left the screen. Closing on
  // any scroll shut it the moment a phone nudged the page.
  var ticking = false;
  function follow() {
    ticking = false;
    document.querySelectorAll('details[data-ac-more][open]').forEach(function (d) {
      var s = d.querySelector('summary'), r = s && s.getBoundingClientRect();
      if (!r || r.bottom < 0 || r.top > window.innerHeight) { d.open = false; return; }
      place(d);
    });
  }
  function soon() {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(follow);
  }
  document.addEventListener('scroll', soon, {passive: true, capture: true});
  window.addEventListener('resize', soon, {passive: true});
})();
