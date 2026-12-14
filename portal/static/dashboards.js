/* Round 145: Dashboards.
   Filters on every dashboard: the client search narrows the list as the
   person types, from two characters (Jefe, Oct 3, after the TapClicks
   eDashboard); with no script the search is a form and the clients are links.
   The list of dashboards: its search narrows the folders and dashboards on
   the page as the person types, the page size applies when chosen, and one
   menu or form opens at a time; panels.js closes them (round 152a). The
   share link selects itself. */
(function () {
  if (window.DashboardFilters) return;
  window.DashboardFilters = true;
  document.documentElement.classList.add('dash-js');
  var MIN = 2;

  function narrow(input) {
    var panel = input.closest('[data-dash-filters]');
    if (!panel) return;
    var needle = input.value.trim().toLowerCase();
    var items = panel.querySelectorAll('[data-dash-name]');
    var shown = 0;
    items.forEach(function (li) {
      var keep = needle.length < MIN || li.getAttribute('data-dash-name').indexOf(needle) !== -1;
      li.hidden = !keep;
      if (keep) shown += 1;
    });
    var hint = panel.querySelector('[data-dash-hint]');
    if (hint) {
      hint.textContent = needle.length >= MIN && !shown
        ? 'No client matches that search.'
        : 'Enter ' + MIN + ' or more characters to search.';
    }
  }

  function search(input) {
    var needle = input.value.trim().replace(/\s+/g, ' ').toLowerCase();
    document.querySelectorAll('[data-dash-item]').forEach(function (el) {
      el.hidden = needle.length > 0 && (el.getAttribute('data-dash-label') || '').indexOf(needle) === -1
        && (el.getAttribute('data-dash-description') || '').indexOf(needle) === -1;
    });
  }

  document.addEventListener('input', function (e) {
    var t = e.target;
    if (!t || !t.matches) return;
    if (t.matches('[data-dash-client-search]')) narrow(t);
    else if (t.matches('[data-dash-search]')) search(t);
  });
  document.addEventListener('change', function (e) {
    var t = e.target;
    if (t && t.matches && t.matches('[data-dash-autosubmit]') && t.form) {
      if (t.form.requestSubmit) t.form.requestSubmit();
      else t.form.submit();
    }
  });
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (!d || !d.matches || !d.open) return;
    if (d.matches('[data-dash-filters]')) {
      var input = d.querySelector('[data-dash-client-search]');
      if (input) setTimeout(function () { input.focus(); }, 0);
    }
    if (d.matches('[data-dash-pop]')) {
      // One menu or form at a time, apart from the one it sits in.
      document.querySelectorAll('[data-dash-pop][open]').forEach(function (other) {
        if (other !== d && !other.contains(d)) other.open = false;
      });
      var first = d.querySelector('input:not([type=hidden]), select');
      if (first && d.matches('.dash-pop')) setTimeout(function () { first.focus(); }, 0);
    }
  }, true);
  // Round 152a: Close, Cancel, Escape and a click outside close these panels
  // through the one shared script (panels.js), which returns focus to the
  // control that opened them.
  document.addEventListener('click', function (e) {
    if (e.target && e.target.matches && e.target.matches('[data-dash-share]')) e.target.select();
  });

  // Round 165: each dashboard's picture is its own layout with sample
  // figures; once the card is in view the page asks for the live picture
  // (real figures for a connected client) and swaps it in. A few at a time;
  // a picture that cannot be read keeps its sample.
  var queue = [], busy = 0, LIMIT = 3;
  function next() {
    while (busy < LIMIT && queue.length) load(queue.shift());
  }
  function load(el) {
    var url = el.getAttribute('data-dash-preview');
    if (!url || !window.fetch) return;
    busy += 1;
    fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.live || typeof d.svg !== 'string' || d.svg.indexOf('<svg') !== 0) return;
        el.innerHTML = d.svg;
        el.setAttribute('data-dash-live', '1');
        var foot = el.parentNode && el.parentNode.querySelector('.dash-open');
        if (foot && d.caption && !foot.querySelector('.dash-live')) {
          var s = document.createElement('small');
          s.className = 'dash-live';
          s.textContent = d.caption;
          foot.appendChild(s);
        }
      })
      .catch(function () {})
      .then(function () { busy -= 1; next(); });
  }
  function watch() {
    var els = document.querySelectorAll('[data-dash-preview]:not([data-dash-watched])');
    if (!els.length) return;
    if (!('IntersectionObserver' in window)) {
      els.forEach(function (el) { el.setAttribute('data-dash-watched', '1'); queue.push(el); });
      next();
      return;
    }
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        if (!en.isIntersecting) return;
        io.unobserve(en.target);
        queue.push(en.target);
      });
      next();
    }, { rootMargin: '120px 0px' });
    els.forEach(function (el) { el.setAttribute('data-dash-watched', '1'); io.observe(el); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch);
  else watch();
  // The script stays in the head across Turbo visits (review R165-1).
  document.addEventListener('turbo:load', watch);
  document.addEventListener('turbo:frame-load', watch);
})();
