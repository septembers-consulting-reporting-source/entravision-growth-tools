/* Round 12: the prototype's interactions on the account surfaces.
   Queue category switching, the review-in-context drawer, campaign
   search/status filtering scoped to the rows actually rendered, and the
   toast. Server-rendered content only -- nothing here invents data. */
(function () {
  'use strict';

  let toastTimer = null;
  window.gxToast = function (text) {
    let el = document.getElementById('gx-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'gx-toast'; el.className = 'gx-toast'; el.setAttribute('role', 'status');
      document.body.append(el);
    }
    clearTimeout(toastTimer);
    el.textContent = text; el.hidden = false;
    toastTimer = setTimeout(() => { el.hidden = true; }, 5000);
  };

  function boot() {
    const gx = document.querySelector('.gx');
    if (!gx || gx.dataset.gxWired) return;
    gx.dataset.gxWired = '1';

    // Optimization queue: one category visible at a time.
    const qbtns = gx.querySelectorAll('[data-gx-queue]');
    qbtns.forEach(b => b.addEventListener('click', () => {
      qbtns.forEach(x => x.classList.toggle('on', x === b));
      gx.querySelectorAll('[data-gx-panel]').forEach(p => {
        p.hidden = p.dataset.gxPanel !== b.dataset.gxQueue;
      });
    }));

    // Review in context: the drawer renders the template beside the button.
    // Round 735: delegated (inspectClick below), so a button that arrives
    // later in a lazy frame (the Overview's pulse and sources) opens it too.

    // Round 14 (Growth workspace v3): the campaign workspace popup. A
    // campaign drill link opens the EXISTING campaign page as a fragment
    // (embed=1) inside a dialog over the table, so the viewer keeps their
    // filters and scroll. Every server-rendered control keeps working:
    // links and forms that stay on the campaign page re-fetch INTO the
    // dialog. No-JS and middle-click keep the full page.
    function campDialog() {
      let d = document.getElementById('gx-campaign');
      if (d) return d;
      d = document.createElement('dialog');
      d.className = 'gx-campaign'; d.id = 'gx-campaign';
      d.innerHTML =
        '<div class="gx-camp-head"><div><span class="label">Campaign workspace</span>' +
        '<h2 data-gx-camp-title>Campaign</h2></div>' +
        '<button type="button" class="gx-icon-btn" data-gx-camp-close aria-label="Close">&times;</button></div>' +
        '<nav class="gx-camp-nav" data-gx-camp-nav aria-label="Campaign sections"></nav>' +
        '<div class="gx-camp-body" data-gx-camp-body></div>';
      document.body.append(d);
      d.querySelector('[data-gx-camp-close]').addEventListener('click', () => d.close());
      d.addEventListener('close', () => {
        d.querySelector('[data-gx-camp-body]').innerHTML = '';
        d.querySelector('[data-gx-camp-nav]').innerHTML = '';
      });
      // Links inside the fragment that lead back to the campaign page
      // (lens, window, ad set scope, compare, section controls) stay in
      // the dialog; anything else navigates like a normal link.
      d.addEventListener('click', e => {
        const a = e.target.closest('a[href]');
        if (!a) return;
        const href = a.getAttribute('href') || '';
        if (href.includes('/campaign?') && !a.target) {
          e.preventDefault(); loadCamp(href, a.textContent.trim());
        }
      });
      return d;
    }

    function loadCamp(href, title) {
      const d = campDialog();
      const body = d.querySelector('[data-gx-camp-body]');
      const nav = d.querySelector('[data-gx-camp-nav]');
      if (title) d.querySelector('[data-gx-camp-title]').textContent = title;
      body.innerHTML = '<p class="gx-camp-loading">Loading the campaign workspace&hellip;</p>';
      nav.innerHTML = '';
      if (!d.open) d.showModal();
      const url = href + (href.includes('?') ? '&' : '?') + 'embed=1';
      fetch(url, {credentials: 'same-origin'})
        .then(r => { if (!r.ok) throw new Error(r.status); return r.text(); })
        .then(html => {
          body.innerHTML = html;
          const h1 = body.querySelector('h1');
          if (h1) d.querySelector('[data-gx-camp-title]').textContent = h1.textContent.trim();
          // Section pills from the fragment's own sections; scrolling,
          // never hiding -- everything stays readable and printable. The
          // fragment's own side rail is redundant inside the dialog.
          const marks = [...body.querySelectorAll('section.csec')].map(s =>
            [(s.querySelector('.csec-h') || {}).textContent || s.id, s]);
          if (marks.length) {
            nav.innerHTML = marks.map((m, i) =>
              `<button type="button"${i === 0 ? ' class="on"' : ''} data-i="${i}">${m[0]}</button>`).join('');
            nav.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
              nav.querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
              marks[+b.dataset.i][1].scrollIntoView({behavior: (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'), block: 'start'});
            }));
          }
        })
        .catch(() => {
          body.innerHTML = '<p class="gx-camp-loading">The campaign workspace did not ' +
            'answer; nothing to show. <a href="' + href.replace(/"/g, '&quot;') +
            '">Open it as its own page</a> instead.</p>';
        });
    }

    gx.addEventListener('click', e => {
      const a = e.target.closest('a.drill[href*="/campaign?"]');
      if (!a || e.metaKey || e.ctrlKey || e.shiftKey || a.target) return;
      e.preventDefault();
      loadCamp(a.getAttribute('href'), a.textContent.trim());
    });

    // Round 13 (Growth workspace v3): heat shading per numeric column on
    // report tables inside a [data-gx-heat] wrapper. Presentation only --
    // the shade is the value's share of the column's own range, computed
    // from the rendered cells; nothing is re-read or re-derived.
    gx.querySelectorAll('[data-gx-heat] table').forEach(table => {
      const rows = [...table.querySelectorAll('tbody tr, tr')].filter(
        tr => tr.querySelector('td'));
      if (rows.length < 3) return;
      const cols = Math.max(...rows.map(r => r.children.length));
      for (let col = 1; col < cols; col++) {
        const vals = rows.map(r => {
          const cell = r.children[col];
          if (!cell) return null;
          const t = cell.textContent.replace(/[,$% ]/g, '').trim();
          const m = t.match(/^-?\d+(\.\d+)?/);
          return m ? parseFloat(m[0]) : null;
        });
        const nums = vals.filter(v => v !== null);
        if (nums.length < 3 || nums.length < rows.length * 0.6) continue;
        const max = Math.max(...nums), min = Math.min(...nums);
        if (!(max > min)) continue;
        rows.forEach((r, i) => {
          const cell = r.children[col];
          if (!cell || vals[i] === null) return;
          const a = 0.05 + 0.22 * ((vals[i] - min) / (max - min));
          cell.style.background = `rgba(63,131,232,${a.toFixed(3)})`;
        });
      }
    });

    // Creative library: file-type filter over the rendered cards.
    const kind = gx.querySelector('[data-gx-kind]');
    if (kind) kind.addEventListener('change', () => {
      gx.querySelectorAll('.asset[data-kind]').forEach(a => {
        a.hidden = kind.value !== 'all' && a.dataset.kind !== kind.value;
      });
    });

    // Campaign search + status filter, scoped to the loaded rows.
    const search = gx.querySelector('#gx-campaign-search');
    const status = gx.querySelector('#gx-campaign-status');
    const table = gx.querySelector('[data-gx-campaigns] tbody')
      || gx.querySelector('[data-gx-campaigns]');
    if ((search || status) && table) {
      const empty = gx.querySelector('[data-gx-noresults]');
      const apply = () => {
        const q = (search && search.value || '').toLowerCase();
        const s = (status && status.value || 'all').toLowerCase();
        let shown = 0;
        table.querySelectorAll('tr').forEach(tr => {
          if (!tr.querySelector('td')) return;   // header rows stay
          const text = tr.textContent.toLowerCase();
          // Round 199: the search reads the campaign name, not the new cells.
          const name = ((tr.querySelector('.gx-campaign-name') || tr).textContent || '').toLowerCase();
          const hit = (!q || name.includes(q)) && (s === 'all' || (tr.dataset.status ? tr.dataset.status === s : text.includes(s)));  // round 198b: Microsoft says Active
          tr.hidden = !hit; if (hit) shown++;
        });
        if (empty) empty.hidden = shown > 0;
      };
      if (search) search.addEventListener('input', apply);
      if (status) status.addEventListener('change', apply);
    }
  }

  // Round 735: one listener for the whole document, added once per page
  // load of this script; it finds the drawer and the template at click time.
  function inspectClick(ev) {
    const t = ev.target;
    if (!t || !t.closest) return;
    const close = t.closest('#gx-inspect [data-gx-close]');
    if (close) { const d = document.getElementById('gx-inspect'); if (d) d.close(); return; }
    const b = t.closest('.gx [data-gx-inspect]');
    if (!b) return;
    const drawer = document.getElementById('gx-inspect');
    const tpl = document.getElementById(b.dataset.gxInspect);
    if (!drawer || !tpl) return;
    drawer.querySelector('[data-gx-title]').textContent = b.dataset.gxTitle || 'Finding';
    drawer.querySelector('.gx-drawer-body').innerHTML = tpl.innerHTML;
    drawer.showModal();
  }
  if (!window.__gxInspectWired) {
    window.__gxInspectWired = true;
    document.addEventListener('click', inspectClick);
  }

  document.addEventListener('turbo:load', boot);
  document.addEventListener('turbo:before-cache', () => {
    ['gx-inspect', 'gx-campaign'].forEach(id => {
      const d = document.getElementById(id);
      if (d && d.open) d.close();
      if (d && id === 'gx-campaign') d.remove();
    });
  });
  if (document.readyState !== 'loading') boot();
  else document.addEventListener('DOMContentLoaded', boot);
})();


// Round 201: the open follow up chip on the Performance tab's campaign rows.
// The follow ups arrive with the lazy changes frame as a JSON block; each
// row with a matching campaign id gets one chip linking to its follow up.
(function () {
  function chips(root) {
    var block = (root || document).querySelector('script[data-pv-followups]');
    if (!block) return;
    var map;
    try { map = JSON.parse(block.textContent || '{}'); } catch (e) { return; }
    // A reloaded frame replaces the chips rather than keeping stale ones.
    document.querySelectorAll('[data-gx-campaigns] .pv-fu').forEach(function (old) { old.remove(); });
    document.querySelectorAll('[data-gx-campaigns] tr[data-cid]').forEach(function (tr) {
      var hit = map[tr.getAttribute('data-cid')];
      var cell = tr.querySelector('td');
      if (!hit || !cell) return;
      var a = document.createElement('a');
      a.className = 'pv-fu';
      a.href = hit.href;
      a.title = hit.title || 'Open follow up';
      a.textContent = hit.n === 1 ? '1 open follow up' : hit.n + ' open follow ups';
      cell.appendChild(a);
    });
  }
  document.addEventListener('turbo:frame-load', function (ev) {
    if (ev.target && ev.target.id === 'pv-changes') chips(ev.target);
  });
  document.addEventListener('turbo:load', function () { chips(document); });
})();
