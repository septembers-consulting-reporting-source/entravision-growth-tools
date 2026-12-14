/* September -- Manage campaign (round 51, Jefe).
 *
 * An inline page, not a popup. Renders inside a mount element the server
 * embeds on /c/<slug>/manage. Opens on the picker with nine cards; picking
 * a card swaps the same page to that view. Every data view carries a filter,
 * click-to-sort headers, a column picker (grouped, Google-style), named
 * saved column sets you click to apply, and an X on every column to drop it.
 *
 * The API this page talks to lives at /c/<slug>/studio/manage-meta,
 * /studio/manage/<view>, and /studio/manage-columns. The server owns the
 * column registry, the drill-down scope validation, the query compile, and
 * the honesty (a failed read names its cause; a missing metric is a dash).
 */
(function (global) {
  'use strict';

  var esc = function (s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;',
              '"': '&quot;', "'": '&#39;'}[c];
    });
  };

  // Round 141: the fourteen check audit and its review queue are retired.
  // The Account audit door opens the Audit page (56 checks, a check score and
  // a money score, follow ups). Notes a person saved from the old audit stay
  // readable under Saved investigations, a door shown only while there are some.
  var VIEWS = [
    ['ads-audit', 'Account audit',
     '56 checks with a check score and a money score. Opens the Audit page.'],
    ['campaigns', 'Campaign view',
     'Every campaign in the account. Click a campaign to open its ad groups.'],
    ['adgroups', 'Ad group view',
     'Ad groups, account wide or scoped to the campaign you picked. Click one to open its keywords.'],
    ['keywords', 'Keywords',
     'Keywords, account wide or scoped by the drill down. Tick a keyword to open the search terms it matched.'],
    ['searchterms', 'Search Terms',
     'What people actually typed. Account level, or scoped to a campaign, an ad group, or one keyword.'],
    ['assets', 'Assets',
     'Live assets at the field type grain Google uses. Filter by type below.'],
    ['audience', 'Audience',
     'Audiences attached to ad groups, with their performance.'],
    ['neglists', 'Negative keyword lists',
     'Shared negative keyword lists on the account, how many keywords each holds, and how many campaigns use it.']
  ];
  var LABEL = {}; VIEWS.forEach(function (v) { LABEL[v[0]] = v[1]; });
  LABEL.queue = 'Saved investigations';
  var DATA_VIEWS = ['campaigns', 'adgroups', 'keywords', 'searchterms',
                    'assets', 'audience', 'neglists'];
  // Round 146: the dates are the one date control (static/date-control.js),
  // the same presets and range of your own as every page; the server
  // resolves them (manage_campaign.resolve_range).
  var RANGE_IDS = ['today', 'yesterday', '7', '14', '28', '30', '90', 'this_month', 'last_month'];
  function rangePresets() {
    var D = window.SeptDateControl;
    return RANGE_IDS.map(function (id) { return [id, (D && D.LABELS[id]) || id]; });
  }

  var mounted = new WeakSet();
  function mount(root, ctx) {
    if (!root) return;
    if (mounted.has(root)) return;
    mounted.add(root);
    root.dataset.mounted = '1';
    // Round 52 (Jefe): the ?open=<view> query param wins over the payload
    // openMode when they disagree, so a link straight into a data view lands
    // on that view. Anything unrecognized falls back to the picker.
    var qs = new URLSearchParams(window.location.search || '');
    var qOpen = qs.get('open');
    var initial = qOpen || ctx.openMode || 'manage';
    if (initial === 'ads-audit' || (initial !== 'manage' && !LABEL[initial])) initial = 'manage';
    var auditHref = '/c/' + encodeURIComponent(ctx.slug) + '/ads/gads/audit';
    var asked = window.SeptDateControl ? window.SeptDateControl.fromUrl(window.location.search, RANGE_IDS, '30')
                                       : {preset: '30', from: '', to: ''};
    var state = {
      mode: initial,
      range: asked.preset, from: asked.from, to: asked.to,
      meta: null, metaBusy: false, metaError: '',
      msg: '', msgError: false,
      chips: [],           /* Asset type chip selections. */
      byView: {}           /* Per view: cols, data, loading, filter, sort, scope, colsOpen, saveName. */
    };
    var api = makeApi(ctx.slug, ctx.csrf);
    var editor = null, changePlan = null, approval = null, changeBusy = false, changeMessage = '';
    // Round 1026 (circles audit Dec 5, rank 3): the server asked for a second yes.
    var needsConfirm = false;
    var queue = [], queueVersion = null, queueError = '', queueBusy = false;

    /* ---- per view state (columns, table, drill scope) ---- */
    function vs(v) {
      if (!state.byView[v]) {
        state.byView[v] = {cols: null, data: null, loading: false,
                           filter: '', sort: '', scope: null, scopeLabel: '',
                           colsOpen: false, saveName: ''};
      }
      return state.byView[v];
    }
    function cols(v) {
      var st = vs(v);
      if (st.cols) return st.cols.slice();
      var m = state.meta && state.meta.views && state.meta.views[v];
      var saved = state.meta && state.meta.saved && state.meta.saved[v];
      return (saved && saved.slice()) || (m ? (m.default || []).slice() : []);
    }
    function fmtCell(key, v) {
      if (v === null || v === undefined || v === '') return '—';
      var f = (state.meta && state.meta.formats && state.meta.formats[key]) || 'plain';
      if (f === 'rate') return (Number(v) * 100).toFixed(1) + '%';
      if (f === 'money') return Number(v).toLocaleString(undefined,
                                                        {maximumFractionDigits: 2});
      return esc(String(v));
    }

    /* ---- lifecycle ---- */
    async function ensureMeta() {
      if (state.meta || state.metaBusy) return;
      state.metaBusy = true; state.metaError = ''; render();
      try { state.meta = await api.meta(); }
      catch (err) { state.metaError = err.message; }
      state.metaBusy = false; render();
    }
    async function loadView(v) {
      var st = vs(v);
      var requestId = st.requestId = (st.requestId || 0) + 1;
      st.loading = true; render();
      var payload = {dateRange: state.range, columns: cols(v),
                     startDate: state.range === 'custom' ? state.from : '',
                     endDate: state.range === 'custom' ? state.to : '',
                     scope: st.scope || {}};
      if (v === 'assets') payload.chips = state.chips;
      try {
        var result = await api.view(v, payload);
        if (requestId !== st.requestId) return;
        if (!result || !['complete', 'unavailable'].includes(result.state)) throw new Error('The account view returned an invalid response. Reload to retry.');
        st.data = result;
      }
      catch (err) {
        if (requestId !== st.requestId) return;
        st.data = {state: 'unavailable', rows: [], columns: [],
                   error: err.message};
      }
      st.loading = false; render();
    }
    async function openView(v, scope, scopeLabel) {
      editor = null; approval = null; changePlan = null; needsConfirm = false;
      if (v === 'ads-audit' || v === 'audit') { if (ctx.agency !== false) window.location.assign(auditHref); return; }
      if (v === 'queue') { state.mode = v; render(); return; }
      var st = vs(v);
      if (scope !== undefined) { st.scope = scope; st.scopeLabel = scopeLabel || ''; st.data = null; }
      state.mode = v; await ensureMeta();
      if (!st.data && !st.loading) loadView(v);
      render();
    }
    function backToPicker() { state.mode = 'manage'; render(); }

    /* ---- rendering ---- */
    function render() {
      if (state.mode === 'queue') {
        root.innerHTML = '<section class="card mc-view">' + crumbs('queue') + '<h3>' + esc(LABEL.queue) + '</h3>'
          + '<p>Notes saved from the old fourteen check audit. The <a href="' + esc(auditHref) + '">Audit page</a> '
          + 'replaces it with 56 checks and their follow ups. Nothing here changes the account; remove a note when '
          + 'you are done with it.</p>'
          + (queueError ? '<p role="alert">' + esc(queueError) + '</p>' : '')
          + queue.map(function(q,i){var f=(q && q.finding) || {};return '<details><summary>' + esc(f.title) + ' · ' + esc(f.status) + '</summary><p>' + esc(f.action) + '</p><p>Observed: ' + esc(JSON.stringify(f.observed)) + '</p><p>Expected: ' + esc(JSON.stringify(f.expected)) + '</p><p>' + esc(f.source) + ' · ' + esc(f.observedAt) + '</p><button class="mc-btn" data-queue-index="' + i + '"' + (queueVersion===null||queueBusy?' disabled':'') + '>Remove</button></details>';}).join('')
          + (!queue.length && !queueError ? '<p>' + (queueVersion===null?'Reading saved investigations…':'No saved investigations.') + '</p>' : '') + '</section>';
        return;
      }
      if (state.mode === 'manage') return paintPicker();
      if (DATA_VIEWS.indexOf(state.mode) >= 0) return paintView(state.mode);
    }
    function paintPicker() {
      var cards = VIEWS.filter(function (row) {
        // The Audit page is the agency's: nobody else gets a door to it.
        return row[0] !== 'ads-audit' || ctx.agency !== false;
      }).map(function (row) {
        var m = row[0], label = row[1], desc = row[2];
        if (m === 'ads-audit') {
          return '<a class="mc-tile" href="' + esc(auditHref) + '">'
               + '<strong>' + esc(label) + '</strong>'
               + '<span class="muted">' + esc(desc) + '</span></a>';
        }
        return '<button type="button" class="mc-tile" data-mc-view="' + m + '">'
             + '<strong>' + esc(label) + '</strong>'
             + '<span class="muted">' + esc(desc) + '</span></button>';
      }).join('');
      if (queue.length) {
        cards += '<button type="button" class="mc-tile" data-mc-view="queue">'
               + '<strong>' + esc(LABEL.queue) + ' (' + queue.length + ')</strong>'
               + '<span class="muted">Notes saved from the old fourteen check audit. Read or remove them.</span></button>';
      }
      root.innerHTML = '<div class="card mc-picker">'
          + '<h3>Pick what to look at</h3>'
          + '<p class="muted">Explore your account and review changes on this page.</p>'
          + '<nav class="mc-grid" aria-label="Manage campaign views">' + cards + '</nav>'
          + '</div>';
    }
    function paintView(v) {
      var st = vs(v);
      var meta = state.meta && state.meta.views && state.meta.views[v];
      root.innerHTML = '<div class="card mc-view">'
          + crumbs(v) + toolbar(v)
          + (meta && meta.note ? '<div class="mc-note">' + esc(meta.note) + '</div>' : '')
          + savedSetsBar(v)
          + (v === 'neglists' ? '<button class="mc-btn mc-primary" data-new-list>Create negative list</button>' : '')
          + editorHtml()
          + (st.colsOpen ? paintColumnPicker(v) : '')
          + (v === 'assets' ? paintChips() : '')
          + statusBar()
          + paintBody(v)
          + '</div>';
    }
    function crumbs(v) {
      var parts = ['<button type="button" class="mc-crumb" data-mc-back>Manage campaign</button>'];
      var st = vs(v);
      if (st.scope && st.scopeLabel) {
        parts.push('<span class="mc-sep">/</span><span class="mc-scope">' + esc(st.scopeLabel) + '</span>');
      }
      parts.push('<span class="mc-sep">/</span><strong>' + esc(LABEL[v]) + '</strong>');
      return '<nav class="mc-crumbs">' + parts.join('') + '</nav>';
    }
    function toolbar(v) {
      var st = vs(v);
      var meta = state.meta && state.meta.views && state.meta.views[v];
      var showRange = (meta && v !== 'neglists');
      var scopeClear = st.scope ? '<button type="button" class="mc-btn" data-mc-clear-scope>Clear filter</button>' : '';
      return '<div class="mc-toolbar">'
          + '<input class="mc-filter" type="text" placeholder="Filter rows" value="' + esc(st.filter || '') + '" data-mc-filter>'
          + (showRange ? dateControl(st) : '')
          + '<button type="button" class="mc-btn" data-mc-cols>' + (st.colsOpen ? 'Hide columns' : 'Columns') + '</button>'
          + '<button type="button" class="mc-btn mc-primary" data-mc-reload>Reload</button>'
          + scopeClear + '</div>';
    }
    function dateControl(st) {
      var D = window.SeptDateControl;
      if (!D) return '';
      var w = st && st.data && st.data.window, custom = state.range === 'custom';
      return D.html({active: state.range, start: custom ? state.from : (w && w.start), end: custom ? state.to : (w && w.end),
        presets: rangePresets(), custom: {action: window.location.pathname, from: 'from', to: 'to'},
        href: function (id) {
          var u = new URL(window.location.href); u.searchParams.delete('from'); u.searchParams.delete('to');
          u.searchParams.set('range', id); return u.pathname + u.search;
        },
        sub: state.range === 'today' ? "today so far &middot; in the account's timezone" : undefined});
    }
    function setRange(change) {
      if (change.compare) return;
      state.range = change.preset; state.from = change.from || ''; state.to = change.to || '';
      try {
        var u = new URL(window.location.href);
        ['range', 'from', 'to'].forEach(function (k) { u.searchParams.delete(k); });
        if (state.range === 'custom') { u.searchParams.set('from', state.from); u.searchParams.set('to', state.to); }
        else if (state.range !== '30') { u.searchParams.set('range', state.range); }
        window.history.replaceState(window.history.state, '', u.pathname + u.search + u.hash);
      } catch (err) { /* the address is a convenience */ }
      var st = vs(state.mode); st.data = null;
      render(); loadView(state.mode);
    }
    function statusBar() {
      if (!state.msg) return '';
      return '<div class="mc-status ' + (state.msgError ? 'is-error' : 'is-ok') + '">' + esc(state.msg) + '</div>';
    }
    function savedSetsBar(v) {
      var sets = (state.meta && state.meta.sets && state.meta.sets[v]) || [];
      if (!sets.length) return '';
      var chips = sets.map(function (s) {
        return '<span class="mc-setchip">'
             + '<button type="button" class="mc-setchip-name" data-mc-apply-set="' + esc(s.name) + '">' + esc(s.name) + '</button>'
             + '<button type="button" class="mc-setchip-del" data-mc-delete-set="' + esc(s.name) + '" title="Delete this column set">×</button>'
             + '</span>';
      }).join('');
      return '<div class="mc-setbar"><span class="muted">Saved column sets:</span> ' + chips + '</div>';
    }
    function paintChips() {
      var chips = (state.meta && state.meta.chips) || [];
      var html = chips.map(function (c) {
        var on = state.chips.indexOf(c.key) >= 0;
        return '<button type="button" class="mc-chip' + (on ? ' is-on' : '') + '" data-mc-chip="' + c.key + '">' + esc(c.label) + '</button>';
      }).join('');
      return '<div class="mc-chips">' + html + '</div>';
    }
    function paintColumnPicker(v) {
      if (!state.meta) return '';
      var meta = state.meta.views[v];
      var chosen = cols(v);
      var chosenSet = {}; chosen.forEach(function (k) { chosenSet[k] = true; });
      var groups = {}; var order = [];
      meta.available.forEach(function (c) {
        if (c.lead) return;
        if (!groups[c.group]) { groups[c.group] = []; order.push(c.group); }
        groups[c.group].push(c);
      });
      var groupHtml = order.map(function (g) {
        var checks = groups[g].map(function (c) {
          return '<label class="mc-colpick"><input type="checkbox" data-mc-colcheck data-key="' + esc(c.key) + '" ' + (chosenSet[c.key] ? 'checked' : '') + '> ' + esc(c.label) + '</label>';
        }).join('');
        return '<details class="mc-colgroup" open><summary>' + esc(g) + '</summary><div class="mc-colgrid">' + checks + '</div></details>';
      }).join('');
      var orderHtml = chosen.map(function (k, i) {
        var c = (meta.available || []).filter(function (x) { return x.key === k; })[0];
        var label = c ? c.label : k;
        return '<li class="mc-orderrow">'
             + '<span class="mc-ordername">' + esc(label) + '</span>'
             + '<span class="mc-orderctrls">'
             +   '<button type="button" class="mc-btn mc-mini" data-mc-move="up" data-key="' + esc(k) + '"' + (i === 0 ? ' disabled' : '') + '>↑</button>'
             +   '<button type="button" class="mc-btn mc-mini" data-mc-move="down" data-key="' + esc(k) + '"' + (i === chosen.length - 1 ? ' disabled' : '') + '>↓</button>'
             +   '<button type="button" class="mc-btn mc-mini mc-danger" data-mc-remove-col data-key="' + esc(k) + '" title="Remove this column">×</button>'
             + '</span></li>';
      }).join('') || '<li class="muted">Nothing chosen yet.</li>';
      var st = vs(v);
      return '<div class="mc-cols">'
          + '<div class="mc-cols-head">'
          +   '<h4>Modify columns for ' + esc(LABEL[v].toLowerCase()) + '</h4>'
          +   '<div class="mc-cols-actions">'
          +     '<button type="button" class="mc-btn" data-mc-save-order>Save default order</button>'
          +     '<button type="button" class="mc-btn" data-mc-cols>Close</button>'
          +   '</div>'
          + '</div>'
          + '<div class="mc-cols-body">'
          +   '<div class="mc-cols-groups">'
          +     '<div class="mc-lead-note"><strong>' + esc(meta.leadLabel) + '</strong> is always shown first and cannot be removed.</div>'
          +     groupHtml
          +   '</div>'
          +   '<div class="mc-cols-order">'
          +     '<h5>Your columns <span class="muted">(order applies to the table below)</span></h5>'
          +     '<ol class="mc-orderlist">' + orderHtml + '</ol>'
          +     '<div class="mc-saveas">'
          +       '<input type="text" class="mc-saveas-input" placeholder="Name a saved set (for example: Weekly review)" value="' + esc(st.saveName || '') + '" data-mc-savename maxlength="80">'
          +       '<button type="button" class="mc-btn mc-primary" data-mc-save-set>Save set</button>'
          +     '</div>'
          +   '</div>'
          + '</div></div>';
    }
    function paintBody(v) {
      var st = vs(v);
      if (state.metaBusy || st.loading) return '<div class="mc-empty">Reading the account…</div>';
      if (state.metaError) return '<div class="mc-unavail"><strong>Setup could not load.</strong><p>' + esc(state.metaError) + '</p></div>';
      if (!st.data) return '<div class="mc-empty">'
          + '<p class="muted">Ready to read this view.</p>'
          + '<button type="button" class="mc-btn mc-primary" data-mc-reload>Load</button></div>';
      if (st.data.state !== 'complete') {
        return '<div class="mc-unavail"><strong>' + esc(LABEL[v]) + ' could not be read.</strong>'
            + '<p>' + esc(st.data.error || 'The account read did not complete.') + '</p>'
            + '<button type="button" class="mc-btn" data-mc-reload>Try again</button></div>';
      }
      return paintTable(v, st.data.columns || [], st.data.rows || []);
    }
    function paintTable(v, columns, rows) {
      var st = vs(v);
      var filter = (st.filter || '').trim().toLowerCase();
      var visible = filter ? rows.filter(function (r) {
        return Object.keys(r).some(function (k) {
          var val = r[k]; return String(val == null ? '' : val).toLowerCase().indexOf(filter) >= 0;
        });
      }) : rows.slice();
      var lead = (columns[0] || {}).key || 'name';
      var sort = st.sort || 'lead_asc', cut = sort.lastIndexOf('_');
      var sortKey = sort.slice(0,cut) || 'lead', sortDir = sort.slice(cut+1) || 'asc';
      var key = sortKey === 'lead' ? lead : sortKey;
      visible.sort(function (a, b) {
        var av = a[key], bv = b[key];
        if (av == null && bv == null) return 0;
        if (av == null) return 1;
        if (bv == null) return -1;
        var na = Number(av), nb = Number(bv);
        var cmp = (isNaN(na) || isNaN(nb)) ? String(av).localeCompare(String(bv)) : (na - nb);
        return sortDir === 'desc' ? -cmp : cmp;
      });
      var drillable = {campaigns: 'adgroups', adgroups: 'keywords', keywords: 'searchterms'}[v];
      var head = columns.map(function (c) {
        var thisKey = (c.key === lead) ? 'lead' : c.key;
        var arrow = sortKey === thisKey ? (sortDir === 'desc' ? ' ▾' : ' ▴') : '';
        return '<th><button type="button" class="mc-sortth" data-mc-sort="' + esc(c.key) + '">' + esc(c.label) + arrow + '</button></th>';
      }).join('');
      var body = visible.map(function (r) {
        return '<tr>' + columns.map(function (c) {
          var val = r[c.key];
          if (c.key === lead) return leadCell(v, drillable, r, val);
          return '<td>' + fmtCell(c.key, val) + '</td>';
        }).join('') + (v === 'searchterms' ? '<td><button class="mc-btn" data-term="' + esc(JSON.stringify({action:'add-keyword',adGroupId:r.adGroupId,text:r.term,matchType:'EXACT'})) + '">Add keyword</button><button class="mc-btn" data-term="' + esc(JSON.stringify({action:'exclude-term',adGroupId:r.adGroupId,text:r.term,matchType:'EXACT'})) + '">Exclude term</button></td>' : '') + '</tr>';
      }).join('');
      if (v === 'searchterms') head += '<th>Actions</th>';
      return '<div class="mc-tablewrap"><table class="mc-table"><thead><tr>' + head + '</tr></thead><tbody>' + (body || '<tr><td colspan="' + (columns.length+1) + '">No rows match this date range and filter.</td></tr>') + '</tbody></table></div>';
    }
    function leadCell(v, drillable, r, val) {
      var label = val == null ? '—' : String(val);
      if (v === 'neglists') return '<td><button class="mc-drilllink" data-list="' + esc(r.id) + '">' + esc(label) + '</button></td>';
      if (!drillable) return '<td>' + esc(label) + '</td>';
      if (v === 'keywords') {
        return '<td><label class="mc-drill"><input type="checkbox" data-mc-drill-kw data-id="' + esc(r.id || '') + '" data-adgroup="' + esc(r.adGroupId || '') + '" data-campaign="' + esc(r.campaignId || '') + '" data-label="' + esc(label) + '"> ' + esc(label) + '</label></td>';
      }
      if (v === 'campaigns') {
        return '<td><button type="button" class="mc-drilllink" data-mc-drill="adgroups" data-campaign="' + esc(r.id || '') + '" data-label="Campaign: ' + esc(label) + '">' + esc(label) + '</button></td>';
      }
      if (v === 'adgroups') {
        return '<td><button type="button" class="mc-drilllink" data-mc-drill="keywords" data-campaign="' + esc(r.campaignId || '') + '" data-adgroup="' + esc(r.id || '') + '" data-label="Ad group: ' + esc(label) + '">' + esc(label) + '</button></td>';
      }
      return '<td>' + esc(label) + '</td>';
    }

    function say(text, isError) {
      state.msg = text || '';
      state.msgError = !!isError;
      render();
    }

    function editorHtml() {
      var out = '';
      if (editor) {
        out += '<section class="mc-editor"><h3>' + esc(editor.name || 'Negative list') + '</h3>';
        if (editor.state !== 'complete') out += '<p role="alert">' + esc(editor.error || 'Reading list…') + '</p>';
        else {
          out += '<table class="mc-table"><thead><tr><th>Keyword</th><th>Match</th><th>Action</th></tr></thead><tbody>'
            + editor.criteria.map(function(c){return '<tr><td>' + esc((c.keyword||{}).text) + '</td><td>' + esc((c.keyword||{}).matchType) + '</td><td><button class="mc-btn" data-term="' + esc(JSON.stringify({action:'remove-negative',listId:editor.id,criterionId:c.criterionId})) + '">Remove</button></td></tr>';}).join('') + '</tbody></table>'
            + '<button class="mc-btn" data-add-negative>Add keyword to list</button><h4>Attached campaigns</h4>'
            + editor.attached.map(function(c){return '<p>' + esc(c.name) + ' <button class="mc-btn" data-term="' + esc(JSON.stringify({action:'detach-list',listId:editor.id,campaignId:c.id})) + '">Detach</button></p>';}).join('')
            + '<label>Campaign <select data-attach-campaign>' + editor.campaigns.filter(function(c){return !editor.attached.some(function(a){return String(a.id)===String(c.id);});}).map(function(c){return '<option value="' + esc(c.id) + '">' + esc(c.name) + '</option>';}).join('') + '</select></label><button class="mc-btn" data-attach-list>Attach campaign</button>';
        }
        out += '</section>';
      }
      if (changePlan) {
        var CHANGE_TITLES={'create-list':'New negative keyword list','add-negative':'Add negative keyword','remove-negative':'Remove negative keyword','attach-list':'Attach list to campaign','detach-list':'Detach list from campaign','add-keyword':'Add keyword','exclude-term':'Exclude search term','create-adgroup':'New ad group'};
        out += '<section class="mc-editor"><h3>' + esc(CHANGE_TITLES[changePlan.action] || 'Review change') + '</h3>';
        if (changePlan.action === 'create-list') out += '<label>List name <input data-change-field="name" maxlength="255" value="' + esc(changePlan.name || '') + '"></label>';
        if (['add-negative','add-keyword','exclude-term'].includes(changePlan.action)) out += '<label>Keyword <input data-change-field="text" maxlength="80" value="' + esc(changePlan.text || '') + '"></label><label>Match <select data-change-field="matchType">' + ['EXACT','PHRASE','BROAD'].map(function(m){return '<option' + (m===changePlan.matchType?' selected':'') + '>' + m + '</option>';}).join('') + '</select></label>';
        out += '<p>List: ' + esc(changePlan.listId || '—') + ' · Campaign: ' + esc(changePlan.campaignId || '—') + ' · Ad group: ' + esc(changePlan.adGroupId || '—') + '</p>'
          + '<p>Added positive keywords are created paused. Negative changes affect matching when applied.</p>'
          + '<p role="status">' + esc(changeMessage) + '</p>'
          + (needsConfirm ? '<button class="mc-btn" data-confirm-converted' + (changeBusy?' disabled':'') + '>Block them anyway</button> ' : '')
          + '<button class="mc-btn" data-validate-change' + (changeBusy?' disabled':'') + '>Validate with Google</button> '
          + '<button class="mc-btn mc-primary" data-apply-change' + (!approval||changeBusy?' disabled':'') + '>Apply reviewed change</button> '
          + '<button class="mc-btn" data-cancel-change' + (changeBusy?' disabled':'') + '>Cancel</button></section>';
      }
      return out;
    }
    root.addEventListener('input', function(e){
      if (e.target.hasAttribute('data-change-field') && changePlan) {
        changePlan[e.target.dataset.changeField] = e.target.value;
        approval = null; changeMessage = ''; needsConfirm = false;
        var b = root.querySelector('[data-apply-change]'); if(b)b.disabled=true;
      }
    });
    root.addEventListener('click', async function(e){
      var b=e.target.closest('[data-list],[data-term],[data-new-list],[data-add-negative],[data-attach-list],[data-validate-change],[data-confirm-converted],[data-apply-change],[data-cancel-change]');
      if(!b||changeBusy)return;
      try {
        if(b.hasAttribute('data-list')) { editor={state:'loading'};render();editor=await api.list(b.dataset.list);render();return; }
        if(b.hasAttribute('data-new-list'))changePlan={action:'create-list',name:''};
        else if(b.hasAttribute('data-term'))changePlan=JSON.parse(b.dataset.term);
        else if(b.hasAttribute('data-add-negative'))changePlan={action:'add-negative',listId:editor.id,text:'',matchType:'EXACT'};
        else if(b.hasAttribute('data-attach-list'))changePlan={action:'attach-list',listId:editor.id,campaignId:root.querySelector('[data-attach-campaign]').value};
        else if(b.hasAttribute('data-cancel-change'))changePlan=null;
        else if(b.hasAttribute('data-validate-change')||b.hasAttribute('data-confirm-converted')) {
          // Round 1026 (circles audit Dec 5, rank 3): the same prepare again, with the second yes.
          var ask={plan:changePlan};
          if(b.hasAttribute('data-confirm-converted'))ask.confirm_conversions=true;
          changeBusy=true;approval=null;needsConfirm=false;render();
          var out=await api.change(ask);
          approval=out.approval||null;
          needsConfirm=out.needsConfirm==='conversions';
          changeMessage='Compile: '+(out.compile.ok?'passed':'failed')+'. Google validation: '+(out.googleValidate.ok?'passed':out.googleValidate.attempted?'failed':'not run')+'. '+(out.compile.error||out.googleValidate.error||'Ready for your approval.');
          changeBusy=false;render();return;
        } else if(b.hasAttribute('data-apply-change')) {
          var token=approval;approval=null;changeBusy=true;render();
          var result=await api.change({approval:token});
          changeBusy=false;changePlan=null;changeMessage='';
          if(editor&&editor.id)editor=await api.list(editor.id);
          await loadView(state.mode);say('Change applied.',false);return;
        }
        approval=null;changeMessage='';needsConfirm=false;render();
      } catch(err){changeBusy=false;approval=null;needsConfirm=false;changeMessage=err.message;say(err.message,true);}
    });

    /* ---- events ---- */
    root.addEventListener('click', async function (e) {
      var b = e.target.closest('[data-mc-view], [data-mc-back], [data-mc-cols], [data-mc-reload], [data-mc-clear-scope], [data-mc-chip], [data-mc-drill], [data-mc-save-order], [data-mc-save-set], [data-mc-apply-set], [data-mc-delete-set], [data-mc-move], [data-mc-remove-col], [data-mc-sort]');
      if (!b) return;
      // The server rendered picker uses anchor tags so it works with no JS.
      // Once JS is mounted, intercept the click and switch in place.
      if (b.tagName === 'A') e.preventDefault();
      var v = state.mode;
      if (b.hasAttribute('data-mc-view')) return openView(b.getAttribute('data-mc-view'));
      if (b.hasAttribute('data-mc-back')) return backToPicker();
      if (b.hasAttribute('data-mc-cols')) { vs(v).colsOpen = !vs(v).colsOpen; render(); return; }
      if (b.hasAttribute('data-mc-reload')) { await ensureMeta(); return loadView(v); }
      if (b.hasAttribute('data-mc-clear-scope')) { vs(v).scope = null; vs(v).scopeLabel = ''; vs(v).data = null; render(); return loadView(v); }
      if (b.hasAttribute('data-mc-chip')) {
        var key = b.getAttribute('data-mc-chip');
        state.chips = state.chips.indexOf(key) >= 0
          ? state.chips.filter(function (x) { return x !== key; })
          : state.chips.concat([key]);
        return loadView(v);
      }
      if (b.hasAttribute('data-mc-drill')) {
        var next = b.getAttribute('data-mc-drill');
        var scope = next === 'adgroups'
          ? {campaignId: b.dataset.campaign}
          : {campaignId: b.dataset.campaign, adGroupId: b.dataset.adgroup};
        return openView(next, scope, b.dataset.label);
      }
      if (b.hasAttribute('data-mc-sort')) {
        var col = b.getAttribute('data-mc-sort');
        var st = vs(v);
        var leadK = (st.data && st.data.columns && st.data.columns[0] && st.data.columns[0].key) || 'name';
        var key = col === leadK ? 'lead' : col;
        var raw = st.sort || '', split = raw.lastIndexOf('_');
        var cur = [raw.slice(0,split), raw.slice(split+1)];
        st.sort = (cur[0] === key) ? (key + '_' + (cur[1] === 'asc' ? 'desc' : 'asc')) : (key + '_asc');
        render(); return;
      }
      if (b.hasAttribute('data-mc-move')) {
        var st = vs(v); var cur = cols(v);
        var k = b.getAttribute('data-key'); var at = cur.indexOf(k);
        var to = b.getAttribute('data-mc-move') === 'up' ? at - 1 : at + 1;
        if (at < 0 || to < 0 || to >= cur.length) return;
        var tmp = cur[at]; cur[at] = cur[to]; cur[to] = tmp;
        st.cols = cur; return loadView(v);
      }
      if (b.hasAttribute('data-mc-remove-col')) {
        var st = vs(v); var cur = cols(v);
        var k = b.getAttribute('data-key');
        st.cols = cur.filter(function (x) { return x !== k; });
        return loadView(v);
      }
      if (b.hasAttribute('data-mc-save-order')) {
        try {
          var out = await api.columns({view: v, columns: cols(v), ifVersion: state.meta.version});
          state.meta.version = out.version;
          state.meta.saved = state.meta.saved || {}; state.meta.saved[v] = out.columns || [];
          vs(v).cols = null;
          say('Default column order saved.', false);
          loadView(v);
        } catch (err) { say(err.unread ? err.message : 'Not saved: ' + err.message, true);   /* Round 923: never "Not saved" over an unread answer */ }
        return;
      }
      if (b.hasAttribute('data-mc-save-set')) {
        var name = (vs(v).saveName || '').trim();
        if (!name) { say('Name the set before saving.', true); return; }
        try {
          var out = await api.columns({view: v, columns: cols(v), saveAs: name, ifVersion: state.meta.version});
          state.meta.version = out.version;
          state.meta.sets = state.meta.sets || {}; state.meta.sets[v] = out.sets || [];
          vs(v).saveName = '';
          say('Saved "' + name + '".', false);
        } catch (err) { say(err.unread ? err.message : 'Not saved: ' + err.message, true);   /* Round 923: never "Not saved" over an unread answer */ }
        return;
      }
      if (b.hasAttribute('data-mc-apply-set')) {
        var name = b.getAttribute('data-mc-apply-set');
        var sets = (state.meta.sets && state.meta.sets[v]) || [];
        var picked = sets.filter(function (s) { return s.name === name; })[0];
        if (!picked) return;
        vs(v).cols = (picked.columns || []).slice();
        say('Applied "' + name + '".', false);
        loadView(v);
        return;
      }
      if (b.hasAttribute('data-mc-delete-set')) {
        var name = b.getAttribute('data-mc-delete-set');
        try {
          var out = await api.columns({view: v, deleteSet: name, ifVersion: state.meta.version});
          state.meta.version = out.version;
          state.meta.sets = state.meta.sets || {}; state.meta.sets[v] = out.sets || [];
          say('Deleted "' + name + '".', false);
        } catch (err) { say(err.unread ? err.message : 'Not deleted: ' + err.message, true); }
        return;
      }
    });

    root.addEventListener('input', function (e) {
      var el = e.target;
      if (el.hasAttribute && el.hasAttribute('data-mc-filter')) {
        var start = el.selectionStart, end = el.selectionEnd;
        vs(state.mode).filter = el.value; render();
        var next = root.querySelector('[data-mc-filter]');
        if (next) { next.focus(); if (start !== null) next.setSelectionRange(start, end); }
        return;
      }
      if (el.hasAttribute && el.hasAttribute('data-mc-savename')) { vs(state.mode).saveName = el.value; return; }
    });
    if (window.SeptDateControl) window.SeptDateControl.bind(root, setRange);
    root.addEventListener('change', function (e) {
      var el = e.target;
      if (el.hasAttribute && el.hasAttribute('data-mc-colcheck')) {
        var v = state.mode; var st = vs(v); var cur = cols(v);
        var key = el.getAttribute('data-key');
        if (el.checked) { if (cur.indexOf(key) < 0) cur.push(key); }
        else { cur = cur.filter(function (x) { return x !== key; }); }
        st.cols = cur; loadView(v); return;
      }
      if (el.hasAttribute && el.hasAttribute('data-mc-drill-kw')) {
        if (!el.checked) return;
        var scope = {keywordRef: el.dataset.adgroup + '~' + el.dataset.id};
        openView('searchterms', scope, 'Keyword: ' + el.dataset.label);
      }
    });

    /* ---- boot ---- */
    root.addEventListener('click', async function(e){
      var b = e.target.closest('[data-queue-index]');
      if (!b || queueBusy || queueVersion===null) return;
      if (state.mode!=='queue') return;
      var next = queue.slice(), i = Number(b.dataset.queueIndex);
      next.splice(i,1);
      queueBusy=true; render();
      try { var result=await api.queue({queue:next,ifVersion:queueVersion});queue=result.queue;queueVersion=result.version;queueError=''; }
      catch(err){queueError=err.message;}
      queueBusy=false;render();
    });
    api.queue().then(function(result){queue=result.queue||[];queueVersion=result.version;render();}).catch(function(err){queueError=err.unread?err.message:'Saved investigations could not be read: '+err.message;render();});
    // Load saved columns before requesting a direct-linked view.
    ensureMeta().then(function () {
      if (state.mode !== 'manage' && DATA_VIEWS.indexOf(state.mode) >= 0) loadView(state.mode);
      else render();
    });
  }

  function makeApi(slug, csrf) {
    var base = '/c/' + encodeURIComponent(slug) + '/studio';
    async function request(path, options) {
      options = options || {};
      var headers = Object.assign({'X-CSRF-Token': csrf, Accept: 'application/json'}, options.headers || {});
      var r = await fetch(base + path, {credentials: 'same-origin', headers: headers, method: options.method || 'GET', body: options.body});
      /* Round 923: an answer that is not JSON (a server error page, or the sign in page after a
         session ended) shows a plain sentence. A write never claims nothing changed. */
      var body; try { body = await r.json(); } catch (e) { body = undefined; }
      if (body === undefined) throw Object.assign(new Error(options.method && options.method !== 'GET'
        ? 'The answer could not be read. Reload the page to check before you try again.'
        : 'This could not be read just now. Try again in a minute.'), {unread: true});
      if (!r.ok) throw new Error((body && (body.error || body.message)) || ('September returned HTTP ' + r.status + '.'));
      return body;
    }
    function post(path, value) {
      return request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(value || {})});
    }
    return {
      meta: function () { return request('/manage-meta'); },
      queue: function (value) { return value ? post('/manage-queue', value) : request('/manage-queue'); },
      list: function (id) { return request('/manage-list/' + encodeURIComponent(id)); },
      change: function (value) { return post('/manage-change', value); },
      view: function (v, payload) { return post('/manage/' + encodeURIComponent(v), payload); },
      columns: function (payload) { return post('/manage-columns', payload); }
    };
  }

  global.SeptemberManage = {mount: mount};
  function bootManage() {
    var root = document.getElementById('manage-root'), data = document.getElementById('manage-data');
    if (!root || !data || mounted.has(root)) return;
    try { mount(root, JSON.parse(data.textContent)); }
    catch (err) { root.insertAdjacentHTML('beforeend', '<p role="alert">Manage could not start: ' + esc(err.message) + '</p>'); }
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', bootManage);
    document.addEventListener('turbo:render', bootManage);
    document.addEventListener('turbo:load', bootManage);
    bootManage();
  }
})(typeof window !== 'undefined' ? window : this);
