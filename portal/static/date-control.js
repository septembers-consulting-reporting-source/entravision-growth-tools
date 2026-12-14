/* Round 146: the one date control, for the pages drawn in the browser.

   Jefe, Oct 3 2026: "date selection the way that is set up in the google ads,
   meta, crm section needs to be how it set up across the board". The server
   draws the control with portal/date_control.py; Manage and Meta Manage draw
   theirs in the browser, so this draws the same markup from the same options
   (tests/test_round146.py renders both and compares them), and binds it.

   Loaded on every page, it also carries what the control needs wherever it
   is: a click outside closes the receipts and explanations drawn as
   disclosures (panels.js closes the control itself, round 152a), and a preset link marked
   data-dc-preserve keeps the reader's place on the page. */
(function () {
  if (window.SeptDateControl) return;
  var LABELS = {yesterday: 'Yesterday', '7': 'Last 7 days', '14': 'Last 14 days', '28': 'Last 28 days',
    '30': 'Last 30 days', '60': 'Last 60 days', '90': 'Last 90 days', this_month: 'This month', last_month: 'Last month',
    today: 'Today', all: 'All time', custom: 'Custom range'};
  var PRESETS = [['yesterday', 'Yesterday'], ['7', 'Last 7 days'], ['14', 'Last 14 days'], ['28', 'Last 28 days'],
    ['30', 'Last 30 days'], ['90', 'Last 90 days'], ['this_month', 'This month'], ['last_month', 'Last month']];
  var THROUGH_YESTERDAY = "through yesterday &middot; in the account's timezone";
  // date_control.caption: a range of your own is exactly the days chosen, so
  // its caption keeps only where the days are counted.
  var CLAUSES = ['through yesterday &middot; ', 'includes today &middot; '];
  function caption(sub, active) {
    if (active === 'custom') {
      for (var i = 0; i < CLAUSES.length; i++) if (sub.indexOf(CLAUSES[i]) === 0) return sub.slice(CLAUSES[i].length);
    }
    return sub;
  }
  // portal/panels.py CLOSE, the one Close on every panel (round 152a).
  var CLOSE = "<button type='button' class='panel-close' data-panel-close aria-label='Close'>" +
    "<span aria-hidden='true'>&times;</span><span class='panel-close-l'>Close</span></button>";
  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#x27;'}[c];
    });
  }
  function parts(iso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ''));
    return m ? {y: +m[1], m: +m[2], d: +m[3]} : null;
  }
  function day(p) { return MONTHS[p.m - 1] + ' ' + p.d; }
  function span(start, end) {
    var a = parts(start), b = parts(end);
    if (!a || !b) return '';
    if (start === end) return day(b) + ', ' + b.y;
    if (a.y !== b.y) return day(a) + ', ' + a.y + ' &ndash; ' + day(b) + ', ' + b.y;
    return day(a) + ' &ndash; ' + day(b) + ', ' + b.y;
  }

  /* The same options as date_control.render, with href(id) for each preset
     and dates as ISO strings. Rows carry data-dc-id (data-dc-compare for the
     comparison) so bind() can act on them without leaving the page. */
  function html(o) {
    var labels = {};
    (o.presets || []).forEach(function (p) { labels[p[0]] = p[1]; });
    var name = o.active === 'custom' ? 'Custom range' : (labels[o.active] || LABELS[o.active] || 'Custom range');
    var href = o.href || function () { return '#'; };
    var rows = (o.presets || []).map(function (p) {
      return "<a class='dp-row" + (p[0] === o.active ? ' active' : '') + "' href='" + esc(href(p[0])) +
        "' data-dc-id='" + esc(p[0]) + "'>" + esc(p[1]) + '</a>';
    }).join('');
    var custom = '';
    if (o.custom) {
      var c = o.custom, lo = c.min ? " min='" + esc(c.min) + "'" : '', hi = c.max ? " max='" + esc(c.max) + "'" : '';
      var hidden = (c.hidden || []).filter(function (h) { return h[1] !== '' && h[1] != null; }).map(function (h) {
        return "<input type='hidden' name='" + esc(h[0]) + "' value='" + esc(h[1]) + "'>";
      }).join('');
      custom = "<div class='dp-custom'><div class='dp-title'>Custom range</div><form method='get' action='" +
        esc(c.action || '') + "'>" + hidden +
        "<input type='date' name='" + esc(c.from || 'from') + "' value='" + esc(o.start || '') + "'" + lo + hi +
        " aria-label='From date' onclick='try{this.showPicker()}catch(e){}'>" +
        "<input type='date' name='" + esc(c.to || 'to') + "' value='" + esc(o.end || '') + "'" + lo + hi +
        " aria-label='To date' onclick='try{this.showPicker()}catch(e){}'>" +
        "<button class='rangego' type='submit'>Apply</button></form>" + (o.note || '') + '</div>';
    }
    var compare = '';
    if (o.compare) {
      var links = o.compare.links || {}, mode = o.compare.mode || 'prev';
      compare = "<div class='dp-compare'><div class='dp-title'>Compare</div>" +
        [['prev', 'Compare to prior period'], ['off', 'No comparison']].map(function (r) {
          return "<a class='dp-row" + (mode === r[0] ? ' active' : '') + "' href='" + esc(links[r[0]] || '#') +
            "' data-dc-compare='" + r[0] + "'>" + r[1] + '</a>';
        }).join('') + '</div>';
    }
    var scope = o.scope ? "<span class='dc-scope'>" + esc(o.scope) + '</span>' : '';
    return "<div class='rangebar' data-date-control data-dc-js" + (o.scope ? " data-dc-scope='" + esc(o.scope) + "'" : '') + '>' +
      "<details class='datectl' data-panel><summary>" + scope + "<span class='dc-name'>" + esc(name) + '</span>' +
      "<span class='dc-span'>" + span(o.start, o.end) + '</span>' +
      "<span class='dc-caret'>&#9662;</span></summary><div class='datepanel'>" +
      "<div class='dp-presets'>" + rows + '</div>' + custom + compare + CLOSE + '</div></details>' +
      (o.sub === '' ? '' : "<span class='dc-sub'>" + caption(o.sub == null ? THROUGH_YESTERDAY : o.sub, o.active) + '</span>') + '</div>';
  }

  function close(ctl) {
    var d = ctl && ctl.querySelector('details.datectl');
    if (d) d.open = false;
  }

  /* A control drawn by html() changes nothing on its own: bind calls
     onChange({preset}) for a preset, onChange({preset: 'custom', from, to})
     for the range of its own and onChange({compare}) for the comparison,
     then closes the panel. Returns a function that unbinds. */
  function bind(root, onChange) {
    function click(e) {
      var a = e.target.closest && e.target.closest('[data-dc-js] a.dp-row');
      if (!a || !root.contains(a)) return;
      e.preventDefault();
      close(a.closest('[data-date-control]'));
      if (a.dataset.dcCompare) onChange({compare: a.dataset.dcCompare});
      else onChange({preset: a.dataset.dcId});
    }
    function submit(e) {
      var f = e.target.closest && e.target.closest('[data-dc-js] form');
      if (!f || !root.contains(f)) return;
      e.preventDefault();
      if (refuse(f)) return;
      var dates = f.querySelectorAll('input[type=date]');
      close(f.closest('[data-date-control]'));
      onChange({preset: 'custom', from: dates[0].value, to: dates[1].value});
    }
    root.addEventListener('click', click);
    root.addEventListener('submit', submit);
    return function () { root.removeEventListener('click', click); root.removeEventListener('submit', submit); };
  }

  /* Round 146b (Codex, round 146 review): a range of your own says what is
     wrong the same way in every control, drawn by the server or in the
     browser. A missing date or a range that runs backwards is refused in the
     form with a sentence on the date to fix (refuse returns true), and
     correcting either date releases it: a range error belongs to both dates,
     and one left on the end kept Apply blocked after the start was
     corrected. */
  function refuse(f) {
    var dates = f.querySelectorAll('input[type=date]'), from = dates[0] && dates[0].value, to = dates[1] && dates[1].value;
    if (from && to && from <= to) return false;
    var bad = dates[!from ? 0 : 1];
    if (bad && bad.setCustomValidity) {
      bad.setCustomValidity(!from || !to ? 'Choose both dates.' : 'The first date comes before the second.');
      bad.reportValidity();
    }
    return true;
  }
  function release(e) {
    var date = e.target.closest && e.target.closest('[data-date-control] input[type=date]');
    if (!date || !date.form) return;
    date.form.querySelectorAll('input[type=date]').forEach(function (d) { d.setCustomValidity(''); });
  }
  document.addEventListener('input', release);
  document.addEventListener('change', release);
  // The controls the server draws send their form as an ordinary visit; a
  // range that cannot be read is held here instead of falling back to the
  // default dates without a word. Capture before Turbo frame listeners can
  // consume the event and start a request; all controls share this gate.
  document.addEventListener('submit', function (e) {
    var f = e.target.closest && e.target.closest('[data-date-control] form');
    if (!f) return;
    if (refuse(f)) e.preventDefault();
  }, true);

  /* A preset id from a page's own address (?range=, ?from=&to=), so a Manage
     link can carry its dates like every server drawn page. */
  function fromUrl(search, ids, fallback) {
    var q = new URLSearchParams(search || '');
    var from = q.get('from'), to = q.get('to');
    if (parts(from) && parts(to) && from <= to) return {preset: 'custom', from: from, to: to};
    var r = q.get('range');
    return {preset: ids.indexOf(r) >= 0 ? r : fallback, from: '', to: ''};
  }

  if (!window.septCloseDisclosures) {
    window.septCloseDisclosures = true;
    document.addEventListener('click', function (e) {
      if (e.target.closest && e.target.closest('.ws-inspector')) return;
      document.querySelectorAll('details.rcpt[open],details.cgd[open]').forEach(function (d) {
        if (!d.contains(e.target)) d.removeAttribute('open');
      });
    });
  }
  /* A control at the right of a page head opens its panel leftwards when
     the panel would leave the screen, never pushing the page sideways. */
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (!d || !d.matches || !d.matches('details.datectl') || !d.open) return;
    var panel = d.querySelector('.datepanel');
    if (!panel) return;
    panel.classList.remove('dp-right');
    var box = panel.getBoundingClientRect(), room = document.documentElement.clientWidth;
    if (box.right > room - 8) panel.classList.add('dp-right');
  }, true);
  // Round 152a: Close, Escape and a click outside close the panel through
  // the one shared script (panels.js), focus back on its button.
  /* A control inside a section frame whose dates live in the page's own
     address (data-dc-qp="crwin,crs,cre"): a preset sets the first and drops
     the other two, a range of your own sets the other two, and the page is
     visited again where the reader is. */
  function qpVisit(ctl, change) {
    var names = (ctl.dataset.dcQp || '').split(','), u = new URL(location.href);
    change(u.searchParams, names);
    close(ctl);
    if (window.September && window.September.visit) window.September.visit(u, {preserveScroll: true});
    else location.assign(u);
  }
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('[data-dc-qp] a.dp-row[data-dc-id]');
    if (!a || e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    qpVisit(a.closest('[data-dc-qp]'), function (q, n) { q.set(n[0], a.dataset.dcId); q.delete(n[1]); q.delete(n[2]); });
  });
  document.addEventListener('submit', function (e) {
    var f = e.target.closest && e.target.closest('[data-dc-qp] form');
    // The shared check above runs first (it is registered first, also in the
    // capture phase) and has already held a range it cannot read.
    if (!f || e.defaultPrevented) return;
    e.preventDefault();
    var d = f.querySelectorAll('input[type=date]'), from = d[0].value, to = d[1].value;
    qpVisit(f.closest('[data-dc-qp]'), function (q, n) { q.set(n[1], from); q.set(n[2], to); });
  }, true);
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[data-dc-preserve]');
    if (!a || e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (!window.September || !window.September.visit) return;
    e.preventDefault();
    close(a.closest('[data-date-control]'));
    window.September.visit(a.href, {preserveScroll: true});
  });

  window.SeptDateControl = {html: html, bind: bind, span: span, fromUrl: fromUrl, PRESETS: PRESETS, LABELS: LABELS,
    THROUGH_YESTERDAY: THROUGH_YESTERDAY};
})();
