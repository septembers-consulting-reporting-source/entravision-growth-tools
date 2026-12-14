/* Round 157 (docket 6b, slice 1): the Report Studio editor.

   A report is a deck of fixed size 16:9 pages (1280 x 720 units). This
   script loads the report's model (GET .../model), draws the page list on
   the left, the page on a canvas in the middle and the settings on the
   right, and saves the draft with a PUT of {revision, report} about 1.5 s
   after the last change and when the page is hidden. Save also records a
   version ({revision, report, version: true}). A stale revision (409) stops
   autosaving and says so; the last change stays on screen.

   Every pop up here is a shared panel (data-panel, panels.js): a visible
   Close, Escape, a tap outside, focus back to its opener.

   Round 159 (slice 2): Add widget (Data widgets, Other widgets, Templates),
   Edit widget (the dashboards' own editor, report-builder.js hosted), Real
   or Sample data (Real reads POST .../data for the page's widgets with the
   report's dates, compare and report filter, drawn by the dashboards'
   engine; a failed read shows the engine's words), the one date control
   (date-control.js) and the report filter. */
(function () {
  'use strict';
  if (window.SeptReportEditor) return;

  var UNDO_MAX = 80;
  var SAVE_DELAY = 1500;
  var CONFLICT = 'This report changed somewhere else. Reload to get the latest; your last change is kept here until you do.';
  // Round 925: a save whose answer could not be read. If it did land, the next save shows CONFLICT.
  var UNCONFIRMED = 'The last save could not be confirmed. Your change is still here; if you were signed out, sign in again in a new tab, then your next change saves it.';
  // Round 929: the save got no answer at all (the connection dropped or the network is off).
  var NO_ANSWER = 'The last save got no answer. Your change is still here; it saves again with your next change.';
  // The server's own rule (report_studio.IMAGE_URL_RE): letters or digits at each end of a host label, a
  // last label of letters (no IP literal), never localhost, no control, invisible or direction character.
  var URL_RE = /^https:\/\/(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}(?::[0-9]{1,5})?(?:[\/?#][^\s"'<>`\\\x00-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]*)?$/;
  function urlOk(u) {
    if (!URL_RE.test(u) || u.length > 1000) return false;
    var host = u.slice(8).split(/[\/?#:]/)[0].toLowerCase();
    return host !== 'localhost.localdomain' && !/(^|\.)localhost$/.test(host);
  }
  // Chromium refuses a keepalive request body over 64 KiB; under this a save outlives the page.
  var KEEPALIVE_MAX = 60000;
  function bytes(s) {
    try { return new TextEncoder().encode(s).length; } catch (e) { return unescape(encodeURIComponent(s)).length; }
  }
  var HEX = /^#[0-9a-fA-F]{6}$/;
  var TYPE_LABEL = { text: 'Text', variable: 'Variable', image: 'Image', shape: 'Shape' };
  var SHAPE_LABEL = { rect: 'Rectangle', ellipse: 'Ellipse', line: 'Line' };
  var STYLE = { header: true, title: true, source_icon: true, font_size: 14, palette: [] };

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function clone(x) { return JSON.parse(JSON.stringify(x)); }
  function newId() {
    var s = '';
    for (var i = 0; i < 8; i++) s += '0123456789abcdef'[Math.floor(Math.random() * 16)];
    return s;
  }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function closePanel(p) {
    if (!p) return;
    if (window.SeptPanels && window.SeptPanels.close) window.SeptPanels.close(p, false);
    else if (p.tagName === 'DETAILS') p.open = false;
  }
  function popup(cls, label, inner, attrs) {
    // A shared panel: a <details> its summary opens, with a visible Close.
    return '<details class="rse-pop ' + cls + '" data-panel' + (attrs || '') + '><summary class="btn ghost">' + label +
      '</summary><div class="rse-pop-body">' + inner +
      '<div class="rse-pop-foot"><button type="button" class="btn ghost" data-panel-close>Close</button></div></div></details>';
  }

  function start(root) {
    var conf = {};
    try { conf = JSON.parse(root.getAttribute('data-conf') || '{}'); } catch (e) { conf = {}; }
    var W = (conf.limits && conf.limits.width) || 1280, H = (conf.limits && conf.limits.height) || 720;
    var MAX_PAGES = (conf.limits && conf.limits.pages) || 30, MAX_ELS = (conf.limits && conf.limits.elements) || 60;
    var MAX_TEXT = (conf.limits && conf.limits.text) || 2000;
    var KINDS = conf.kinds || {};
    var VARS = conf.variables || { client_name: 'Client name', agency_name: 'Agency name', date_range: 'Date range' };
    var PALETTE = (conf.palette || []).filter(function (c) { return HEX.test(c); });

    var st = {
      model: null, revision: 0, page: 0, sel: '', undo: [], redo: [], lastTag: '',
      view: { grid: false, outlines: true, fit: true }, scale: 1,
      timer: null, inflight: false, again: false, againVersion: false, conflict: false, dirty: false, seq: 0,
      status: 'saved', versions: [],
      // Round 159: Real or Sample data, results read for the page, the Add
      // widget panel's tab and its template search.
      mode: conf.real && conf.real.ok ? 'real' : 'sample', results: {}, pending: {},
      addTab: 'data', lib: { q: '', source: '', type: '', items: null, error: '', sources: [], types: [] }
    };
    var REAL = conf.real || { ok: false, why: '' };
    var CHOICES = conf.choices || { data: [], other: [] };
    var RANGES = conf.ranges || [];
    var OPS = conf.filter_ops || [];
    var DATA0 = { range: '30', start: '', end: '', compare: true, filters: [] };
    var FAILED = 'This source could not be read. Reconnect or retry; no zero values have been substituted.';
    var builder = null;
    var READ_DELAY = typeof conf.read_delay === 'number' ? conf.read_delay : 150;

    // ---------------------------------------------------------------- the frame
    root.innerHTML =
      '<div class="rse-top">' +
        '<a class="rse-back" href="' + esc(conf.view || conf.list || '#') + '" aria-label="Back to the report">' +
          '<svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true"><path d="M12.5 4 6.5 10l6 6" fill="none" stroke="currentColor" stroke-width="2"/></svg></a>' +
        '<label class="rse-title"><span class="dash-sr">Report title</span><input data-rse-title maxlength="80" autocomplete="off"></label>' +
        '<div class="rse-data" role="group" aria-label="Data shown">' +
          '<button type="button" class="rse-seg" data-rse-data="sample" aria-pressed="' + (st.mode === 'sample') + '">Sample data</button>' +
          '<button type="button" class="rse-seg" data-rse-data="real" aria-pressed="' + (st.mode === 'real') + '">Real data</button></div>' +
        '<span class="rse-status" role="status" aria-live="polite" data-rse-status>Saved</span>' +
        '<button type="button" class="btn" data-rse-save>Save</button>' +
      '</div>' +
      '<p class="cd-note rse-datanote" data-rse-datanote' + (REAL.ok ? ' hidden' : '') + '>' + esc(REAL.why || '') + '</p>' +
      // Round 159: the report's dates, compare and report filter.
      '<div class="rse-tools rse-datatools" role="toolbar" aria-label="Report dates and filter">' +
        // The one date control (date-control.js, round 146): presets, a range
        // of its own and Compare to prior period, as on every dashboard.
        '<span class="rse-dates" data-rse-dates></span>' +
        popup('rse-pop-filter', 'Report filter', '<p class="rse-pop-head">Report filter</p>' +
          '<p class="cd-note">Every widget reads only rows that match all of these rules.</p>' +
          '<ol class="rse-rules" data-rse-rules></ol>' +
          '<div class="rse-rule-new"><label>Field <select data-rse-f-field></select></label>' +
          '<label>Rule <select data-rse-f-op>' + OPS.map(function (o) { return '<option value="' + esc(o[0]) + '">' + esc(o[1]) + '</option>'; }).join('') + '</select></label>' +
          '<label>Value <input data-rse-f-value maxlength="200"></label>' +
          '<p class="rse-err" data-rse-f-err hidden></p>' +
          '<button type="button" class="btn" data-rse-f-add>Add rule</button></div>', ' data-rse-filterpop') +
      '</div>' +
      '<p class="cd-note bad" role="alert" data-rse-alert hidden></p>' +
      '<div class="rse-tools" role="toolbar" aria-label="Editing tools">' +
        '<button type="button" class="btn ghost rse-phone" data-panel-opener aria-controls="rse-pages" aria-expanded="false" data-rse-open="pages">Pages</button>' +
        '<button type="button" class="btn ghost" data-rse-undo aria-label="Undo" title="Undo">Undo</button>' +
        '<button type="button" class="btn ghost" data-rse-redo aria-label="Redo" title="Redo">Redo</button>' +
        '<span class="rse-sep" aria-hidden="true"></span>' +
        '<button type="button" class="btn ghost" data-rse-add-widget data-panel-opener aria-controls="rse-addw" aria-expanded="false" aria-haspopup="dialog">Widget</button>' +
        '<button type="button" class="btn ghost" data-rse-add-text>Text</button>' +
        popup('rse-pop-var', 'Variable', '<p class="rse-pop-head">Add a variable</p>' +
          Object.keys(VARS).map(function (k) {
            return '<button type="button" class="btn ghost" data-rse-add-var="' + esc(k) + '">' + esc(VARS[k]) + '</button>';
          }).join(''), ' data-rse-varpop') +
        popup('rse-pop-img', 'Image', '<p class="rse-pop-head">Add an image by its address</p>' +
          '<label>Address <input type="url" data-rse-img-url placeholder="https://" maxlength="1000"></label>' +
          '<label>Description <input data-rse-img-alt maxlength="160"></label>' +
          '<p class="rse-err" data-rse-img-err hidden></p>' +
          '<button type="button" class="btn" data-rse-add-img>Add the image</button>', ' data-rse-imgpop') +
        popup('rse-pop-shape', 'Shape', '<p class="rse-pop-head">Add a shape</p>' +
          '<label>Fill <input type="color" data-rse-shape-fill value="#E5E7EB"></label>' +
          '<label>Line <input type="color" data-rse-shape-stroke value="#9CA3AF"></label>' +
          '<div class="rse-row">' + ['rect', 'ellipse', 'line'].map(function (k) {
            return '<button type="button" class="btn ghost" data-rse-add-shape="' + k + '">' + SHAPE_LABEL[k] + '</button>';
          }).join('') + '</div>', ' data-rse-shapepop') +
        '<span class="rse-sep" aria-hidden="true"></span>' +
        '<button type="button" class="btn ghost" data-rse-prev aria-label="Previous page">&lsaquo;</button>' +
        '<span class="rse-pageof" data-rse-pageof></span>' +
        '<button type="button" class="btn ghost" data-rse-next aria-label="Next page">&rsaquo;</button>' +
        popup('rse-pop-view', 'View', '<p class="rse-pop-head">View</p>' +
          '<label class="rse-check"><input type="checkbox" data-rse-view="grid"> Grid</label>' +
          '<label class="rse-check"><input type="checkbox" data-rse-view="outlines" checked> Outlines</label>' +
          '<label class="rse-check"><input type="checkbox" data-rse-view="fit" checked> Fit to window</label>', ' data-rse-viewpop') +
        '<button type="button" class="btn ghost rse-phone" data-panel-opener aria-controls="rse-side" aria-expanded="false" data-rse-open="side">Settings</button>' +
      '</div>' +
      '<div class="rse-body">' +
        '<aside class="rse-pages" id="rse-pages" data-panel aria-label="Pages" hidden>' +
          '<div class="rse-panel-head"><b>Pages</b><button type="button" class="btn ghost rse-phone" data-panel-close>Close</button></div>' +
          '<button type="button" class="btn" data-rse-add-page>Add page</button>' +
          '<ol class="rse-plist" data-rse-plist></ol></aside>' +
        '<div class="rse-stage" data-rse-stage><div class="rse-fit" data-rse-fit>' +
          '<div class="rse-canvas" data-rse-canvas tabindex="-1" aria-label="Page"></div></div></div>' +
        '<aside class="rse-side" id="rse-side" data-panel aria-label="Settings" hidden>' +
          '<div class="rse-panel-head"><b data-rse-side-title>Settings</b><button type="button" class="btn ghost rse-phone" data-panel-close>Close</button></div>' +
          '<div data-rse-side></div></aside>' +
      '</div>' +
      // Round 159: Add widget, a shared panel with three tabs.
      '<aside class="rse-addw" id="rse-addw" data-panel role="dialog" aria-labelledby="rse-addw-t" hidden>' +
        '<div class="rse-panel-head"><b id="rse-addw-t">Add widget</b><button type="button" class="btn ghost" data-panel-close>Close</button></div>' +
        '<div class="rse-tabs" role="tablist" aria-label="Widgets">' +
          [['data', 'Data widgets'], ['other', 'Other widgets'], ['templates', 'Templates']].map(function (t) {
            return '<button type="button" role="tab" id="rse-tab-' + t[0] + '" aria-controls="rse-addw-panel" data-rse-tab="' + t[0] + '">' + t[1] + '</button>';
          }).join('') + '</div>' +
        '<div class="rse-addw-panel" id="rse-addw-panel" role="tabpanel" data-rse-addw-panel></div></aside>' +
      // The widget editor: the dashboards' own (report-builder.js, hosted).
      '<div class="rse-wed rb-hosted" data-rse-wed></div>';

    function $(sel) { return root.querySelector(sel); }
    var canvas = $('[data-rse-canvas]'), stage = $('[data-rse-stage]'), fit = $('[data-rse-fit]');

    function page() { return st.model.pages[st.page]; }
    function selected() {
      if (!st.sel) return null;
      return page().elements.filter(function (e) { return e.id === st.sel; })[0] || null;
    }
    function style() {
      var s = Object.assign({}, STYLE, st.model.style || {});
      return s;
    }
    function label(el) {
      if (el.type === 'widget') {
        var w = (el.settings && el.settings.widget) || {};
        return KINDS[w.kind] || 'Chart';
      }
      return TYPE_LABEL[el.type] || 'Element';
    }
    function say(msg) {
      var a = $('[data-rse-alert]');
      a.textContent = msg || '';
      a.hidden = !msg;
    }

    // ---------------------------------------------------------------- changes, undo and redo
    function change(fn, tag) {
      if (!st.model) return;
      if (!tag || tag !== st.lastTag) {
        st.undo.push(JSON.stringify({ m: st.model, p: st.page, s: st.sel }));
        if (st.undo.length > UNDO_MAX) st.undo.shift();
        st.redo = [];
      }
      st.lastTag = tag || '';
      fn();
      st.dirty = true;
      st.seq += 1;
      render();
      schedule();
    }
    function restore(snap) {
      var o = JSON.parse(snap);
      st.model = o.m;
      st.page = clamp(o.p, 0, st.model.pages.length - 1);
      st.sel = o.s;
      if (!selected()) st.sel = '';
    }
    function undo() {
      if (!st.undo.length) return;
      st.redo.push(JSON.stringify({ m: st.model, p: st.page, s: st.sel }));
      restore(st.undo.pop());
      st.lastTag = '';
      st.dirty = true; st.seq += 1;
      render(); schedule();
    }
    function redo() {
      if (!st.redo.length) return;
      st.undo.push(JSON.stringify({ m: st.model, p: st.page, s: st.sel }));
      restore(st.redo.pop());
      st.lastTag = '';
      st.dirty = true; st.seq += 1;
      render(); schedule();
    }

    // ---------------------------------------------------------------- saving
    function setStatus(s) {
      st.status = s;
      var el = $('[data-rse-status]');
      // Round 934 (Codex C925-1): a save whose outcome is unknown says so, never "Not saved".
      el.textContent = { saved: 'Saved', saving: 'Saving', unsaved: 'Not saved', unconfirmed: 'Save unconfirmed' }[s] || s;
      el.setAttribute('data-state', s);
    }
    function schedule() {
      if (st.conflict) { setStatus('unsaved'); return; }
      setStatus('unsaved');
      clearTimeout(st.timer);
      st.timer = setTimeout(function () { save(false); }, SAVE_DELAY);
    }
    function body(version) {
      var b = { revision: st.revision, report: st.model };
      if (version) b.version = true;
      return JSON.stringify(b);
    }
    function save(version) {
      clearTimeout(st.timer);
      st.timer = null;
      if (st.conflict || !st.model) return Promise.resolve(false);
      if (st.inflight) { st.again = true; st.againVersion = st.againVersion || !!version; return Promise.resolve(false); }
      if (!version && !st.dirty) return Promise.resolve(true);
      st.inflight = true;
      var seq = st.seq;
      setStatus('saving');
      var text = body(version);
      var opts = { method: 'PUT', credentials: 'same-origin', body: text,
        headers: { 'Content-Type': 'application/json', 'X-Report-Token': conf.token || '' } };
      // Every save that fits goes keepalive, so one in flight still lands if the page goes.
      if (bytes(text) <= KEEPALIVE_MAX) opts.keepalive = true;
      var p = st.inflightP = fetch(conf.model, opts).then(function (r) {
        // Round 925: an answer that is not JSON is never read as saved.
        return r.json().catch(function () { return undefined; }).then(function (j) { return { r: r, j: j }; });
      }).then(function (res) {
        st.inflight = false;
        if (res.r.status === 409) {
          st.conflict = true;
          clearTimeout(st.timer);
          say(CONFLICT);
          setStatus('unsaved');
          root.setAttribute('data-rse-conflict', '1');
          return false;
        }
        if (!res.j || typeof res.j !== 'object') {
          // The answer could not be read (an error page, a gateway error after the write, or the
          // sign in page after a session ended): never said as failed or as saved. The change stays
          // and is sent again; a save that did land shows the conflict. This route's 409 is JSON.
          st.unread = true;
          say(UNCONFIRMED);
          setStatus('unconfirmed');
          return false;
        }
        st.unread = false;
        if (!res.r.ok) {
          say((res.j && res.j.error) || 'The report could not be saved just now. Your change is still here; it saves again with your next change.');
          setStatus('unsaved');
          return false;
        }
        st.revision = res.j.revision;
        st.leaveFailed = false;
        if (res.j.versions) st.versions = res.j.versions;
        if (seq === st.seq) st.dirty = false;
        say('');
        if (version) {
          var lastV = st.versions[st.versions.length - 1] || {};
          setStatus('saved');   // Round 934 (QA): data-state stayed "saving" after a version save.
          $('[data-rse-status]').textContent = 'Saved as version ' + (lastV.number || st.versions.length || 1);
        } else setStatus(st.dirty ? 'unsaved' : 'saved');
        if (st.again) {
          var v = st.againVersion;
          st.again = false; st.againVersion = false;
          return save(v);
        }
        if (st.dirty) schedule();
        return true;
      }, function () {
        st.inflight = false;
        // Round 929: a dropped connection may come after the save landed (keepalive), so it is never
        // said as not saved; a save that did land shows the conflict next.
        st.unread = true;
        say(NO_ANSWER);
        setStatus('unconfirmed');
        return false;
      });
      return p;
    }
    // Changes the page cannot send as it closes: a save in flight (the next
    // one needs its revision), a body too big for keepalive, or a conflict.
    function stranded() {
      if (!st.dirty || !st.model) return false;
      return st.inflight || st.conflict || bytes(body(false)) > KEEPALIVE_MAX;
    }
    function flush() {
      if (st.dirty && !st.conflict && !st.inflight && st.model && bytes(body(false)) <= KEEPALIVE_MAX) save(false);
    }
    // Every save until nothing is left to send (or a save fails).
    function drain(n) {
      n = n || 0;
      if (n > 8) return Promise.resolve(false);
      if (st.inflight) return st.inflightP.then(function () { return drain(n + 1); });
      if (st.conflict) return Promise.resolve(false);
      if (!st.dirty) return Promise.resolve(true);
      return save(false).then(function (ok) { return ok === false && !st.inflight ? false : drain(n + 1); });
    }

    // ---------------------------------------------------------------- drawing
    function varValue(name) {
      var today = new Date();
      return ({ client_name: conf.client || 'Client name', agency_name: conf.agency || 'Agency name',
        report_name: st.model.name, date_range: rangeWords(), page_number: String(st.page + 1),
        today: today.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) })[name] || '';
    }
    function drawEl(el) {
      var s = el.settings || {}, css = 'left:' + el.x + 'px;top:' + el.y + 'px;width:' + el.w + 'px;height:' + el.h + 'px;z-index:' + (el.z || 0) + ';';
      var inner = '', cls = 'rse-el rse-' + el.type;
      if (el.type === 'text' || el.type === 'variable') {
        css += 'font-size:' + (s.size || 18) + 'px;text-align:' + (s.align || 'left') + ';font-weight:' + (s.bold ? 700 : 400) + ';color:' + (s.color || '#1F2937') + ';';
        inner = esc(el.type === 'text' ? s.text : varValue(s.name));
        if (el.type === 'text' && !s.text) inner = '<span class="rse-empty">Empty text</span>';
      } else if (el.type === 'image') {
        if (s.source === 'url' && s.url) inner = '<img src="' + esc(s.url) + '" alt="' + esc(s.alt || '') + '" style="object-fit:' + (s.fit || 'contain') + '" draggable="false" referrerpolicy="no-referrer" loading="lazy">';
        else inner = '<span class="rse-img-empty">' + esc(s.alt || (s.source === 'client_logo' ? "Client's logo" : s.source === 'agency_logo' ? "Agency's logo" : 'Image')) + '</span>';
      } else if (el.type === 'shape') {
        if (s.shape === 'line') css += 'border-top:2px solid ' + (s.stroke || 'transparent') + ';';
        else css += 'background:' + (s.fill || 'transparent') + ';border:2px solid ' + (s.stroke || 'transparent') + ';border-radius:' + (s.shape === 'ellipse' ? '50%' : (s.radius || 0) + 'px') + ';';
      } else if (el.type === 'widget') {
        var w = s.widget || {}, sty = style();
        var head = sty.header ? '<div class="rse-w-head">' + (sty.source_icon ? '<span class="rse-w-src" aria-hidden="true">' + esc(String(w.dataset || 'd').charAt(0).toUpperCase()) + '</span>' : '') +
          (sty.title ? '<b class="rse-w-title">' + esc(w.title || '') + '</b>' : '') + '</div>' : '';
        css += 'font-size:' + sty.font_size + 'px;';
        if (st.mode === 'real' && w.kind !== 'text') {
          // Real data: the dashboards' engine draws the body once it is read.
          inner = head + '<div class="rse-w-body rb-hosted" data-rse-body="' + esc(el.id) + '"><span class="rse-w-wait">Loading source data.</span></div>';
        } else if (w.kind === 'text') {
          inner = head + '<span class="rse-w-note">' + esc(w.note || 'Note') + '</span>';
        } else {
          inner = head + '<span class="rse-w-kind">' + esc(label(el)) + '</span><span class="rse-sample">Sample</span>';
        }
      }
      var sel = el.id === st.sel;
      return '<div class="' + cls + (sel ? ' is-sel' : '') + '" style="' + esc(css) + '" data-rse-el="' + esc(el.id) + '" tabindex="0" role="button" aria-pressed="' + sel + '" aria-label="' + esc(label(el)) + '">' +
        inner + (sel ? '<span class="rse-handle" data-rse-handle aria-hidden="true"></span>' : '') + '</div>';
    }
    function refit() {
      var avail = stage.clientWidth - 2;
      st.scale = st.view.fit && avail > 0 ? Math.min(1, avail / W) : 1;
      canvas.style.transform = 'scale(' + st.scale + ')';
      fit.style.width = Math.round(W * st.scale) + 'px';
      fit.style.height = Math.round(H * st.scale) + 'px';
    }
    function renderCanvas() {
      var p = page();
      canvas.style.width = W + 'px';
      canvas.style.height = H + 'px';
      canvas.style.background = p.background || '#FFFFFF';
      canvas.setAttribute('aria-label', 'Page ' + (st.page + 1) + ': ' + (p.name || ''));
      canvas.className = 'rse-canvas' + (st.view.grid ? ' show-grid' : '') + (st.view.outlines ? ' show-outlines' : '');
      canvas.innerHTML = p.elements.slice().sort(function (a, b) { return (a.z || 0) - (b.z || 0); }).map(drawEl).join('');
      refit();
      if (st.mode === 'real') drawReal();
    }
    function chips(p) {
      var seen = {}, order = [];
      p.elements.forEach(function (el) { var l = label(el); if (!seen[l]) { seen[l] = 0; order.push(l); } seen[l] += 1; });
      if (!order.length) return '<span class="rse-chip is-empty">Empty page</span>';
      return order.map(function (l) { return '<span class="rse-chip">' + esc(l) + (seen[l] > 1 ? ' ' + seen[l] : '') + '</span>'; }).join('');
    }
    function renderPages() {
      var n = st.model.pages.length;
      $('[data-rse-plist]').innerHTML = st.model.pages.map(function (p, i) {
        var name = p.name || 'Page ' + (i + 1);
        var menu = '<p class="rse-pop-head">' + esc(name) + '</p>' +
          '<form data-rse-rename="' + i + '"><label>Name <input name="name" maxlength="80" value="' + esc(p.name) + '"></label>' +
          '<button type="submit" class="btn ghost">Rename</button></form>' +
          '<button type="button" class="btn ghost" data-rse-pdup="' + i + '"' + (n >= MAX_PAGES ? ' disabled' : '') + '>Duplicate</button>' +
          '<button type="button" class="btn ghost" data-rse-pup="' + i + '"' + (i === 0 ? ' disabled' : '') + '>Move up</button>' +
          '<button type="button" class="btn ghost" data-rse-pdown="' + i + '"' + (i === n - 1 ? ' disabled' : '') + '>Move down</button>' +
          '<button type="button" class="btn ghost" data-rse-pdel="' + i + '"' + (n <= 1 ? ' disabled title="A report keeps at least one page"' : '') + '>Delete</button>' +
          '<div class="rse-confirm" data-rse-pconfirm="' + i + '" hidden><p>Delete ' + esc(name) + ' and everything on it? Undo brings it back.</p>' +
          '<button type="button" class="btn" data-rse-pdel-yes="' + i + '">Delete the page</button>' +
          '<button type="button" class="btn ghost" data-rse-pdel-no="' + i + '">Keep it</button></div>';
        return '<li class="rse-pitem' + (i === st.page ? ' is-on' : '') + '">' +
          '<button type="button" class="rse-pgo" data-rse-go="' + i + '"' + (i === st.page ? ' aria-current="true"' : '') + '>' +
          '<b>' + (i + 1) + '. ' + esc(name) + '</b><span class="rse-chips">' + chips(p) + '</span></button>' +
          popup('rse-pmenu', '<span class="dash-sr">Actions for ' + esc(name) + '</span><span aria-hidden="true">&#8943;</span>', menu) + '</li>';
      }).join('');
      $('[data-rse-add-page]').disabled = n >= MAX_PAGES;
      $('[data-rse-pageof]').textContent = 'Page ' + (st.page + 1) + ' of ' + n;
      $('[data-rse-prev]').disabled = st.page === 0;
      $('[data-rse-next]').disabled = st.page >= n - 1;
    }
    function colorField(name, value, lbl, allowNone) {
      var v = value || '';
      return '<div class="rse-field"><label>' + lbl + ' <input type="color" data-rse-set="' + name + '" value="' + esc(v || '#FFFFFF') + '"' + (allowNone && !v ? ' data-none="1"' : '') + '></label>' +
        (allowNone ? '<label class="rse-check"><input type="checkbox" data-rse-none="' + name + '"' + (v ? '' : ' checked') + '> None</label>' : '') +
        '<div class="rse-swatches">' + PALETTE.map(function (c) {
          return '<button type="button" class="rse-swatch" style="background:' + c + '" data-rse-swatch="' + name + '" data-color="' + c + '" aria-label="Use ' + c + '"></button>';
        }).join('') + '</div></div>';
    }
    function textFields(s) {
      return '<div class="rse-field"><label>Text size <input type="number" min="8" max="120" data-rse-set="size" value="' + (s.size || 18) + '"></label></div>' +
        '<div class="rse-field"><label>Align <select data-rse-set="align">' + ['left', 'center', 'right'].map(function (a) {
          return '<option value="' + a + '"' + (s.align === a ? ' selected' : '') + '>' + a.charAt(0).toUpperCase() + a.slice(1) + '</option>';
        }).join('') + '</select></label></div>' +
        '<label class="rse-check"><input type="checkbox" data-rse-set="bold"' + (s.bold ? ' checked' : '') + '> Bold</label>' +
        colorField('color', s.color || '#1F2937', 'Color');
    }
    function renderSide() {
      var side = $('[data-rse-side]'), el = selected(), html = '', title = 'Settings';
      if (!el) {
        var p = page(), sty = style(), pal = sty.palette.length ? sty.palette : PALETTE;
        title = 'Page and report';
        html = '<h3>This page</h3>' + colorField('background', p.background || '#FFFFFF', 'Background') +
          '<h3>Widgets in this report</h3>' +
          '<label class="rse-check"><input type="checkbox" data-rse-style="header"' + (sty.header ? ' checked' : '') + '> Show widget header</label>' +
          '<label class="rse-check"><input type="checkbox" data-rse-style="title"' + (sty.title ? ' checked' : '') + '> Show title</label>' +
          '<label class="rse-check"><input type="checkbox" data-rse-style="source_icon"' + (sty.source_icon ? ' checked' : '') + '> Show data source icon</label>' +
          '<div class="rse-field"><label>Font size <input type="number" min="10" max="24" data-rse-style="font_size" value="' + sty.font_size + '"></label></div>' +
          '<div class="rse-field"><span class="rse-lbl">Color palette</span><div class="rse-swatches">' + PALETTE.map(function (c) {
            return '<button type="button" class="rse-swatch" style="background:' + c + '" data-rse-pal="' + c + '" aria-pressed="' + (pal.indexOf(c) !== -1) + '" aria-label="' + c + (pal.indexOf(c) !== -1 ? ', in the palette' : '') + '"></button>';
          }).join('') + '</div><small>The agency\'s colors when it has a brand color; charts take them in this order.</small></div>';
      } else {
        var s = el.settings || {};
        title = label(el);
        if (el.type === 'text') {
          html = '<div class="rse-field"><label>Text <textarea data-rse-set="text" rows="5" maxlength="' + MAX_TEXT + '">' + esc(s.text) + '</textarea></label></div>' + textFields(s);
        } else if (el.type === 'variable') {
          var names = Object.keys(VARS);
          if (names.indexOf(s.name) === -1) names.push(s.name);
          html = '<div class="rse-field"><label>Shows <select data-rse-set="name">' + names.map(function (k) {
            return '<option value="' + esc(k) + '"' + (k === s.name ? ' selected' : '') + '>' + esc(VARS[k] || k.replace(/_/g, ' ')) + '</option>';
          }).join('') + '</select></label></div>' + textFields(s);
        } else if (el.type === 'shape') {
          html = '<div class="rse-field"><label>Shape <select data-rse-set="shape">' + ['rect', 'ellipse', 'line'].map(function (k) {
            return '<option value="' + k + '"' + (s.shape === k ? ' selected' : '') + '>' + SHAPE_LABEL[k] + '</option>';
          }).join('') + '</select></label></div>' +
            (s.shape === 'line' ? '' : colorField('fill', s.fill, 'Fill', true)) + colorField('stroke', s.stroke, 'Line', true);
        } else if (el.type === 'image') {
          html = (s.source === 'url' ? '<div class="rse-field"><label>Address <input type="url" data-rse-set="url" maxlength="1000" value="' + esc(s.url) + '"></label><p class="rse-err" data-rse-url-err hidden></p></div>' :
            '<p class="cd-note">' + (s.source === 'client_logo' ? "The client's logo." : "The agency's logo.") + '</p>') +
            '<div class="rse-field"><label>Description <input data-rse-set="alt" maxlength="160" value="' + esc(s.alt) + '"></label></div>' +
            '<div class="rse-field"><label>Fit <select data-rse-set="fit"><option value="contain"' + (s.fit !== 'cover' ? ' selected' : '') + '>Show it all</option>' +
            '<option value="cover"' + (s.fit === 'cover' ? ' selected' : '') + '>Fill the box</option></select></label></div>';
        } else {
          var w = s.widget || {};
          html = '<p><b>' + esc(w.title || '') + '</b></p><p class="cd-note">' + esc(label(el)) + '. ' +
            (st.mode === 'real' ? 'Real data for this report\'s client and dates.' : 'Sample figures, never a client\'s numbers.') + '</p>' +
            '<button type="button" class="btn" data-rse-wedit>Edit widget</button>';
        }
        html += '<p class="rse-pos">Left ' + el.x + ', top ' + el.y + ', ' + el.w + ' by ' + el.h + '</p>' +
          '<button type="button" class="btn ghost" data-rse-del>Delete ' + esc(label(el).toLowerCase()) + '</button>';
      }
      $('[data-rse-side-title]').textContent = title;
      // Keep focus in a field being typed in: the panel is drawn again only when what it shows changes.
      var key = (el ? el.id + ':' + el.type + ':' + (el.settings.shape || '') + ':' + (el.settings.source || '') : 'page:' + st.page);
      if (side.getAttribute('data-key') === key && side.contains(document.activeElement)) {
        var pos = side.querySelector('.rse-pos');
        if (pos && el) pos.textContent = 'Left ' + el.x + ', top ' + el.y + ', ' + el.w + ' by ' + el.h;
        return;
      }
      side.setAttribute('data-key', key);
      side.innerHTML = html;
    }
    function render() {
      if (!st.model) return;
      var t = $('[data-rse-title]');
      if (document.activeElement !== t) t.value = st.model.name;
      renderPages();
      renderCanvas();
      renderSide();
      $('[data-rse-undo]').disabled = !st.undo.length;
      $('[data-rse-redo]').disabled = !st.redo.length;
      renderDataTools();
    }

    // ---------------------------------------------------------------- round 159: widgets and their data
    function data() { return st.model.data || (st.model.data = clone(DATA0)); }
    function rangeWords() {
      var d = data();
      if (d.range === 'custom') return d.start + ' to ' + d.end;
      var r = RANGES.filter(function (x) { return x[0] === d.range; })[0];
      return r ? r[1] : 'Last 30 days';
    }
    function fields() {
      // The report filter's fields: every dimension the client's sources carry.
      var cat = (conf.builder && conf.builder.catalog) || {}, seen = {}, out = [];
      Object.keys(cat).forEach(function (ds) {
        var f = (cat[ds] && cat[ds].fields) || {};
        Object.keys(f).forEach(function (k) {
          if (f[k].kind === 'dimension' && k !== 'date' && !seen[k]) { seen[k] = 1; out.push([k, f[k].label || k]); }
        });
      });
      return out.sort(function (a, b) { return a[1] < b[1] ? -1 : 1; });
    }
    function fieldLabel(k) { var f = fields().filter(function (x) { return x[0] === k; })[0]; return f ? f[1] : k; }
    function opLabel(k) { var o = OPS.filter(function (x) { return x[0] === k; })[0]; return o ? o[1] : k; }
    function renderDates() {
      var D = window.SeptDateControl, d = data(), spot = $('[data-rse-dates]');
      if (!D || !spot) return;
      var w = d.range === 'custom' ? { start: d.start, end: d.end } : (st.win && st.win.range === d.range ? st.win : {});
      var key = JSON.stringify([d.range, d.start, d.end, d.compare, w.start || '', w.end || '']);
      if (spot.getAttribute('data-key') === key) return;
      var open = spot.querySelector('details[open]');
      if (open && open.contains(document.activeElement)) return;
      spot.setAttribute('data-key', key);
      spot.innerHTML = D.html({ active: d.range, start: w.start || '', end: w.end || '',
        presets: RANGES.filter(function (r) { return r[0] !== 'custom'; }),
        custom: { action: '', from: 'from', to: 'to' }, href: function () { return '#'; },
        compare: { mode: d.compare ? 'prev' : 'off', links: { prev: '#', off: '#' } }, sub: '' });
    }
    function renderDataTools() {
      var d = data();
      renderDates();
      var sel = $('[data-rse-f-field]');
      if (!sel.options.length) sel.innerHTML = fields().map(function (f) { return '<option value="' + esc(f[0]) + '">' + esc(f[1]) + '</option>'; }).join('');
      $('[data-rse-rules]').innerHTML = d.filters.length ? d.filters.map(function (f, i) {
        return '<li><span>' + esc(fieldLabel(f.field)) + ' ' + esc(opLabel(f.op)) + ' ' + esc(Array.isArray(f.value) ? f.value.join(f.op === 'between' ? ' and ' : ', ') : f.value) +
          '</span> <button type="button" class="btn ghost" data-rse-f-del="' + i + '" aria-label="Remove this rule">Remove</button></li>';
      }).join('') : '<li class="cd-note">No rules. Every row is read.</li>';
      var pop = root.querySelector('[data-rse-filterpop] > summary');
      if (pop) pop.textContent = d.filters.length ? 'Report filter (' + d.filters.length + ')' : 'Report filter';
    }
    function setData(fn, tag) {
      change(function () { var d = clone(data()); fn(d); st.model.data = d; }, tag);
      if (st.mode === 'real') readReal();
    }
    function setMode(m) {
      // Real never invents numbers: without a client or a connection it says why.
      var note = $('[data-rse-datanote]');
      if (m === 'real' && !REAL.ok) m = 'sample';
      note.textContent = REAL.ok ? '' : REAL.why;
      note.hidden = REAL.ok;
      st.mode = m;
      root.querySelector('[data-rse-data="sample"]').setAttribute('aria-pressed', String(m === 'sample'));
      root.querySelector('[data-rse-data="real"]').setAttribute('aria-pressed', String(m === 'real'));
      if (m === 'real') readReal();
      render();
    }
    function readKey(w) { return JSON.stringify([w, data()]); }
    function pageWidgets() {
      var out = {};
      page().elements.forEach(function (el) {
        if (el.type === 'widget' && el.settings.widget && el.settings.widget.kind !== 'text') out[el.id] = el.settings.widget;
      });
      return out;
    }
    function readReal() {
      // Round 159 corrections: reads wait for a short pause in the changes
      // (a burst of edits is one read) and a new read cancels the one before.
      clearTimeout(st.readTimer);
      return new Promise(function (resolve) {
        st.readTimer = setTimeout(function () { sendRead().then(resolve, resolve); }, READ_DELAY);
      });
    }
    function sendRead() {
      // One read per page: the widgets as they are now, with the report's
      // dates and filter (even before they are saved).
      if (st.readCtl) { if (st.readCtl.abort) st.readCtl.abort(); st.readCtl = null; st.pending = {}; }
      var ws = pageWidgets(), need = {}, any = false;
      Object.keys(ws).forEach(function (id) {
        var k = readKey(ws[id]);
        if ((!st.results[id] || st.results[id].key !== k) && st.pending[id] !== k) { need[id] = ws[id]; any = true; }
      });
      if (!any || !conf.data_url || dead) return Promise.resolve();
      var keys = {}, ctl = window.AbortController ? new window.AbortController() : {};
      st.readCtl = ctl;
      Object.keys(need).forEach(function (id) { keys[id] = readKey(need[id]); st.pending[id] = keys[id]; });
      function done() { Object.keys(keys).forEach(function (id) { if (st.pending[id] === keys[id]) delete st.pending[id]; }); }
      function current() { return st.readCtl === ctl && !dead; }
      function keep(id, result) {
        // Only an answer for the widget as it is now is kept (a stale one is dropped).
        var now = pageWidgets()[id];
        if (now && readKey(now) === keys[id]) st.results[id] = { key: keys[id], result: result };
      }
      return fetch(conf.data_url, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', signal: ctl.signal,
        headers: { 'Content-Type': 'application/json', 'X-Report-Token': conf.token },
        body: JSON.stringify({ widgets: need, data: data() })
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) { return { r: r, j: j }; });
      }).then(function (res) {
        if (!current()) return;
        st.readCtl = null;
        done();
        var j = res.j || {};
        if (res.r.ok && j.mode === 'sample') {
          REAL = { ok: false, why: j.reason || REAL.why };
          setMode('sample');
          return;
        }
        if (res.r.ok && j.window) { st.win = { range: data().range, start: j.window.start, end: j.window.end }; renderDates(); }
        Object.keys(need).forEach(function (id) {
          var got = res.r.ok && j.results ? j.results[id] : null;
          keep(id, got || { status: 'unavailable', message: j.error || FAILED });
        });
        if (st.mode === 'real') drawReal();
      }, function () {
        if (!current()) return;
        st.readCtl = null;
        done();
        Object.keys(need).forEach(function (id) { keep(id, { status: 'unavailable', message: FAILED }); });
        if (st.mode === 'real') drawReal();
      });
    }
    function getBuilder() {
      if (builder) return builder;
      if (!window.DashboardBuilder || !window.DashboardBuilder.host || !conf.builder) return null;
      builder = window.DashboardBuilder.host($('[data-rse-wed]'), conf.builder, { save: saveWidget, close: closedWidget });
      return builder;
    }
    function drawReal() {
      var b = getBuilder(), missing = false;
      canvas.querySelectorAll('[data-rse-body]').forEach(function (body) {
        var el = page().elements.filter(function (x) { return x.id === body.getAttribute('data-rse-body'); })[0];
        if (!el) return;
        var w = el.settings.widget, held = st.results[el.id];
        if (!held || held.key !== readKey(w)) { missing = true; return; }
        if (b) b.draw(body, w, held.result);
        else body.textContent = held.result.message || FAILED;
      });
      if (missing) readReal();
    }
    function place(w) {
      var big = ['scorecard', 'budget'].indexOf(w.kind) === -1;
      var n = page().elements.filter(function (e) { return e.type === 'widget'; }).length % 6;
      var ww = big ? 600 : 320, hh = big ? 320 : 180;
      w = clone(w);
      w.id = 'w' + newId();
      return add({ type: 'widget', x: Math.min(W - ww, 40 + n * 40), y: Math.min(H - hh, 40 + n * 40), w: ww, h: hh,
        settings: { widget: w } });
    }
    function renderAddw() {
      root.querySelectorAll('[data-rse-tab]').forEach(function (b) {
        var on = b.getAttribute('data-rse-tab') === st.addTab;
        b.setAttribute('aria-selected', String(on));
        b.tabIndex = on ? 0 : -1;
      });
      var panel = $('[data-rse-addw-panel]');
      panel.setAttribute('aria-labelledby', 'rse-tab-' + st.addTab);
      if (st.addTab !== 'templates') {
        var list = CHOICES[st.addTab] || [];
        panel.innerHTML = (st.addTab === 'data' ? '<p class="cd-note">Build a widget from your data. Choose a kind, then set its data in Edit widget.</p>' :
          '<p class="cd-note">A note, or when the data was last updated.</p>') +
          '<div class="rse-kinds">' + list.map(function (c) {
            return '<button type="button" class="rse-kind" data-rse-kind="' + esc(c.kind) + '">' + esc(c.label) +
              (c.waits ? '<small>Waits for its chart</small>' : '') + '</button>';
          }).join('') + '</div>';
        return;
      }
      var L = st.lib;
      panel.innerHTML = '<div class="rse-libtools"><label>Search <input type="search" data-rse-lib-q maxlength="80" value="' + esc(L.q) + '"></label>' +
        '<label>Source <select data-rse-lib-source><option value="">Every source</option>' + L.sources.map(function (x) {
          return '<option value="' + esc(x.id) + '"' + (x.id === L.source ? ' selected' : '') + '>' + esc(x.label) + '</option>'; }).join('') + '</select></label>' +
        '<label>Type <select data-rse-lib-type><option value="">Every type</option>' + L.types.map(function (x) {
          return '<option value="' + esc(x) + '"' + (x === L.type ? ' selected' : '') + '>' + esc(x) + '</option>'; }).join('') + '</select></label></div>' +
        (L.error ? '<p class="cd-note bad" role="alert">' + esc(L.error) + '</p>' : '') +
        (L.items === null ? '<p class="cd-note" role="status">Opening the widget templates.</p>' :
          !L.items.length ? '<p class="cd-note">No saved widgets match. Save a widget as a template from a dashboard to use it here.</p>' :
          '<ul class="rse-lib">' + L.items.map(function (t) {
            return '<li><button type="button" class="rse-libcard" data-rse-tpl="' + esc(t.id) + '"><span class="rse-libpic">' + (t.preview || '') + '</span>' +
              '<b>' + esc(t.name) + '</b><small>' + esc(t.source.label) + ' &middot; ' + esc(t.type) + '</small></button></li>';
          }).join('') + '</ul>');
    }
    function loadLib() {
      var L = st.lib, qs = new URLSearchParams();
      if (L.q) qs.set('q', L.q);
      if (L.source) qs.set('source', L.source);
      if (L.type) qs.set('type', L.type);
      L.error = '';
      return fetch(conf.library + (qs.toString() ? '?' + qs.toString() : ''), { credentials: 'same-origin', cache: 'no-store' })
        .then(function (r) { return r.json().catch(function () { return undefined; }).then(function (j) { return { r: r, j: j }; }); })
        .then(function (res) {
          // Round 925: an answer that is not JSON is never an empty library.
          if (!res.j || typeof res.j !== 'object') { L.items = L.items || []; L.error = 'The widget templates could not be read just now. Try again in a minute.'; }
          else if (!res.r.ok) { L.items = L.items || []; L.error = res.j.error || 'The widget templates could not be read just now.'; }
          else { L.items = res.j.items || []; L.sources = res.j.sources || []; L.types = res.j.types || []; }
          if (st.addTab === 'templates') renderAddw();
        }, function () {
          L.items = L.items || []; L.error = 'The widget templates could not be read just now.';
          if (st.addTab === 'templates') renderAddw();
        });
    }
    function useTemplate(id) {
      return fetch(conf.use, { method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: { 'Content-Type': 'application/json', 'X-Report-Token': conf.token }, body: JSON.stringify({ id: id }) })
        .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { return { r: r, j: j }; }); })
        .then(function (res) {
          if (!res.r.ok || !res.j.widget) { st.lib.error = res.j.error || 'The template could not be added just now.'; renderAddw(); return; }
          if (place(res.j.widget)) closeAddw();
        }, function () { st.lib.error = 'The template could not be added just now.'; renderAddw(); });
    }
    function openAddw(tab) {
      var p = $('#rse-addw') || root.querySelector('#rse-addw'), o = root.querySelector('[data-rse-add-widget]');
      st.addTab = tab || st.addTab;
      p.hidden = false;
      o.setAttribute('aria-expanded', 'true');
      renderAddw();
      if (st.addTab === 'templates' && st.lib.items === null) loadLib();
      var t = root.querySelector('[data-rse-tab="' + st.addTab + '"]');
      if (t) t.focus();
    }
    function closeAddw() {
      var p = root.querySelector('#rse-addw');
      if (p && !p.hidden) closePanel(p);
      if (p) p.hidden = true;
      root.querySelector('[data-rse-add-widget]').setAttribute('aria-expanded', 'false');
    }
    var editing = null;
    function editWidget(el) {
      var b = getBuilder();
      if (!el || el.type !== 'widget') return;
      if (!b) { say('The widget editor could not be opened. Reload the page to try again.'); return; }
      editing = el.id;
      b.edit(el.settings.widget, 'data');
    }
    function saveWidget(w) {
      // The editor's Save: the definition goes back into the element; the
      // server checks it again on the next save (report_engine.validate_widget).
      var el = page().elements.filter(function (x) { return x.id === editing; })[0];
      if (!el) throw new Error('This widget is no longer on the page.');
      change(function () { el.settings.widget = clone(w); });
      return w;
    }
    function closedWidget() {
      var id = editing;
      editing = null;
      var t = id && canvas.querySelector('[data-rse-el="' + id + '"]');
      if (t) t.focus({ preventScroll: true });
    }

    // ---------------------------------------------------------------- the model's edits
    function topZ() { return page().elements.reduce(function (m, e) { return Math.max(m, e.z || 0); }, 0); }
    function add(el) {
      if (page().elements.length >= MAX_ELS) { say('A page holds at most ' + MAX_ELS + ' elements.'); return false; }
      el.id = newId();
      el.z = Math.min(999, topZ() + 1);
      change(function () { page().elements.push(el); st.sel = el.id; });
      return true;
    }
    function setting(name, value, tag) {
      var el = selected();
      if (!el) return;
      change(function () { el.settings[name] = value; }, tag || ('set:' + el.id + ':' + name));
    }
    function moveTo(el, x, y, tag) {
      x = clamp(Math.round(x), 0, W - el.w);
      y = clamp(Math.round(y), 0, H - el.h);
      if (x === el.x && y === el.y) return;
      change(function () { el.x = x; el.y = y; }, tag);
    }
    function remove() {
      var el = selected();
      if (!el) return;
      change(function () {
        page().elements = page().elements.filter(function (e) { return e.id !== el.id; });
        st.sel = '';
      });
      canvas.focus({ preventScroll: true });
    }
    function goPage(i) {
      st.page = clamp(i, 0, st.model.pages.length - 1);
      st.sel = '';
      render();
    }
    function freshPage(p) {
      var c = clone(p);
      c.id = newId();
      c.elements.forEach(function (e) {
        e.id = newId();
        if (e.type === 'widget' && e.settings.widget) e.settings.widget.id = 'w' + newId();
      });
      return c;
    }

    // ---------------------------------------------------------------- events
    root.addEventListener('click', function (e) {
      var t = e.target.closest ? e.target.closest('button, [data-rse-el]') : null;
      if (!t || !root.contains(t)) {
        return;
      }
      var d = t.dataset, pop = t.closest('details[data-panel]');
      if ('rseUndo' in d) return undo();
      if ('rseRedo' in d) return redo();
      if ('rseSave' in d) { save(true); return; }
      if ('rseData' in d) { setMode(d.rseData); return; }
      if ('rseAddWidget' in d) {
        if (t.getAttribute('aria-expanded') === 'true') closeAddw(); else openAddw();
        return;
      }
      if (d.rseTab) {
        st.addTab = d.rseTab;
        renderAddw();
        if (st.addTab === 'templates' && st.lib.items === null) loadLib();
        t.focus();
        return;
      }
      if (d.rseKind) {
        var choice = (CHOICES.data || []).concat(CHOICES.other || []).filter(function (c) { return c.kind === d.rseKind; })[0];
        if (choice && place(choice.widget)) closeAddw();
        return;
      }
      if (d.rseTpl) { useTemplate(d.rseTpl); return; }
      if ('rseWedit' in d) { editWidget(selected()); return; }
      if ('rseFAdd' in d) {
        var fv = $('[data-rse-f-value]').value.trim(), fe = $('[data-rse-f-err]'), fop = $('[data-rse-f-op]').value;
        // Round 307 (P4): is empty and is not empty take no value; the lists
        // and Between take several.
        var none = fop === 'empty' || fop === 'nempty', val = fv;
        if (fop === 'in' || fop === 'nin') val = fv.split(',').map(function (x) { return x.trim(); }).filter(Boolean);
        if (fop === 'between') {
          val = fv.split(/,|\band\b/i).map(function (x) { return x.trim(); }).filter(Boolean);
          if (val.length !== 2 || val.some(function (x) { return !/^-?\d+(\.\d+)?$/.test(x); })) {
            fe.textContent = 'Between needs two numbers, for example 10, 50.'; fe.hidden = false; return;
          }
        }
        if (none) val = '';
        else if (!fv || (Array.isArray(val) && !val.length)) { fe.textContent = 'Give the rule a value.'; fe.hidden = false; return; }
        if (data().filters.length >= 12) { fe.textContent = 'A report filter holds at most 12 rules.'; fe.hidden = false; return; }
        fe.hidden = true;
        var rule = { field: $('[data-rse-f-field]').value, op: fop, value: val };
        setData(function (dd) { dd.filters.push(rule); });
        $('[data-rse-f-value]').value = '';
        return;
      }
      if (d.rseFDel != null) { var fi = +d.rseFDel; setData(function (dd) { dd.filters.splice(fi, 1); }); return; }
      if ('rseAddText' in d) {
        add({ type: 'text', x: 80, y: 80, w: 480, h: 60, settings: { text: 'New text', size: 24, align: 'left', bold: false, color: '#1F2937' } });
        return;
      }
      if (d.rseAddVar) {
        add({ type: 'variable', x: 80, y: 160, w: 480, h: 44, settings: { name: d.rseAddVar, size: 20, align: 'left', bold: false, color: '#1F2937' } });
        closePanel(pop);
        return;
      }
      if ('rseAddImg' in d) {
        var url = $('[data-rse-img-url]').value.trim(), err = $('[data-rse-img-err]');
        if (!urlOk(url)) {
          err.textContent = 'Use an image address that starts with https:// and has no spaces or quotes.';
          err.hidden = false;
          return;
        }
        err.hidden = true;
        add({ type: 'image', x: 80, y: 240, w: 320, h: 180, settings: { source: 'url', url: url, alt: $('[data-rse-img-alt]').value.slice(0, 160), fit: 'contain' } });
        $('[data-rse-img-url]').value = '';
        closePanel(pop);
        return;
      }
      if (d.rseAddShape) {
        var k = d.rseAddShape, fill = $('[data-rse-shape-fill]').value.toUpperCase(), stroke = $('[data-rse-shape-stroke]').value.toUpperCase();
        add({ type: 'shape', x: 640, y: 240, w: k === 'line' ? 400 : 240, h: k === 'line' ? 2 : 160,
          settings: { shape: k, fill: k === 'line' ? '' : fill, stroke: stroke, radius: 0 } });
        closePanel(pop);
        return;
      }
      if ('rsePrev' in d) return goPage(st.page - 1);
      if ('rseNext' in d) return goPage(st.page + 1);
      if ('rseAddPage' in d) {
        if (st.model.pages.length >= MAX_PAGES) return;
        change(function () {
          st.model.pages.splice(st.page + 1, 0, { id: newId(), name: 'Page ' + (st.model.pages.length + 1), background: '#FFFFFF', elements: [] });
          st.page += 1; st.sel = '';
        });
        return;
      }
      if (d.rseGo != null) { goPage(+d.rseGo); return; }
      if (d.rsePdup != null) {
        var i = +d.rsePdup;
        if (st.model.pages.length >= MAX_PAGES) return;
        change(function () {
          var c = freshPage(st.model.pages[i]);
          c.name = (c.name + ' copy').slice(0, 80);
          st.model.pages.splice(i + 1, 0, c);
          st.page = i + 1; st.sel = '';
        });
        return;
      }
      if (d.rsePup != null || d.rsePdown != null) {
        var a = +(d.rsePup != null ? d.rsePup : d.rsePdown), b = a + (d.rsePup != null ? -1 : 1);
        if (b < 0 || b >= st.model.pages.length) return;
        change(function () {
          var ps = st.model.pages, x = ps[a];
          ps[a] = ps[b]; ps[b] = x;
          st.page = b;
        });
        return;
      }
      if (d.rsePdel != null) {
        if (st.model.pages.length <= 1) return;
        var box = root.querySelector('[data-rse-pconfirm="' + d.rsePdel + '"]');
        box.hidden = false;
        box.querySelector('[data-rse-pdel-no]').focus();
        return;
      }
      if (d.rsePdelNo != null) { root.querySelector('[data-rse-pconfirm="' + d.rsePdelNo + '"]').hidden = true; return; }
      if (d.rsePdelYes != null) {
        var j = +d.rsePdelYes;
        change(function () {
          st.model.pages.splice(j, 1);
          st.page = clamp(st.page > j ? st.page - 1 : st.page, 0, st.model.pages.length - 1);
          st.sel = '';
        });
        return;
      }
      if ('rseDel' in d) return remove();
      if (d.rseSwatch) { applyColor(d.rseSwatch, d.color); return; }
      if (d.rsePal) {
        var pal = style().palette.length ? style().palette.slice() : PALETTE.slice(), c = d.rsePal, at = pal.indexOf(c);
        if (at === -1) pal.push(c); else if (pal.length > 1) pal.splice(at, 1);
        change(function () { st.model.style = Object.assign(style(), { palette: PALETTE.filter(function (x) { return pal.indexOf(x) !== -1; }) }); });
        return;
      }
      if (t.matches('[data-rse-el]')) {
        if (st.sel !== t.dataset.rseEl) { st.sel = t.dataset.rseEl; st.lastTag = ''; render(); }
        var again = canvas.querySelector('[data-rse-el="' + st.sel + '"]');
        if (again) again.focus({ preventScroll: true });
      }
    });
    function applyColor(name, c) {
      c = String(c || '').toUpperCase();
      if (!HEX.test(c)) return;
      if (name === 'background') { change(function () { page().background = c; }, 'bg:' + st.page); return; }
      setting(name, c);
    }
    // A press on the page itself (not an element) clears the selection.
    canvas.addEventListener('dblclick', function (e) {
      var t = e.target.closest && e.target.closest('[data-rse-el]');
      if (!t) return;
      var el = page().elements.filter(function (x) { return x.id === t.getAttribute('data-rse-el'); })[0];
      if (el && el.type === 'widget') editWidget(el);
    });
    canvas.addEventListener('click', function (e) {
      if (e.target === canvas && st.sel) { st.sel = ''; render(); }
    });
    root.addEventListener('submit', function (e) {
      var f = e.target;
      if (f.dataset.rseRename == null) return;
      e.preventDefault();
      var i = +f.dataset.rseRename, v = f.querySelector('input[name=name]').value.replace(/\s+/g, ' ').trim().slice(0, 80);
      change(function () { st.model.pages[i].name = v; });
    });
    if (window.SeptDateControl) {
      window.SeptDateControl.bind(root, function (c) {
        if (c.compare) { setData(function (dd) { dd.compare = c.compare === 'prev'; }); return; }
        if (c.preset === 'custom') { setData(function (dd) { dd.range = 'custom'; dd.start = c.from; dd.end = c.to; }); return; }
        if (c.preset) setData(function (dd) { dd.range = c.preset; dd.start = ''; dd.end = ''; });
      });
    }
    var libTimer = null;
    root.addEventListener('input', function (e) {
      if (e.target.matches && e.target.matches('[data-rse-lib-q]')) {
        st.lib.q = e.target.value;
        clearTimeout(libTimer);
        libTimer = setTimeout(function () { loadLib().then(function () {
          var qn = $('[data-rse-lib-q]'); if (qn) { qn.focus(); qn.setSelectionRange(qn.value.length, qn.value.length); } }); }, 250);
        return;
      }
      var t = e.target, d = t.dataset;
      if ('rseTitle' in d) {
        var v = t.value.replace(/\s+/g, ' ').trim();
        if (!v) { say('Name the report. The last name is kept until you do.'); return; }
        say('');
        change(function () { st.model.name = v.slice(0, 80); }, 'title');
        return;
      }
      if (d.rseSet === 'text') {
        setting('text', t.value.slice(0, MAX_TEXT));
        return;
      }
      if (d.rseSet === 'url') {
        var u = t.value.trim(), er = root.querySelector('[data-rse-url-err]');
        var ok = urlOk(u);
        if (er) { er.hidden = ok; er.textContent = ok ? '' : 'Use an image address that starts with https:// and has no spaces or quotes. The last good one is kept.'; }
        if (ok) setting('url', u);
        return;
      }
      if (d.rseSet === 'alt') { setting('alt', t.value.slice(0, 160)); return; }
      if (d.rseSet && t.type === 'color') { applyColor(d.rseSet, t.value); return; }
    });
    root.addEventListener('change', function (e) {
      var c = e.target, cd = c.dataset || {};
      if ('rseLibSource' in cd || 'rseLibType' in cd) {
        st.lib.source = $('[data-rse-lib-source]').value; st.lib.type = $('[data-rse-lib-type]').value;
        loadLib();
        return;
      }
      var t = e.target, d = t.dataset;
      if (d.rseView) {
        st.view[d.rseView] = t.checked;
        renderCanvas();
        return;
      }
      if (d.rseStyle) {
        var v = t.type === 'checkbox' ? t.checked : parseInt(t.value, 10);
        if (d.rseStyle === 'font_size') { if (!(v >= 10 && v <= 24)) { t.value = style().font_size; return; } }
        change(function () { var s = style(); s[d.rseStyle] = v; st.model.style = s; });
        return;
      }
      if (d.rseNone) {
        var inp = root.querySelector('input[type=color][data-rse-set="' + d.rseNone + '"]');
        setting(d.rseNone, t.checked ? '' : (inp ? inp.value.toUpperCase() : '#9CA3AF'));
        return;
      }
      if (!d.rseSet || t.type === 'color' || d.rseSet === 'text' || d.rseSet === 'url' || d.rseSet === 'alt') return;
      if (d.rseSet === 'size') {
        var n = parseInt(t.value, 10);
        if (!(n >= 8 && n <= 120)) { t.value = selected().settings.size; return; }
        setting('size', n);
      } else if (d.rseSet === 'bold') setting('bold', t.checked);
      else if (d.rseSet === 'shape') {
        var el = selected(), k = t.value;
        change(function () {
          el.settings.shape = k;
          if (k === 'line') { el.settings.fill = ''; el.h = 2; } else if (el.h < 20) el.h = Math.min(160, H - el.y);
        });
      } else setting(d.rseSet, t.value);
    });

    // Keys: arrows move the chosen element (Shift for 10), Delete removes it.
    root.addEventListener('keydown', function (e) {
      var t = e.target;
      if (t.closest && t.closest('input, textarea, select, [contenteditable]')) return;
      if (t.closest && t.closest('[data-rse-wed], #rse-addw')) return;
      var mod = e.ctrlKey || e.metaKey;
      if (mod && (e.key === 'z' || e.key === 'Z')) { e.preventDefault(); if (e.shiftKey) redo(); else undo(); return; }
      if (mod && (e.key === 'y' || e.key === 'Y')) { e.preventDefault(); redo(); return; }
      var el = selected();
      if (!el || !canvas.contains(t) && t !== canvas) return;
      var step = e.shiftKey ? 10 : 1, dx = 0, dy = 0;
      if (e.key === 'ArrowLeft') dx = -step; else if (e.key === 'ArrowRight') dx = step;
      else if (e.key === 'ArrowUp') dy = -step; else if (e.key === 'ArrowDown') dy = step;
      else if (e.key === 'Delete' || e.key === 'Backspace') { e.preventDefault(); remove(); return; }
      else return;
      e.preventDefault();
      moveTo(el, el.x + dx, el.y + dy, 'key:' + el.id);
      var again = canvas.querySelector('[data-rse-el="' + el.id + '"]');
      if (again) again.focus({ preventScroll: true });
    });

    // Drag to move, the corner handle to resize (pointer events).
    var drag = null;
    canvas.addEventListener('pointerdown', function (e) {
      var node = e.target.closest && e.target.closest('[data-rse-el]');
      if (!node || e.button > 0) return;
      var id = node.dataset.rseEl;
      if (st.sel !== id) { st.sel = id; st.lastTag = ''; render(); node = canvas.querySelector('[data-rse-el="' + id + '"]'); }
      var el = selected();
      if (!el) return;
      drag = { id: id, mode: e.target.hasAttribute('data-rse-handle') ? 'size' : 'move', sx: e.clientX, sy: e.clientY,
        x: el.x, y: el.y, w: el.w, h: el.h, tag: 'drag:' + id + ':' + Date.now() + Math.random(), moved: false };
      if (node && node.setPointerCapture && e.pointerId != null) { try { node.setPointerCapture(e.pointerId); } catch (x) { /* jsdom */ } }
      e.preventDefault();
    });
    var frame = 0, lastMove = null;
    function onMove(e) {
      if (!drag || !st.model) return;
      lastMove = { clientX: e.clientX, clientY: e.clientY };
      if (frame) return;
      // One redraw a frame, however fast the pointer moves.
      frame = (window.requestAnimationFrame || function (f) { return setTimeout(f, 16); })(applyMove);
    }
    function applyMove() {
      frame = 0;
      var e = lastMove;
      lastMove = null;
      if (!e || !drag || !st.model) return;
      var el = selected();
      if (!el || el.id !== drag.id) { drag = null; return; }
      var dx = (e.clientX - drag.sx) / st.scale, dy = (e.clientY - drag.sy) / st.scale;
      if (!drag.moved && Math.abs(dx) < 2 && Math.abs(dy) < 2) return;
      drag.moved = true;
      if (drag.mode === 'move') moveTo(el, drag.x + dx, drag.y + dy, drag.tag);
      else {
        var minH = el.type === 'shape' ? 2 : 4;
        var w = clamp(Math.round(drag.w + dx), 4, W - el.x), h = clamp(Math.round(drag.h + dy), minH, H - el.y);
        if (el.type === 'shape' && el.settings.shape === 'line') h = el.h;
        if (w !== el.w || h !== el.h) change(function () { el.w = w; el.h = h; }, drag.tag);
      }
    }
    function onUp() {
      if (!drag) return;
      if (frame) { (window.cancelAnimationFrame || clearTimeout)(frame); frame = 0; }
      applyMove();
      var id = drag.id;
      drag = null;
      var node = canvas.querySelector('[data-rse-el="' + id + '"]');
      if (node) node.focus({ preventScroll: true });
    }

    // A field losing focus ends its run of typing: the next edit is its own undo step.
    root.addEventListener('focusout', function (e) {
      if (e.target.matches && e.target.matches('input, textarea, select')) st.lastTag = '';
    });

    // Panels this script opens by a button (the page list and the settings on a phone).
    root.addEventListener('click', function (e) {
      var b = e.target.closest && e.target.closest('[data-rse-open]');
      if (!b) return;
      var p = document.getElementById(b.getAttribute('aria-controls'));
      var open = b.getAttribute('aria-expanded') === 'true';
      b.setAttribute('aria-expanded', open ? 'false' : 'true');
      p.hidden = open;
      if (!open) { var f = p.querySelector('button, input, select, textarea'); if (f) f.focus({ preventScroll: true }); }
    });

    // Listeners on the document and the window, removed when Turbo replaces the page.
    var bound = [], ro = null, dead = false;
    function on(target, type, fn) { target.addEventListener(type, fn); bound.push([target, type, fn]); }
    function alive() {
      if (dead) return false;
      if (!root.isConnected) { destroy(); return false; }
      return true;
    }
    function destroy() {
      if (dead) return;
      flush();
      dead = true;
      clearTimeout(st.timer);
      st.timer = null;
      clearTimeout(st.readTimer);
      if (st.readCtl && st.readCtl.abort) st.readCtl.abort();
      st.readCtl = null;
      bound.forEach(function (b) { b[0].removeEventListener(b[1], b[2]); });
      bound = [];
      if (ro) ro.disconnect();
    }
    on(document, 'pointermove', function (e) { if (alive()) onMove(e); });
    on(document, 'pointerup', function () { if (alive()) onUp(); });
    on(window, 'resize', function () { if (alive() && st.model) refit(); });
    if (window.ResizeObserver) { ro = new window.ResizeObserver(function () { if (st.model && root.isConnected) refit(); }); ro.observe(stage); }
    on(window, 'pagehide', function () { if (alive()) flush(); });
    on(document, 'visibilitychange', function () { if (alive() && document.visibilityState === 'hidden') flush(); });
    on(window, 'beforeunload', function (e) {
      if (!alive()) return;
      // Asked before sending, so a change the close can still send asks nothing.
      var ask = stranded();
      flush();
      if (ask) { e.preventDefault(); e.returnValue = ''; }
    });
    on(document, 'turbo:before-visit', function (e) {
      if (!alive() || !st.dirty) return;
      // The person was told the last change could not be saved: this time they leave.
      if (st.leaveFailed) { st.leaveFailed = false; return; }
      // Hold the visit, finish the saves, then go on.
      e.preventDefault();
      if (st.leaving) return;
      st.leaving = true;
      var url = e.detail && e.detail.url;
      drain().then(function (ok) {
        st.leaving = false;
        if (!ok || st.dirty) {
          st.leaveFailed = true;
          say(st.conflict
            ? 'This report changed somewhere else, so your change was not saved. Reload to get the latest, or leave again to go without it.'
            : st.unread
              // Round 925: an unread answer is never said as not saved.
              ? 'Your last save could not be confirmed, so you are still here. Reload to check it, or leave again to go without it.'
              : 'Your last change could not be saved, so you are still here. Try Save, or leave again to go without it.');
          return;
        }
        if (window.Turbo && window.Turbo.visit) window.Turbo.visit(url);
        else if (url) window.location.href = url;
      });
    });
    on(document, 'turbo:before-render', function () { destroy(); });

    // ---------------------------------------------------------------- load
    var ready = fetch(conf.model, { credentials: 'same-origin', headers: { Accept: 'application/json' } }).then(function (r) {
      if (!r.ok) throw new Error(String(r.status));
      return r.json();
    }).then(function (j) {
      st.model = { name: j.name, client: j.client || '', size: j.size || '16:9', pages: j.pages,
        style: Object.assign({}, STYLE, j.style || {}), data: Object.assign(clone(DATA0), j.data || {}) };
      st.revision = j.revision;
      st.versions = j.versions || [];
      root.classList.add('is-ready');
      render();
      if (st.mode === 'real') readReal();
      setStatus('saved');
      return true;
    }, function () {
      say('The report could not be opened just now. Reload the page to try again.');
      return false;
    });

    return {
      ready: ready,
      state: st,
      save: save,
      flush: flush,
      undo: undo,
      redo: redo,
      drain: drain,
      destroy: destroy,
      stranded: stranded,
      root: root,
      setMode: setMode,
      readReal: readReal,
      editWidget: editWidget,
      CONFLICT: CONFLICT
    };
  }

  function boot() {
    var root = document.querySelector('[data-rs-editor]');
    var old = window.SeptReportEditor.current;
    if (old && old.root !== root) { old.destroy(); window.SeptReportEditor.current = null; }
    if (!root || root.dataset.rseBound) return;
    root.dataset.rseBound = '1';
    window.SeptReportEditor.current = start(root);
  }
  window.SeptReportEditor = { boot: boot, current: null };
  // A cached copy of the page holds no editor: it is drawn again on the way back.
  document.addEventListener('turbo:before-cache', function () {
    var root = document.querySelector('[data-rs-editor]');
    if (root) { delete root.dataset.rseBound; root.innerHTML = ''; }
  });
  document.addEventListener('DOMContentLoaded', boot);
  document.addEventListener('turbo:load', boot);
  if (document.readyState !== 'loading') boot();
})();
