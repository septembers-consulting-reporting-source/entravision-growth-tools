/* September: Microsoft Manage write controls (round 241, dormant).
 *
 * Loaded only when the server rendered the review dialog (#ax-msw), which it
 * does only when msads_change.controls_on(client) and the person may change
 * ad accounts. The flow is Google Manage's (static/manage.js): prepare a plan
 * through /c/<slug>/studio/manage-change, show what the server answered, and
 * apply only with the approval token it returned, here with platform "msads".
 *
 * Every word a person reads comes from the server: the dialog's labels from
 * the page, the outcome from the answer (message, review, confirmed), and the
 * two fallbacks for a lost answer from the dialog's own data attributes.
 */
(function (g) {
  'use strict';
  if (g.SeptMsadsWrite) return;
  g.SeptMsadsWrite = true;

  var current = null;   /* {kind, id, parent, status, text, count} of the open row */
  var approval = null;
  var busy = false;
  /* Round 241 review: every open and Cancel starts a new generation; an
     answer from an older one is dropped, so row A's approval can never sit
     under row B's heading. */
  var gen = 0;

  function dlg() { return document.getElementById('ax-msw'); }
  function q(d, sel) { return d.querySelector(sel); }
  function all(d, sel) { return Array.prototype.slice.call(d.querySelectorAll(sel)); }

  function say(d, text) { q(d, '[data-msw-msg]').textContent = text || ''; }

  function reset(d) {
    approval = null;
    q(d, '[data-msw-review]').hidden = true;
    q(d, '[data-msw-lines]').textContent = '';
    q(d, '[data-msw-apply]').hidden = true;
    say(d, '');
  }

  function setBusy(d, on) {
    busy = on;
    all(d, '[data-msw-prepare],[data-msw-apply]').forEach(function (b) { b.disabled = on; });
  }

  /* The typed amount, or null when a comma is not a thousands separator
     ("12,50" is refused, never read as 1250). */
  function amount(d) {
    var raw = String(q(d, "input[name='amount']").value || '').replace(/[\s$€£]/g, '');
    if (raw.indexOf(',') < 0) return raw;
    return /^\d{1,3}(,\d{3})+(\.\d+)?$/.test(raw) ? raw.replace(/,/g, '') : null;
  }

  function plan(d) {
    var c = current, a = {kind: c.kind};
    if (c.kind === 'campaign_status') a.campaigns = [{id: c.id, status: c.status}];
    else if (c.kind === 'campaign_budget') a.campaigns = [{id: c.id, daily_budget: amount(d)}];
    else if (c.kind === 'ad_group_status') { a.campaign_id = c.parent; a.ad_groups = [{id: c.id, status: c.status}]; }
    else if (c.kind === 'keyword_bid') { a.ad_group_id = c.parent; a.keywords = [{id: c.id, bid: amount(d)}]; }
    /* Round 290: a conversion goal's counting, All or Unique, from the button. */
    else if (c.kind === 'goal_count_type') a.goals = [{id: c.id, count: c.count}];
    else if (c.kind === 'campaign_negatives' || c.kind === 'list_negatives') {
      /* Round 283: a list's own items go by the list id. */
      if (c.kind === 'list_negatives') a.list_id = c.parent; else a.campaign_id = c.parent;
      a.negatives = [{text: q(d, "input[name='text']").value, match: q(d, "select[name='match']").value}];
    }
    return {actions: [a]};
  }

  async function post(d, value) {
    var r = await fetch(d.dataset.mswEndpoint, {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRF-Token': d.dataset.mswCsrf},
      body: JSON.stringify(value)
    });
    var body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    return {ok: r.ok, body: body};
  }

  function open(b) {
    var d = dlg();
    if (!d) return;
    gen += 1;
    current = {kind: b.dataset.mswKind, id: b.dataset.mswId || '', parent: b.dataset.mswParent || '',
               status: b.dataset.mswStatus || '', text: b.dataset.mswText || '', count: b.dataset.mswCount || ''};
    q(d, '[data-msw-heading]').textContent = b.dataset.mswTitle || '';
    var ask = b.dataset.mswAsk || '';
    q(d, '[data-msw-amount]').hidden = !ask;
    q(d, '[data-msw-ask]').textContent = ask;
    q(d, "input[name='amount']").value = '';
    var neg = current.kind === 'campaign_negatives' || current.kind === 'list_negatives';
    all(d, '[data-msw-neg]').forEach(function (l) { l.hidden = !neg; });
    q(d, "input[name='text']").value = current.text;
    q(d, "select[name='match']").value = 'Exact';
    reset(d);
    setBusy(d, false);
    if (typeof d.showModal === 'function') { if (!d.open) d.showModal(); } else d.setAttribute('open', '');
    var first = ask ? q(d, "input[name='amount']") : neg ? q(d, "input[name='text']") : q(d, '[data-msw-prepare]');
    if (first) first.focus();
  }

  async function prepare(d) {
    if (!current || busy) return;
    reset(d);
    var p = plan(d), a = p.actions[0];
    if ((a.campaigns && a.campaigns[0].daily_budget === null) || (a.keywords && a.keywords[0].bid === null)) {
      say(d, d.dataset.mswComma);
      return;
    }
    var mine = ++gen;
    setBusy(d, true);
    try {
      var got = await post(d, {platform: 'msads', plan: p});
      if (mine !== gen) return;
      var out = got.body || {};
      if (got.ok && out.approval) {
        approval = out.approval;
        var ul = q(d, '[data-msw-lines]');
        (out.review || []).forEach(function (line) {
          var li = document.createElement('li'); li.textContent = line; ul.appendChild(li);
        });
        q(d, '[data-msw-review]').hidden = !(out.review || []).length;
        q(d, '[data-msw-apply]').hidden = false;
        say(d, out.message || '');
      } else {
        say(d, out.message || (out.compile && out.compile.error) || (out.msadsCheck && out.msadsCheck.error)
               || d.dataset.mswLostPrepare);
      }
    } catch (e) {
      if (mine === gen) say(d, d.dataset.mswLostPrepare);
    } finally {
      if (mine === gen) setBusy(d, false);
    }
  }

  async function apply(d) {
    if (!approval || busy) return;
    var token = approval;
    approval = null;   /* single use, as Google's: never sent twice from here */
    var mine = ++gen;
    setBusy(d, true);
    q(d, '[data-msw-apply]').hidden = true;
    try {
      var got = await post(d, {platform: 'msads', approval: token});
      if (mine !== gen) return;
      var out = got.body || {};
      /* Round 923: an answer that could not be read is the lost apply sentence, never a blank line. */
      say(d, got.ok ? (got.body ? (out.confirmed || out.message || '') : d.dataset.mswLostApply)
                    : (out.message || d.dataset.mswLostApply));
    } catch (e) {
      if (mine === gen) say(d, d.dataset.mswLostApply);
    } finally {
      if (mine === gen) setBusy(d, false);
    }
  }

  document.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-msw-open],[data-msw-apply],[data-msw-cancel]');
    if (!b) return;
    var d = dlg();
    if (!d) return;
    if (b.hasAttribute('data-msw-open')) { open(b); return; }
    if (b.hasAttribute('data-msw-apply')) { apply(d); return; }
    if (b.hasAttribute('data-msw-cancel')) { gen += 1; reset(d); current = null; d.close ? d.close() : d.removeAttribute('open'); }
  });

  document.addEventListener('submit', function (ev) {
    if (!ev.target.matches('[data-msw-form]')) return;
    ev.preventDefault();
    prepare(dlg());
  });

  /* A changed value is a new change: the earlier approval no longer fits it. */
  document.addEventListener('input', function (ev) {
    if (!ev.target.closest('[data-msw-form]')) return;
    var d = dlg();
    if (d && approval) reset(d);
  });
})(typeof window !== 'undefined' ? window : this);
