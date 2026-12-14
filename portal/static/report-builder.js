/* Dashboards (round 145): the builder on a named dashboard, and on a client's
   own read only view of one. A named dashboard is the agency's own layout and
   applies to every client. The client (Filters, top right) and the dates (the
   presets, compare, a range of its own) come from the page header, so this
   script never chooses either (Jefe, Oct 3). The engine and the editor are
   Codex's builder; round 145 moved the layouts from each client to the agency.
   Turbo: it boots on every load that carries the root, once per root, and its
   document and window listeners are added once. */
(() => {
  'use strict';
  if (window.DashboardBuilder) return;
  // Round 204: where this script was served from, so the globe's land file
  // loads from beside it with the same version.
  const globeScript = document.currentScript?.src || '';
  let current = null;
  // Round 1062 (Codex C1061-1): a failed editor stylesheet is remembered by
  // this script, not by one dashboard, so a Turbo visit to another dashboard
  // does not forget it. The failed link was removed; without this mark the
  // next mount saw no link and drew the editor unstyled.
  let edSheetFailed = false;
  // Round 159: host() mounts this builder inside another page (Report
  // Studio): its widget editor (Data, Filters, Styles) and its card drawing,
  // with the host's own save. Nothing else of the dashboard is drawn there.
  window.DashboardBuilder = {
    current: () => current,
    host: (root, cfg, hooks) => mount(root, Object.assign({}, cfg, { hosted: true }), hooks || {}),
  };

  function boot() {
    const root = document.getElementById('report-builder');
    if (!root || root.dataset.rbBound === '1') return;
    const holder = document.getElementById('report-config');
    let cfg = null;
    try {
      cfg = JSON.parse(holder ? holder.textContent : '');
    } catch {
      cfg = null;
    }
    root.dataset.rbBound = '1';
    current?.stop();
    current = null;
    if (!cfg || !cfg.dashboard || !cfg.definition || !cfg.catalog) {
      root.innerHTML = '<p class="rb-empty" role="alert">This dashboard could not be opened. Reload the page.</p>';
      return;
    }
    current = mount(root, cfg);
  }

  function mount(root, cfg, hooks) {
    const hosted = cfg.hosted ? hooks || {} : null;
    // Capture this page's element so a late response cannot update another page.
    const configElement = document.getElementById('report-config');
    function cacheSaved(result) {
      cfg.definition = copy(result.definition);
      cfg.dashboard = { ...cfg.dashboard, revision: result.revision, name: result.name,
        history: copy(result.history || []) };
      // Turbo restores this JSON after clearing the rendered editor. Cache only
      // acknowledged server state, never a newer unsaved draft.
      if (configElement) configElement.textContent = JSON.stringify(cfg).replace(/</g, '\\u003c');
    }
    const copy = (x) => JSON.parse(JSON.stringify(x)),
      esc = (x) =>
        String(x ?? '').replace(
          /[&<>"']/g,
          (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
        );
    const uid = (p) =>
      p + '-' + (globalThis.crypto?.randomUUID?.() || Math.random().toString(36).slice(2)).slice(0, 12);
    const params = new URLSearchParams(location.search);
    const clientView = !!cfg.client_view;
    const client = cfg.client && cfg.client.slug ? cfg.client : null;
    const pacingSets = Array.isArray(cfg.pacing_datasets) ? cfg.pacing_datasets : [];
    // Round 148: what a card waits for (a connector, data not pulled yet, or a
    // chart type not built yet), named by the server's registry.
    const deps = cfg.dependencies || {};
    const futureKinds = cfg.future_kinds || {};
    // Round 736: a view opens with only the datasets its cards read. The
    // full catalog (and, for editors, the starting layouts) is read once,
    // before Customize or Add filter needs it. Resolves true when it is here.
    let fullRead = null,
      opening = false;
    function ensureFull() {
      if (cfg.catalog_full !== false || !cfg.catalog_url) return Promise.resolve(true);
      if (!fullRead)
        fullRead = fetch(cfg.catalog_url, { headers: { Accept: 'application/json' }, credentials: 'same-origin' })
          .then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
          .then((j) => {
            if (!j || typeof j.catalog !== 'object' || !j.catalog) throw new Error('shape');
            cfg.catalog = Object.assign({}, cfg.catalog, j.catalog);
            if (j.defaults && typeof j.defaults === 'object') cfg.defaults = j.defaults;
            cfg.catalog_full = true;
            return true;
          })
          .catch(() => {
            fullRead = null;
            return false;
          });
      return fullRead;
    }
    const state = {
      definition: copy(cfg.definition),
      name: String(cfg.dashboard.name || ''),
      revision: cfg.dashboard.revision,
      history: copy(cfg.dashboard.history || []),
      editing: !!(cfg.can_edit && cfg.edit && !clientView),
      selected: null,
      page: params.get('page') || '',
      window: copy(cfg.window),
      filters: copy(cfg.definition.filters || []),
      results: {},
      dirty: false,
      undo: [],
      redo: [],
      queryEpoch: 0,
      pagination: {},
      // Round 308 (P4): values a viewer typed into a chart rule its editor
      // let viewers change, {card id: {rule index: {field, op, value}}}.
      // They change what this page reads, never the saved dashboard.
      viewRules: {},
      oneSeq: {},
      sorts: {},
      search: '',
      libraryDataset: '',
      message: '',
      isError: false,
      saveBusy: false,
      // Round 151a: the widget editor. drawer is {id, page, draft, tab,
      // opener, search, error, busy} while a card is being edited; more,
      // confirmDelete and moving name the card whose menu, delete question or
      // move form is open.
      drawer: null,
      more: null,
      confirmDelete: null,
      moving: null,
      // Round 152c: sections (the tabs). picker is the "Create a new section"
      // panel while open; confirmPage asks before a section is deleted;
      // naming holds "Save this section as a template" while it is open.
      picker: null,
      confirmPage: false,
      naming: null,
    };
    let controller = null;
    // Round 1055: the editor lives in report-builder-edit.js. A named or a
    // client's dashboard loads only this file; the editor is asked for once,
    // on the first editor action, and made here when its script is present.
    // The view and the editor agree on this number. A tab left open across a
    // deploy can fetch a newer editor than its own view; the editor then
    // refuses, and the page asks for a reload instead of breaking.
    const EDITOR_VERSION = 1;
    let E = null,
      edLoading = false,
      edFailed = false;
    // Round 1061: the editor is never made while its stylesheet is still on
    // its way (review N1061-1: a Turbo visit from a dashboard whose sheet had
    // not arrived), nor after the sheet failed to load. A page that brings the
    // rules another way (Report Studio links them up front) is ready at once.
    const edLink = () => document.querySelector('link[rel="stylesheet"][href*="report-builder-edit.css"]');
    // Round 1062 (Codex C1061-1): the editor's rules are ready when their
    // link has loaded. With no link, they are ready only while no load of
    // them has failed (a page that inlines them); after a failure, Customize
    // asks for the sheet again before the editor is made.
    const edSheetReady = () => {
      const link = edLink();
      return link ? !!link.sheet : !edSheetFailed;
    };
    function editor() {
      if (!E && edSheetReady() && window.DashboardBuilderEditor) {
        try {
          E = window.DashboardBuilderEditor({ v: EDITOR_VERSION, root, cfg, uid, state, canEdit, blocked, fieldMetric, touch, activePage, selected, toast, esc, button, SOURCE_MARKS, options, api, render, syncUrl, cssq, client, deps, futureKinds, pacingSets, ruleText, KINDS, PLOTS, kindLabel, OPERATORS, NO_VALUE, colors, FORMATS, palettes, copy, hosted, globeReady, payload, scoped, address, ruleValue, cacheSaved, queryOne, MAX_SECTIONS, filterDialog, hiddenSections, stepFilters, query });
        } catch (err) {
          E = null;
        }
      }
      return E;
    }
    const ed = (k, ...x) => (editor() ? E[k](...x) : '');
    function loadEditor(b) {
      if (edLoading) return;
      edLoading = true;
      // Round 1062 (Codex C1055-1): what was asked for is kept apart from the
      // button, since a redraw while the editor loads (a section tab, say)
      // replaces the button.
      const asked = b?.dataset.action || '';
      if (b) b.disabled = true;
      toast('Opening the editor…');
      // Round 1061 (T148R round B): the editor's stylesheet comes with its
      // script, from beside it with the same version; the editor opens once
      // both are in, so it never draws unstyled. A page that already has it
      // (Report Studio loads it up front) is not asked again.
      const sheetHref = globeScript
        ? globeScript.replace(/report-builder\.js/, 'report-builder-edit.css')
        : '/static/report-builder-edit.css';
      let sheet = edLink();
      let waiting = 2,
        sheetFailed = false,
        scriptEv = null;
      edSheetFailed = false;
      let sheetSettled = false;
      const sheetIn = (ev) => {
        if (sheetSettled) return;
        sheetSettled = true;
        if (ev.type === 'error') {
          sheetFailed = edSheetFailed = true;
          sheet.remove();
        }
        if (--waiting === 0) done(scriptEv);
      };
      if (sheet?.sheet) {
        waiting = 1;
      } else {
        if (!sheet) {
          sheet = document.createElement('link');
          sheet.rel = 'stylesheet';
          sheet.href = sheetHref;
          document.head.appendChild(sheet);
        }
        // A link already in the page but still loading is waited for too.
        sheet.addEventListener('load', sheetIn, { once: true });
        sheet.addEventListener('error', sheetIn, { once: true });
        // Review N1061-3: a link that already failed may never fire again in
        // some browsers; after 15 seconds the wait counts as a failed load.
        setTimeout(() => sheetIn({ type: 'error' }), 15000);
      }
      const s = document.createElement('script');
      s.src = globeScript ? globeScript.replace(/report-builder\.js/, 'report-builder-edit.js') : '/static/report-builder-edit.js';
      s.async = true;
      s.onload = s.onerror = (ev) => {
        scriptEv = ev;
        if (--waiting === 0) done(ev);
      };
      const done = (ev) => {
        edLoading = false;
        if (!root.isConnected) return;
        if (b) b.disabled = false;
        const made = ev.type === 'load' && !sheetFailed ? editor() : null;
        if (made) {
          edFailed = false;
          toast('');
          if (b?.isConnected) b.click();
          else if (state.editing) render();
          else if (asked === 'edit') {
            // The Customize button was redrawn while the editor loaded: press
            // the one on the page now, so one press still opens the editor.
            const now = root.querySelector('[data-action="edit"]');
            if (now && !now.disabled) now.click();
          }
          return;
        }
        s.remove();
        edFailed = true;
        const stale = ev.type === 'load' && !sheetFailed && !!window.DashboardBuilderEditor;
        // A page opened in Customize (?edit=1) goes back to the view rather
        // than keeping inputs that nothing listens to.
        if (state.editing) {
          state.editing = false;
          render();
        }
        toast(stale ? 'Reload the page to edit.' : 'The editor did not load. Try again.', true);
      };
      document.head.appendChild(s);
    }
    const palettes = ['#3F83E8', '#36a38a', '#8661d1', '#ce8c31', '#d55c78'];
    const activePage = () => state.definition.pages.find((p) => p.id === state.page) || state.definition.pages[0];
    const hiddenSections = () => activePage().hidden_sections || (activePage().hidden_sections = []);
    const selected = () => activePage().widgets.find((w) => w.id === state.selected);
    const canEdit = () => !!cfg.can_edit && !clientView;
    const options = (pairs, value) =>
      pairs.map(([v, l]) => `<option value="${esc(v)}" ${v === value ? 'selected' : ''}>${esc(l)}</option>`).join('');
    const button = (action, label, attrs = '') =>
      `<button type="button" data-action="${action}" ${attrs}>${label}</button>`;
    const fieldMetric = (ds, id) => cfg.catalog[ds]?.fields[id];
    const blocked = (ds) => !ds || ['unsupported', 'permission_restricted', 'waiting'].includes(ds.status);
    function waitsFor(w) {
      // The same rule as report_catalog.waiting_on: the chart type, the
      // dataset, then every field the card uses. [] means it can be live.
      if (!w || w.kind === 'text') return [];
      const out = [];
      if (futureKinds[w.kind]) out.push(futureKinds[w.kind]);
      const ds = cfg.catalog[w.dataset];
      if (ds) {
        if (ds.waits) out.push(ds.waits);
        const used = [w.dimension, ...(w.metrics || []), ...(w.filters || []).map((f) => f && f.field)];
        for (const name of used) {
          const f = ds.fields[name];
          if (f && f.waits) out.push(f.waits);
        }
      }
      return [...new Set(out)];
    }
    const CHART_DATA_SAYS = ' The data it needs is already in the warehouse; when the chart exists';
    function waitingBlock(w, ids) {
      const items = ids.map((id) => Object.assign({ id, kind: 'data', label: id, message: '' }, deps[id] || {}));
      // Round 185: a card that also waits for data never says its data is
      // already in the warehouse (report_catalog.waiting_detail, the same rule).
      if (items.some((d) => d.kind !== 'widget')) {
        items.forEach((d) => {
          if (d.kind === 'widget') d.message = String(d.message).replace(CHART_DATA_SAYS, ' When the chart exists');
        });
      }
      const heading = { connector: 'Connector needed', data: 'Data not pulled yet', widget: 'Chart not built yet' };
      const connector = items.some((d) => d.kind === 'connector');
      return `<div class="rb-waiting rb-waiting-${esc(items[0].kind)}" data-waiting="${esc(ids.join(' '))}" style="min-height:${Math.max(64, (w.height || 300) - 110)}px"><span class="rb-waiting-kind">${esc(heading[items[0].kind] || 'Waiting')}</span><strong>Waiting for ${esc(items.map((d) => d.label).join(' and '))}</strong>${items.map((d) => `<p>${esc(d.message)}</p>`).join('')}${connector && cfg.connections ? `<a href="${esc(cfg.connections)}">Open Connections ↗</a>` : ''}</div>`;
    }
    const scoped = () => state.filters.concat(activePage().filters || []);
    function address(path) {
      if (!cfg.key) return cfg.endpoint + path;
      return cfg.endpoint + path + (path.includes('?') ? '&' : '?') + 'k=' + encodeURIComponent(cfg.key);
    }
    function payload(extra) {
      // The agency's side names the client chosen in Filters; a client's own
      // view is already that client's.
      return JSON.stringify(clientView ? extra : Object.assign(extra, { client: client.slug }));
    }
    function refusal(status) {
      if (status === 403) return 'Your access to this dashboard changed. Reload the page.';
      if (status === 404) return 'This dashboard or client is no longer here. Reload the page.';
      if (status === 409) return 'This dashboard changed elsewhere. Reload it before saving; your edits are still on screen.';
      if (status === 413) return 'This dashboard is too large to save. Remove a page or some charts.';
      return 'This request could not be completed. Try again in a minute.';
    }
    function toast(msg, error = false) {
      state.message = msg;
      state.isError = error;
      const el = root.querySelector('.rb-status');
      if (el) {
        el.textContent = msg;
        el.classList.toggle('error', error);
      }
    }
    // An undo step is a copy of the layout. When the step itself changed the
    // dashboard's filters (reset, restore a revision), the filters it replaced
    // are kept here against that copy, so Undo and Redo put them back too.
    const stepFilters = new WeakMap();
    function touch(fn) {
      state.undo.push(copy(state.definition));
      const step = state.undo[state.undo.length - 1];
      const heldFilters = copy(state.filters || []);
      if (state.undo.length > 35) state.undo.shift();
      state.redo = [];
      // TR-153B-5: a custom metric or dimension link the capture handlers
      // below mark to drop goes after the undo copy, so Undo brings it back.
      const drop = state.dropRef;
      state.dropRef = null;
      drop?.();
      fn();
      if (JSON.stringify(state.filters || []) !== JSON.stringify(heldFilters)) stepFilters.set(step, heldFilters);
      state.dirty = true;
      render();
      query();
    }
    function syncUrl() {
      try {
        const u = new URL(location.href);
        u.searchParams.set('page', activePage().id);
        if (state.editing && canEdit()) u.searchParams.set('edit', '1');
        else u.searchParams.delete('edit');
        // Turbo keeps its restoration state in history.state; it stays as is.
        history.replaceState(history.state, '', u.pathname + u.search + u.hash);
      } catch {
        /* the address is a convenience; the dashboard works without it */
      }
    }
    function fmt(v, field, currency, w) {
      if (v === null || v === undefined || !Number.isFinite(Number(v))) return 'Not available';
      // Round 151a: a widget's number format and decimal places; auto is the
      // field's own unit, as before.
      const chosen = w?.number_format && w.number_format !== 'auto' ? w.number_format : '';
      const unit = chosen || field?.unit;
      const places = Number.isInteger(w?.decimals) ? w.decimals : null;
      const digits = (fallback) =>
        places === null ? { maximumFractionDigits: fallback } : { minimumFractionDigits: places, maximumFractionDigits: places };
      const n = Number(v);
      // QA-151A-1: an amount of money stays money whatever the format: it
      // keeps its currency and its "Currency needed" guard, and Compact
      // shortens it ($74.1K). Number or Percent never strip the currency.
      if (field?.unit === 'money' || chosen === 'money') {
        if (!/^[A-Z]{3}$/.test(currency || '')) return 'Currency needed';
        return new Intl.NumberFormat('en-US', {
          style: 'currency',
          currency,
          ...(chosen === 'compact' ? { notation: 'compact', ...digits(1) } : digits(Math.abs(n) >= 1000 ? 0 : 2)),
        }).format(n);
      }
      if (unit === 'percent') return new Intl.NumberFormat('en-US', { style: 'percent', ...digits(1) }).format(n);
      if (unit === 'compact') return new Intl.NumberFormat('en-US', { notation: 'compact', ...digits(1) }).format(n);
      if (unit === 'multiple') return n.toFixed(places ?? 2) + '×';
      if (unit === 'seconds') {
        const t = Math.round(Math.abs(n)),
          mins = Math.floor(t / 60);
        return (n < 0 ? '-' : '') + (mins ? `${mins}m ${String(t % 60).padStart(2, '0')}s` : `${t}s`);
      }
      return new Intl.NumberFormat('en-US', digits(Number.isInteger(n) ? 0 : 2)).format(n);
    }
    async function api(path, method = 'GET', data) {
      const r = await fetch(address(path), {
        method,
        headers: { 'Content-Type': 'application/json', 'X-Report-Token': cfg.token },
        body: data ? JSON.stringify(data) : undefined,
        credentials: 'same-origin',
        cache: 'no-store',
      });
      // Round 924: an answer that is not JSON (a server error page, or the sign in page a write is
      // sent to after a session ended) never reads as success: before, it came back as {}, so a delete
      // said it was done, a template save said "Saved undefined" and a template use added an empty
      // card. A read says to try again; a write says to reload and check, and
      // never claims nothing changed. The known refusals keep their own words.
      let result;
      try {
        result = await r.json();
      } catch {
        result = undefined;
      }
      if (!result || typeof result !== 'object') {
        if (!r.ok && [403, 404, 409, 413].includes(r.status)) throw new Error(refusal(r.status));
        throw new Error(method === 'GET'
          ? 'This could not be read just now. Try again in a minute.'
          : 'The answer could not be read. Reload the page to check before you try again.');
      }
      if (!r.ok) throw new Error(result.error || result.message || refusal(r.status));
      return result;
    }
    function rename(name) {
      if (!name || name === state.name) return;
      const before = state.name;
      state.name = name;
      document.querySelectorAll('.dash-picker .dash-title').forEach((el) => (el.textContent = name));
      document.querySelectorAll('[data-dash-choice]').forEach((el) => {
        if (el.dataset.dashChoice === cfg.dashboard.id) el.textContent = name;
      });
      if (before && document.title.includes(before)) document.title = document.title.replace(before, name);
    }
    async function load() {
      if (!canEdit()) return;
      if (state.dirty && !confirm('Discard unsaved layout changes and load the saved dashboard?')) return;
      try {
        const r = await api('/definition');
        cacheSaved(r);
        state.definition = r.definition;
        state.filters = copy(r.definition.filters || []);
        state.revision = r.revision;
        state.history = r.history || [];
        rename(r.name);
        state.dirty = false;
        state.undo = [];
        state.redo = [];
        state.selected = null;
        render();
        query();
        toast('Saved dashboard loaded.');
      } catch (e) {
        toast(e.message, true);
      }
    }
    async function save() {
      if (!canEdit() || state.saveBusy || state.drawer?.busy) return;
      state.saveBusy = true;
      const definition = copy(state.definition);
      definition.filters = copy(state.filters);
      state.definition.filters = copy(state.filters);
      render();
      try {
        const r = await api('/definition', 'PUT', { revision: state.revision, definition });
        cacheSaved(r);
        state.revision = r.revision;
        state.history = r.history || [];
        rename(r.name);
        state.dirty = JSON.stringify(state.definition) !== JSON.stringify(definition);
        toast(state.dirty ? 'Version saved; newer edits remain unsaved.' : 'Saved. Every client sees this layout.');
      } catch (e) {
        toast(e.message, true);
      } finally {
        state.saveBusy = false;
        render();
      }
    }
    function render() {
      state.page = activePage().id;
      if (hosted) {
        // Hosted: only the widget editor, while one is open.
        root.innerHTML = state.editing && state.drawer ? ed('drawer') : '';
        return;
      }
      const p = activePage(),
        w = selected();
      const editing = state.editing && canEdit();
      if (editing && !editor() && !edFailed) loadEditor();
      // The client's name is in the page header; this line says what the
      // numbers cover.
      const reading = client
        ? `Times in ${esc(cfg.timezone || 'the source reporting timezone')} · every connected account`
        : 'No client chosen. Choose one in Filters to see their data.';
      root.innerHTML = `
<div class="rb-top ${client ? '' : 'rb-top-noclient'}"><div class="rb-heading"><small>${reading}</small></div><div class="rb-actions">${canEdit() ? `<span class="rb-chip">${state.dirty ? 'Unsaved changes' : 'Saved layout'} · v${esc(state.revision)}</span>` : ''}${button('print', 'Print or PDF')}${canEdit() ? button('edit', editing ? 'Done customizing' : 'Customize', `class="${editing ? '' : 'btn primary'}"`) : ''}${editing ? button('save', state.saveBusy ? 'Saving…' : 'Save changes', `class="btn primary" ${state.saveBusy ? 'disabled' : ''}`) : ''}</div></div>
<div class="rb-toolbar">${button('filters', '＋ Add filter', 'data-panel-opener aria-haspopup="dialog"')}${button('reset-filters', 'Reset filters', state.filters.length || Object.keys(state.viewRules).length ? '' : 'disabled')}${editing ? button('page-filter', 'Page filter', 'data-panel-opener aria-haspopup="dialog"') : ''}${client ? button('refresh', '↻ Refresh') : ''}${cfg.connections ? `<a href="${esc(cfg.connections)}">Connections ↗</a>` : ''}</div>${viewRulesBar()}
<div class="rb-tabs ${editing ? 'editing' : ''}" role="navigation" aria-label="Dashboard sections">${state.definition.pages.map((page) => sectionTab(page, page.id === p.id, editing)).join('')}${editing ? button('add-section', '＋ Add section', `class="rb-add-section" data-panel-opener aria-haspopup="dialog" aria-controls="rb-section-picker" aria-expanded="${state.picker ? 'true' : 'false'}" ${state.definition.pages.length >= MAX_SECTIONS ? 'disabled title="A dashboard has at most 12 sections."' : ''}`) : ''}${state.filters.map((f, i) => `<span class="rb-chip">${esc(ruleText(f))} ${button('remove-filter', '×', `data-index="${i}" aria-label="Remove filter"`)}</span>`).join('')}</div>
<div class="rb-status ${state.isError ? 'error' : ''}" role="status" aria-live="polite">${esc(state.message || (client ? 'Select a bar, slice or row to filter the dashboard to it.' : 'Choose a client in Filters to see their data.'))}</div>
<div class="rb-layout ${editing ? 'editing' : ''}">${editing ? ed('library') : ''}<section class="rb-canvas" aria-label="Dashboard canvas" tabindex="-1">
${editing ? `<div class="rb-page-editor"><input aria-label="Dashboard name" data-control="title" maxlength="80" value="${esc(state.definition.title)}"><input aria-label="Section name" data-control="page-title" maxlength="80" value="${esc(p.title)}">${button('page-left', '←', `aria-label="Move section left" ${state.definition.pages[0] === p ? 'disabled' : ''}`)}${button('page-right', '→', `aria-label="Move section right" ${state.definition.pages.at(-1) === p ? 'disabled' : ''}`)}${button('duplicate-page', 'Duplicate section', state.definition.pages.length >= MAX_SECTIONS ? 'disabled' : '')}${button('delete-page', 'Delete section', state.definition.pages.length < 2 ? 'disabled' : '')}${button('ask-save-section', 'Save this section as a template', p.widgets.length ? '' : 'disabled title="Add a chart to this section first."')}${button('add-text', '＋ Note')}${button('x-open-lib', '＋ Widget library', `data-opener="page" data-panel-opener aria-haspopup="dialog" aria-controls="rb-widget-library" aria-expanded="${state.x153?.lib ? 'true' : 'false'}"`)}${button('undo', 'Undo', state.undo.length ? '' : 'disabled')}${button('redo', 'Redo', state.redo.length ? '' : 'disabled')}</div>${state.confirmPage ? ed('pageConfirm', p) : ''}${state.naming ? ed('namingForm') : ''}<p class="rb-note">This layout applies to every client. Saving changes it for all of them.</p>` : ''}
${p.filters?.length ? `<p class="rb-note">Page filters: ${esc(p.filters.map(ruleText).join('; '))}${editing ? button('clear-page-filters', 'Clear page filters') : ''}</p>` : ''}${sections(p, editing)}${
        editing
          ? `<div class="rb-hidden"><span class="muted">Hidden:</span>${p.widgets
              .filter((x) => x.hidden)
              .map((x) => button('restore-widget', esc(x.title), `data-id="${esc(x.id)}"`))
              .join('')}${hiddenSections()
              .map((s) => button('restore-section', esc(s), `data-section="${esc(s)}"`))
              .join(
                '',
              )}${!p.widgets.some((x) => x.hidden) && !hiddenSections().length ? '<small>Nothing hidden</small>' : ''}</div><div class="rb-note">Drag cards to reorder. Use ↑ ↓ and the Width setting as keyboard alternatives. A hidden group is hidden for every client; collection continues.</div>`
          : ''
      }
</section>${editing ? ed('inspector', w) : ''}</div>${editing && state.drawer ? ed('drawer') : ''}${editing && state.picker ? ed('picker') : ''}${editing && state.x153?.lib ? ed('widgetLibrary') : ''}`;
      root.querySelectorAll('[data-card-body]').forEach((el) => drawCard(el));
      // Round 152c: in Customize the tabs are one row that scrolls on a
      // phone; the open section is kept in sight.
      const row = root.querySelector('.rb-tabs.editing'),
        open = row?.querySelector('.rb-tab.active');
      if (row && open && row.scrollWidth > row.clientWidth) {
        const left = open.offsetLeft - row.offsetLeft;
        if (left < row.scrollLeft || left + open.offsetWidth > row.scrollLeft + row.clientWidth - 140)
          row.scrollLeft = Math.max(0, left - 16);
      }
    }
    // ---------------------------------------------------------------- Round 152c: sections
    // A dashboard's sections are its tabs. In Customize a tab drags to a new
    // place (mouse, or touch and pen by its grip), Alt with the arrow keys
    // moves the tab in focus, and the ← → buttons do the same. Delete asks
    // first, in the page. Add section opens "Create a new section": the
    // agency's library (server side search, filters, sort and 24 a page),
    // each card a picture of the section with sample figures.
    const MAX_SECTIONS = 12;
    const SOURCE_MARKS = { meta: 'M', gads: 'G', msads: 'MS', ga4: 'GA', search_console: 'SC', linkedin_ads: 'in',
      facebook_organic: 'f', instagram: 'IG', youtube: 'YT', crm: 'CRM', hubspot: 'HS',
      shopify: 'S' };
    function sectionTab(page, active, editing) {
      const attrs = `class="rb-tab ${active ? 'active' : ''}" data-id="${esc(page.id)}" ${active ? 'aria-current="page"' : ''}`;
      if (!editing) return button('page', esc(page.title), attrs);
      return button(
        'page',
        `<span class="rb-tab-grip" data-tab-grip aria-hidden="true">⠿</span>${esc(page.title)}`,
        `${attrs} data-tab-drag aria-keyshortcuts="Alt+ArrowLeft Alt+ArrowRight" title="Drag to move. Alt with the arrow keys moves it too."`,
      );
    }
    function sections(p, editing) {
      const groups = [...new Set(p.widgets.map((w) => w.section))];
      const visible = groups.filter((s) => !hiddenSections().includes(s));
      if (!visible.length || !p.widgets.some((w) => !w.hidden && !hiddenSections().includes(w.section))) {
        const say = editing
          ? 'Add a field from the library, or restore a hidden group, to begin.'
          : canEdit()
            ? 'Choose Customize to add charts. A dashboard you build applies to every client.'
            : 'There are no charts on this page yet.';
        return `<div class="rb-empty"><strong>${canEdit() ? 'Make this dashboard yours' : 'Nothing here yet'}</strong><p>${say}</p></div>`;
      }
      return visible
        .map(
          (section) =>
            `<section class="rb-section"><div class="rb-section-title"><h2>${esc(section)}</h2>${editing ? `<div class="rb-row">${button('section-up', '↑', `data-section="${esc(section)}" aria-label="Move group up"`)}${button('section-down', '↓', `data-section="${esc(section)}" aria-label="Move group down"`)}${button('duplicate-section', 'Duplicate group', `data-section="${esc(section)}"`)}${button('hide-section', 'Hide group', `data-section="${esc(section)}"`)}</div>` : ''}</div><div class="rb-grid">${p.widgets
              .filter((w) => w.section === section && !w.hidden)
              .map(
                (
                  w,
                ) => `<article class="rb-card ${editing && w.id === state.selected ? 'selected' : ''} ${editing && [state.more, state.confirmDelete, state.moving].includes(w.id) ? 'tools-open' : ''}" style="--span:${w.width}" data-widget="${esc(w.id)}" ${editing ? `draggable="true" tabindex="0" data-action="select" data-id="${esc(w.id)}" aria-label="${esc(w.title)}" aria-keyshortcuts="Shift+ArrowLeft Shift+ArrowRight Shift+ArrowUp Shift+ArrowDown"` : ''}>
${editing ? ed('cardTools', w) + ed('resizeHandles', w) : ''}${w.show_header === false ? '' : `<div class="rb-card-head"><div><h3>${esc(w.title)}</h3>${w.show_source === false ? (w.date_override ? '<small>Custom dates</small>' : '') : `<small><span class="rb-source-icon" aria-hidden="true" data-source="${esc(cfg.catalog[w.dataset]?.source || '')}">${esc((cfg.catalog[w.dataset]?.source_label || w.dataset || '?').slice(0, 1))}</span>${esc(cfg.catalog[w.dataset]?.label || w.dataset)}${w.date_override ? ' · Custom dates' : ''}</small>`}</div></div>`}<div class="rb-card-body" data-card-body="${esc(w.id)}"></div><div class="rb-card-foot"><span>${w.kind === 'text' ? 'Note' : w.kind === 'budget' ? 'Plan dates' : w.kind === 'freshness' ? 'Latest reads' : waitsFor(w).length ? 'Waiting' : esc(w.date_override ? `${w.date_override.start} to ${w.date_override.end}` : `${state.window.start} to ${state.window.end}`)}</span><span>${client && !['text', 'budget', 'freshness'].includes(w.kind) && !waitsFor(w).length ? button('details', 'Data details', `data-id="${esc(w.id)}" data-panel-opener aria-haspopup="dialog"`) + button('csv', 'CSV', `data-id="${esc(w.id)}"`) : ''}</span></div></article>`,
              )
              .join('')}</div></section>`,
        )
        .join('');
    }
    // ---------------------------------------------------------------- Round 151a: the widget editor
    // A card's toolbar shows on hover or focus in Customize (always on a
    // touch screen): Edit, Edit filters, Date, Delete (asked first, in the
    // page) and More. Edit opens a drawer with three tabs over a copy of the
    // card; Cancel or Escape drops the copy, Save writes that one card.
    const KINDS = ['scorecard', 'line', 'area', 'bar', 'combo', 'donut', 'table', 'pivot', 'stages', 'text', 'budget', 'creative', 'globe'];
    const PLOTS = [
      ['clustered', 'Clustered'],
      ['stacked', 'Stacked'],
      ['percent', '100 percent stacked'],
    ];
    const FORMATS = [
      ['auto', 'As the field is measured'],
      ['number', 'Number'],
      ['money', 'Money'],
      ['percent', 'Percent'],
      ['compact', 'Compact (12.3K)'],
    ];
    // Round 307 (TapClicks parity P4): every condition a rule can use. A
    // value with * in Is, Is not and the one of lists is a pattern (*YouTube*).
    const OPERATORS = [
      ['eq', 'Is'],
      ['ne', 'Is not'],
      ['in', 'Is one of'],
      ['nin', 'Is not one of'],
      ['contains', 'Contains'],
      ['ncontains', 'Does not contain'],
      ['starts', 'Starts with'],
      ['ends', 'Ends with'],
      ['gt', 'Greater than'],
      ['gte', 'At least'],
      ['lt', 'Less than'],
      ['lte', 'At most'],
      ['between', 'Between'],
      ['empty', 'Is empty'],
      ['nempty', 'Is not empty'],
    ];
    const OP_WORDS = Object.fromEntries(OPERATORS);
    const NO_VALUE = ['empty', 'nempty'];
    // A rule's typed value as the engine takes it; a missing value is said
    // here rather than sent.
    function ruleValue(op, raw) {
      const text = Array.isArray(raw) ? raw.join(', ') : String(raw ?? '');
      if (NO_VALUE.includes(op)) return '';
      if (op === 'in' || op === 'nin') {
        const list = text.split(',').map((x) => x.trim()).filter(Boolean);
        if (!list.length) throw new Error('Give each rule a value, or remove it.');
        return list;
      }
      if (op === 'between') {
        const pair = text.split(/,|\band\b/i).map((x) => x.trim()).filter(Boolean);
        if (pair.length !== 2 || pair.some((x) => !/^-?\d+(\.\d+)?$/.test(x)))
          throw new Error('Between needs two numbers, for example 10, 50.');
        return pair;
      }
      if (!text.trim()) throw new Error('Give each rule a value, or remove it.');
      return text.trim();
    }
    // Round 308: a card as this viewer sees it, with the rule values they
    // changed; a rule edited since (another field or condition) is left as saved.
    const viewKey = (w) => activePage().id + ':' + w.id;
    function asViewed(w) {
      // While customizing, a card reads exactly what is saved (R308-T1).
      const mine = state.editing ? null : state.viewRules[viewKey(w)];
      if (!mine) return w;
      const out = copy(w);
      out.filters = out.filters.map((f, i) => {
        const v = mine[i];
        return v && f.show && v.field === f.field && v.op === f.op ? Object.assign({}, f, { value: v.value }) : f;
      });
      return out;
    }
    function viewRules() {
      const out = [];
      for (const w of activePage().widgets) {
        if (w.hidden || hiddenSections().includes(w.section)) continue;
        (w.filters || []).forEach((f, i) => {
          if (f.show && !NO_VALUE.includes(f.op)) out.push({ w, f, i });
        });
      }
      return out;
    }
    function viewRulesBar() {
      const list = viewRules();
      if (!list.length || state.editing) return '';
      const fields = (w) => cfg.catalog[w.dataset]?.fields || {};
      return `<div class="rb-viewrules" role="group" aria-label="Chart filters you can change">${list
        .map(({ w, f, i }) => {
          const v = state.viewRules[viewKey(w)]?.[i];
          const value = v && v.field === f.field && v.op === f.op ? v.value : f.value;
          const label = `${w.title}: ${fields(w)[f.field]?.label || f.field} ${(OP_WORDS[f.op] || f.op).toLowerCase()}`;
          return `<label>${esc(label)}<input data-viewrule aria-describedby="rb-viewrule-error" data-id="${esc(w.id)}" data-index="${i}" value="${esc(Array.isArray(value) ? value.join(', ') : value)}" ${v ? 'class="rb-changed"' : ''}></label>`;
        })
        .join('')}<small id="rb-viewrule-error" data-viewrule-error role="alert"></small></div>`;
    }
    const ruleText = (f) =>
      `${f.field} ${(OP_WORDS[f.op] || f.op).replace(/ \(.*\)$/, '').toLowerCase()}${NO_VALUE.includes(f.op) ? '' : ' ' + (Array.isArray(f.value) ? f.value.join(f.op === 'between' ? ' and ' : ', ') : f.value)}`;
    const cssq = (v) => String(v).replace(/["\\]/g, '\\$&');
    const colors = () => (Array.isArray(cfg.palette) && cfg.palette.length ? cfg.palette : palettes);
    const kindLabel = (k) =>
      ({ stages: 'Stage activity', combo: 'Combined trend', budget: 'Budget and pacing', freshness: 'Data freshness' })[k] ||
      (futureKinds[k] ? (deps[futureKinds[k]]?.label || k) + ' (waiting)' : k[0].toUpperCase() + k.slice(1));
    function budgetCard(b) {
      const open = b.url ? `<a href="${esc(b.url)}">Open pacing ↗</a>` : '';
      if (b.state !== 'plan')
        return `<div class="rb-empty rb-pacing-empty"><p>${esc(b.message || 'Pacing is not available for this client.')}</p>${open}</div>`;
      const cells = [
        ['Planned', b.planned],
        ['Spent', b.spent],
        ['Remaining', b.remaining],
        ['Expected to date', b.expected],
        ['Daily to finish', b.daily],
        ['Projected total', b.forecast],
        ['Pace', b.pace],
      ];
      return `<div class="rb-budget-head"><span class="rb-verdict rb-tone-${esc(b.tone || 'muted')}">${esc(b.verdict || 'No read')}</span><small>${esc(b.label || 'Platform')} plan · ${esc(b.start)} to ${esc(b.end)}${b.through ? ' · read through ' + esc(b.through) : ''}</small></div><div class="rb-budget">${cells
        .map(([l, v]) => `<div><small>${l}</small><b>${esc(v ?? 'Not calculated')}</b></div>`)
        .join(
          '',
        )}</div>${b.detail ? `<p class="rb-note">${esc(b.detail)}</p>` : ''}<p class="rb-note">${esc(b.note || '')} ${esc(b.rule || '')}</p>${open}`;
    }
    function drawCard(el) {
      const w = activePage().widgets.find((x) => x.id === el.dataset.cardBody);
      if (!w) return;
      if (w.kind === 'text') {
        el.innerHTML = `<p style="white-space:pre-wrap">${esc(w.note || 'Add a note in Chart properties.')}</p>`;
        return;
      }
      const waits = waitsFor(w);
      if (waits.length) {
        // Drawn in the card's own size and place, client or not; the same card
        // is live once its dependency exists.
        el.innerHTML = waitingBlock(w, waits);
        return;
      }
      if (!client) {
        el.innerHTML = '<div class="rb-empty rb-muted">Choose a client in Filters to see data here.</div>';
        return;
      }
      const held = state.results[w.id],
        r = held?._definition === JSON.stringify(w) ? held : null;
      if (!r) {
        el.innerHTML = '<div class="rb-empty" role="status">Loading source data…</div>';
        return;
      }
      if (r.status === 'waiting') {
        el.innerHTML = waitingBlock(w, (r.waits || []).map((d) => d.id));
        return;
      }
      if (r.reason === 'not_connected') {
        el.innerHTML = `<div class="rb-empty rb-not-connected"><strong>${esc(r.connector || 'This source')} not connected</strong><p>${esc(r.message || '')}</p>${cfg.connections ? `<a href="${esc(cfg.connections)}">Connect ${esc(r.connector || 'it')} in Connections ↗</a>` : ''}</div>`;
        return;
      }
      if (r.kind === 'freshness') {
        el.innerHTML = freshnessCard(r);
        return;
      }
      if (!['ok', 'empty'].includes(r.status)) {
        el.innerHTML = `<div class="rb-empty"><strong>Data needed</strong><p>${esc(r.message || r.error || 'This chart could not be loaded.')}</p>${cfg.connections ? `<a href="${esc(cfg.connections)}">Review connections ↗</a>` : ''}${hosted ? '' : button('retry', 'Try again', `data-id="${esc(w.id)}"`)}</div>`;
        return;
      }
      if (r.kind === 'budget' || w.kind === 'budget') {
        el.innerHTML = budgetCard(r.budget || {});
        return;
      }
      if (r.status === 'empty') {
        el.innerHTML =
          '<div class="rb-empty"><strong>Nothing recorded</strong><p>No rows match this source, period and filter selection. This is not a zero result.</p></div>';
        return;
      }
      const metrics = shownMetrics(w, r);
      let content = '';
      if (w.kind === 'scorecard') {
        const m = metrics[0],
          v = r.total[m];
        const detail = !!w.compare_detail;
        const change = w.show_change !== false;
        content = `<div class="rb-value">${esc(fmt(v, r.fields[m], r.currency, w))}</div>${change ? `<div class="rb-comparison">${comparison(r, m, detail)}</div>` : ''}${metrics
          .slice(1)
          .map(
            (m) =>
              `<p><small>${esc(r.fields[m].label)}</small> <b>${esc(fmt(r.total[m], r.fields[m], r.currency, w))}</b>${detail && change ? ` <small class="rb-comparison">${comparison(r, m, true, false)}</small>` : ''}</p>`,
          )
          .join('')}${trend(w, r, [m], true)}`;
      } else if (['line', 'area', 'combo'].includes(w.kind)) content = trend(w, r, metrics);
      else if (w.kind === 'donut') content = donut(w, r);
      else if (w.kind === 'globe') content = globe(w, r);
      else if (['bar', 'stacked', 'stages'].includes(w.kind)) content = bars(w, r, metrics);
      else if (w.kind === 'creative') content = creatives(w, r, metrics);
      else if (w.kind === 'pivot') content = pivot(w, r, metrics[0]);
      else content = table(w, r, metrics);
      const defined = metrics.filter((m) => cfg.catalog[w.dataset]?.fields[m]?.define && r.fields[m]);
      if (w.kind !== 'creative' && defined.length) content += definitions(r, defined);
      if (r.recorded_days < r.expected_days)
        content += `<p class="rb-note">${r.recorded_days} of ${r.expected_days} days have matching rows. Gaps are not zeros; totals cover recorded data.</p>`;
      if (r.ignored_filters?.length)
        content += `<p class="rb-note">Filter scope: ${esc(r.ignored_filters.join('; '))}</p>`;
      if (r.money_note) content += `<p class="rb-note">${esc(r.money_note)}</p>`;
      if (r.range_note) content += `<p class="rb-note">${esc(r.range_note)}</p>`;
      if (w.note) content += `<p class="rb-note" style="white-space:pre-wrap">${esc(w.note)}</p>`;
      el.innerHTML = content;
      if (w.kind === 'globe') globeWire(el);
    }
    function signed(n, field, currency) {
      // An absolute change: points for a rate, the unit's own format otherwise.
      const sign = n > 0 ? '+' : n < 0 ? '-' : '';
      if (field?.unit === 'percent') return `${sign}${Math.abs(n * 100).toFixed(1)} pts`;
      return sign + fmt(Math.abs(n), field, currency);
    }
    function comparison(r, m, detail, period = true) {
      // Round 148: the percent change, and with detail its absolute size and
      // the prior value ("from X"), as the server computed them.
      if (r.comparison === 'off') return 'Comparison off';
      const field = r.fields[m],
        v = r.total?.[m],
        prior = r.prior?.[m],
        c = r.change?.[m] || {};
      const abs = c.absolute !== undefined ? c.absolute : v != null && prior != null ? v - prior : null;
      const pct = c.percent !== undefined ? c.percent : abs != null && prior !== 0 ? abs / Math.abs(prior) : null;
      const when = period ? ` vs ${esc(r.p_start)} to ${esc(r.p_end)}` : '';
      if (r.prior_expected_days && r.prior_recorded_days < r.prior_expected_days)
        // A prior period only partly recorded is not the prior period: no change is shown.
        return `Prior period ${esc(r.p_start)} to ${esc(r.p_end)} partly recorded (${esc(r.prior_recorded_days)} of ${esc(r.prior_expected_days)} days), so no change is shown`;
      const arrow = (n) => (Math.abs(n) < 0.0005 ? '→' : n > 0 ? '↑' : '↓');
      if (!detail) return pct === null ? 'No comparable prior value' : `${arrow(pct)} ${Math.abs(pct * 100).toFixed(1)}%${when}`;
      if (abs === null) return 'No comparable prior value';
      const parts = [pct === null ? arrow(abs) : `${arrow(pct)} ${Math.abs(pct * 100).toFixed(1)}%`];
      parts.push(`<span class="rb-abs">${esc(signed(abs, field, r.currency))}</span>`);
      parts.push(`from <span class="rb-prior">${esc(fmt(prior, field, r.currency))}</span>`);
      return parts.join(' · ') + when;
    }
    function definitions(r, metrics) {
      // Each metric's own definition, stated on the card.
      return `<dl class="rb-definitions">${metrics.map((m) => `<div><dt>${esc(r.fields[m].label)}</dt><dd>${esc(r.fields[m].description)}</dd></div>`).join('')}</dl>`;
    }
    function freshnessCard(r) {
      const when = (x) => String(x || '').replace('T', ' ').slice(0, 16);
      const rows = r.rows || [];
      if (!rows.length)
        return `<div class="rb-empty"><strong>No collection receipt yet</strong><p>${esc(r.message || 'These reports have not been read for this client yet.')}</p></div>`;
      return `<div class="rb-fresh"><p><small>Data last updated</small> <b>${esc(r.updated_at ? when(r.updated_at) + ' UTC' : 'Not recorded')}</b></p><p><small>Read through</small> <b>${esc(r.through || 'Not recorded')}</b></p>${r.partial?.length ? `<p class="rb-note">A partial read for ${esc(r.partial.join(', '))}: the rows it returned are real, the days it did not return are unknown.</p>` : ''}${r.empty?.length ? `<p class="rb-note">An empty read for ${esc(r.empty.join(', '))}: it was read and nothing came back.</p>` : ''}<details><summary>${rows.length} report${rows.length === 1 ? '' : 's'}</summary><ul>${rows.map((x) => `<li>${esc(x.label || x.report)} · through ${esc(x.through)} · ${esc(when(x.at))}</li>`).join('')}</ul></details><p class="rb-note">${esc(r.provenance || '')}</p></div>`;
    }
    function trend(w, r, metrics, mini = false) {
      const rows = r.series || [];
      const units = new Set(metrics.map((m) => r.fields[m]?.unit));
      if (units.size > 1 && w.kind !== 'combo' && !mini)
        return '<p class="rb-note">These metrics use different units. Choose Combined trend or a table to compare them accurately.</p>';
      if (w.kind === 'combo' && metrics.length > 2)
        return '<p class="rb-note">A combined trend supports two metrics with separately labeled axes. Use a table for more metrics.</p>';
      const W = 580,
        H = mini ? 75 : 185,
        left = mini ? 0 : 48,
        right = mini ? 0 : 50,
        top = mini ? 6 : 20,
        bottom = mini ? 4 : 30;
      const maxes = metrics.map((m) => Math.max(0, ...rows.map((row) => row.values[m] ?? 0))),
        mins = metrics.map((m) => Math.min(0, ...rows.map((row) => row.values[m] ?? 0)));
      const scale = metrics.map((m, i) =>
        w.kind === 'combo' ? [mins[i], maxes[i] || 1] : [Math.min(...mins), Math.max(...maxes) || 1],
      );
      const x = (i) => left + (i / Math.max(1, rows.length - 1)) * (W - left - right),
        y = (v, i) => top + (1 - (v - scale[i][0]) / (scale[i][1] - scale[i][0] || 1)) * (H - top - bottom);
      let lines = '';
      for (let t = 0; t <= 3 && !mini; t++) {
        const yy = top + (t / 3) * (H - top - bottom),
          v = scale[0][1] - ((scale[0][1] - scale[0][0]) * t) / 3;
        lines += `<line class="grid" x1="${left}" x2="${W - right}" y1="${yy}" y2="${yy}"/><text x="${left - 7}" y="${yy + 3}" text-anchor="end">${esc(compact(v, r.fields[metrics[0]]))}</text>`;
        if (w.kind === 'combo' && metrics[1]) {
          const v2 = scale[1][1] - ((scale[1][1] - scale[1][0]) * t) / 3;
          lines += `<text x="${W - right + 7}" y="${yy + 3}">${esc(compact(v2, r.fields[metrics[1]]))}</text>`;
        }
      }
      metrics.forEach((m, j) => {
        const color = j ? palettes[j] : w.color;
        let segment = [];
        const flush = () => {
          if (!segment.length) return;
          const pts = segment.map(([i, v]) => `${x(i)},${y(v, j)}`).join(' ');
          if (w.kind === 'area' && !mini)
            lines += `<polygon points="${x(segment[0][0])},${y(0, j)} ${pts} ${x(segment.at(-1)[0])},${y(0, j)}" fill="${color}" opacity=".09"/>`;
          lines += `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="${mini ? 2 : 2.5}" stroke-linejoin="round"/>`;
          segment = [];
        };
        rows.forEach((row, i) => {
          const v = row.values[m];
          if (v === null || v === undefined) {
            flush();
            return;
          }
          segment.push([i, v]);
          lines += `<circle cx="${x(i)}" cy="${y(v, j)}" r="${mini ? 1 : 3}" fill="${color}"><title>${esc(row.label + ' · ' + r.fields[m].label + ': ' + fmt(v, r.fields[m], r.currency, w))}</title></circle>`;
        });
        flush();
      });
      if (!mini && rows.length)
        for (const i of [...new Set([0, Math.floor((rows.length - 1) / 2), rows.length - 1])])
          lines += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${esc(rows[i].label.slice(5))}</text>`;
      return `${mini ? '' : `<div class="rb-legend">${metrics.map((m, i) => `<span><i style="background:${i ? palettes[i] : w.color}"></i>${esc(r.fields[m].label)}${w.kind === 'combo' ? ' · ' + (i ? 'right' : 'left') + ' axis' : ''}</span>`).join('')}</div>`}<svg class="rb-chart" role="img" aria-label="${esc(w.title)}. Open Data details for the accessible table." viewBox="0 0 ${W} ${H}" style="height:${mini ? 64 : Math.max(180, w.height - 110)}px">${lines}</svg>`;
    }
    function compact(v, f) {
      if (f?.unit === 'percent') return (v * 100).toFixed(0) + '%';
      if (Math.abs(v) >= 1e6) return (v / 1e6).toFixed(1) + 'm';
      if (Math.abs(v) >= 1000) return (v / 1000).toFixed(1) + 'k';
      return Number(v.toFixed(1)).toLocaleString();
    }
    function donut(w, r) {
      const m = w.metrics[0];
      if (fieldMetric(w.dataset, m)?.aggregation !== 'sum' || r.rows.some((row) => (row.values[m] ?? 0) < 0))
        return '<p class="rb-note">Shares need a count or amount that adds up and is never below zero. Rates belong in a bar chart or table.</p>';
      const rows = r.rows.filter((x) => x.values[m] != null);
      let slices = rows.slice(0, 6);
      const extra = rows.slice(6).reduce((n, x) => n + x.values[m], 0);
      if (extra) slices = slices.concat({ label: 'Other', values: { [m]: extra } });
      const total = rows.reduce((n, x) => n + x.values[m], 0);
      if (!total) return '<p class="rb-note">The recorded total is zero. There are no shares to draw.</p>';
      let offset = 0;
      const rings = slices
        .map((row, i) => {
          const pct = (row.values[m] / total) * 100,
            ring = `<circle cx="60" cy="60" r="44" pathLength="100" fill="none" stroke="${palettes[i % 5]}" stroke-width="12" stroke-dasharray="${pct} ${100 - pct}" stroke-dashoffset="${-offset}" transform="rotate(-90 60 60)"><title>${esc(row.label)}: ${pct.toFixed(1)}%</title></circle>`;
          offset += pct;
          return ring;
        })
        .join('');
      return `<div class="rb-donut"><svg viewBox="0 0 120 120" role="img" aria-label="${esc(w.title)}">${rings}<text x="60" y="59" text-anchor="middle" class="rb-donut-total" font-size="17">${esc(compact(total, r.fields[m]))}</text><text x="60" y="75" text-anchor="middle" class="rb-donut-label" font-size="8">Total</text></svg><ul>${slices.map((row, i) => `<li><span><i style="display:inline-block;background:${palettes[i % 5]};width:7px;height:7px;border-radius:50%;margin-right:5px"></i>${row.label === 'Other' ? esc(row.label) : button('drill', esc(row.label), `data-id="${esc(w.id)}" data-value="${esc(row.label)}"`)}</span><b>${((row.values[m] / total) * 100).toFixed(1)}%</b></li>`).join('')}</ul></div>`;
    }
    // Round 191: the globe. Each country is a bubble at its own point (the
    // server sends it), on an orthographic sphere drawn as one small SVG: no
    // library. Round 204 (Jefe, Oct 9): a bigger, colored planet with land;
    // drag or the arrow keys spin it; hover a bubble for its numbers; a click
    // on a bubble or a country in the list spins the globe to that country
    // and opens its breakdown (cities or regions for GA4 geography, channel
    // and device for the GA4 overview), read only when it is opened. Land
    // outlines load once, after the first paint, from their own small file.
    const globeSets = ['ga4_geo', 'ga4_overview'];
    const globeView = {};
    const globeHeat = ['#22c3a6', '#2fa8e8', '#6d7cf2', '#a35bec', '#e0539a', '#f2a43a'];
    // Round 206 (Jefe, Oct 9): states first, named as each country names
    // them, then cities, both from GA4 geography whichever GA4 table the
    // globe is on; the GA4 overview adds its channels and devices.
    const globeSplits = [
      ['region', 'Regions', 'ga4_geo'],
      ['city', 'Cities', 'ga4_geo'],
      ['sessionDefaultChannelGroup', 'Channels', ''],
      ['deviceCategory', 'Devices', ''],
    ];
    const globeStates = {
      'United States': 'States', Mexico: 'States', Brazil: 'States', India: 'States', Australia: 'States',
      Venezuela: 'States', Nigeria: 'States', Germany: 'States', Malaysia: 'States', Austria: 'States',
      Canada: 'Provinces', China: 'Provinces', Argentina: 'Provinces', Spain: 'Provinces', 'South Africa': 'Provinces',
      Philippines: 'Provinces', Pakistan: 'Provinces', Indonesia: 'Provinces', 'Dominican Republic': 'Provinces',
      France: 'Regions', Italy: 'Regions', 'United Kingdom': 'Countries and regions', Japan: 'Prefectures',
      Colombia: 'Departments', Peru: 'Departments', Chile: 'Regions', Ireland: 'Counties', Kenya: 'Counties',
      Switzerland: 'Cantons', 'Puerto Rico': 'Municipalities',
    };
    const globeOne = { region: 'Region', city: 'City', sessionDefaultChannelGroup: 'Channel', deviceCategory: 'Device' };
    const globeSingular = (word) =>
      ({ States: 'State', Provinces: 'Province', Prefectures: 'Prefecture', Departments: 'Department', Counties: 'County', Cantons: 'Canton', Municipalities: 'Municipality', 'Countries and regions': 'Country or region' })[word] || 'Region';
    // Round 211: the land file brings its own clipping (d3-geo), so a coast
    // that crosses the edge of the sphere is cut along the rim the right way
    // round. Round 204 pulled far side points to the rim, which turned the
    // sea into land when the globe was tipped toward a pole.
    const globeLandOf = () =>
      window.RbGlobeGeo && window.RbGlobeLand && window.RbGlobeLand.type ? { geo: window.RbGlobeGeo, land: window.RbGlobeLand } : null;
    let globeLand = globeLandOf(),
      globeLandAsked = false;
    // A globe places GA4 countries by name: choosing it moves the card to
    // GA4 geography (unless it is already on a GA4 table with countries),
    // grouped by country.
    function globeReady(w) {
      if (!globeSets.includes(w.dataset)) {
        w.dataset = globeSets.find((k) => cfg.catalog[k]) || w.dataset;
        const f = cfg.catalog[w.dataset].fields;
        w.metrics = [f.sessions ? 'sessions' : Object.keys(f).find((k) => f[k].kind === 'metric')];
        w.filters = [];
        w.formula = null;
        w.parameters = {};
      }
      w.dimension = 'country';
    }
    function globeLoadLand() {
      // Speed first: the bubbles draw at once; the land file (about 13 KB
      // over the wire) is asked for once, then every globe redraws with it.
      if (globeLand || globeLandAsked || !globeScript) return;
      globeLandAsked = true;
      const s = document.createElement('script');
      s.src = globeScript.replace(/report-builder\.js/, 'globe-land.js');
      s.async = true;
      s.onload = () => {
        globeLand = globeLandOf();
        // Report Studio draws its cards outside the builder's root, so every
        // globe on the page is repainted; another builder's are skipped.
        if (globeLand) document.querySelectorAll('[data-globe]').forEach((el) => globePaint(el));
      };
      document.head.appendChild(s);
    }
    function globeRows(w, r) {
      const m = w.metrics[0];
      // By value whatever the card's sort, so the globe faces the largest.
      const rows = r.rows
        .filter((x) => x.values[m] != null && x.values[m] > 0)
        .sort((a, b) => b.values[m] - a.values[m]);
      const total = rows.reduce((s, x) => s + x.values[m], 0);
      return { m, rows, total, placed: rows.filter((x) => Array.isArray(x.point)) };
    }
    function globeColor(rank) {
      // By rank, so every leading country has its own color whatever the
      // spread: amber, pink, violet, indigo, blue, then teal for the rest.
      return globeHeat[Math.max(0, globeHeat.length - 1 - rank)];
    }
    function globeState(w, placed) {
      const lead = placed[0]?.point || [20, 0];
      return (globeView[w.id] ||= { lon: lead[1], lat: Math.max(-35, Math.min(35, lead[0])), sel: null, splits: {}, tab: null });
    }
    function globeSvg(w, r, v) {
      const { m, rows, placed } = globeRows(w, r);
      const rank = new Map(rows.map((x, i) => [x, i]));
      const rad = Math.PI / 180,
        R = 180,
        C = 200;
      const s0 = Math.sin(v.lat * rad),
        c0 = Math.cos(v.lat * rad);
      const proj = (lat, lon) => {
        const p = lat * rad,
          l = (lon - v.lon) * rad;
        const cosc = s0 * Math.sin(p) + c0 * Math.cos(p) * Math.cos(l);
        return [C + R * Math.cos(p) * Math.sin(l), C - R * (c0 * Math.sin(p) - s0 * Math.cos(p) * Math.cos(l)), cosc >= 0];
      };
      const line = (pts) => {
        let d = '',
          pen = false;
        for (const [x, y, on] of pts) {
          if (on) {
            d += (pen ? 'L' : 'M') + x.toFixed(1) + ' ' + y.toFixed(1);
            pen = true;
          } else pen = false;
        }
        return d;
      };
      let grid = '';
      for (let lat = -60; lat <= 60; lat += 30) {
        const pts = [];
        for (let lon = -180; lon <= 180; lon += 6) pts.push(proj(lat, lon));
        grid += line(pts);
      }
      for (let lon = -180; lon < 180; lon += 30) {
        const pts = [];
        for (let lat = -84; lat <= 84; lat += 6) pts.push(proj(lat, lon));
        grid += line(pts);
      }
      // Land: the same orthographic view as the bubbles, clipped at the
      // horizon by d3-geo (round 211), so tipping the globe never inverts it.
      let land = '';
      if (globeLand) {
        try {
          const view = globeLand.geo.geoOrthographic().scale(R).translate([C, C]).rotate([-v.lon, -v.lat]).clipAngle(90).precision(0.6);
          land = globeLand.geo.geoPath(view).digits(1)(globeLand.land) || '';
        } catch {
          land = ''; // the bubbles and grid still draw without land
        }
      }
      const max = Math.max(...placed.map((x) => x.values[m]), 1);
      const gid = 'rbg' + String(w.id).replace(/[^A-Za-z0-9_-]/g, '');
      const dots = placed
        .map((x, i) => [x, i, proj(x.point[0], x.point[1])])
        .filter(([, , p]) => p[2])
        .sort((a, b) => b[0].values[m] - a[0].values[m])
        .map(([x, i, p]) => {
          const rr = 4 + 26 * Math.sqrt(x.values[m] / max),
            col = globeColor(rank.get(x)),
            on = v.sel === x.label;
          return `<g class="rb-globe-dot${on ? ' is-on' : ''}" data-globe-dot="${i}" aria-label="${esc(x.label)}: ${esc(fmt(x.values[m], r.fields[m], r.currency, w))}">${on ? `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="${(rr + 7).toFixed(1)}" class="rb-globe-halo" stroke="${col}"/>` : ''}<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="${rr.toFixed(1)}" fill="${col}" stroke="${col}"/></g>`;
        })
        .join('');
      return `<defs><radialGradient id="${gid}s" cx="38%" cy="32%" r="75%"><stop offset="0" class="rb-globe-sea1"/><stop offset="1" class="rb-globe-sea2"/></radialGradient></defs><circle cx="${C}" cy="${C}" r="${R + 8}" class="rb-globe-air"/><circle cx="${C}" cy="${C}" r="${R}" fill="url(#${gid}s)" class="rb-globe-sea"/><path d="${grid}" class="rb-globe-grid"/>${land ? `<path d="${land}" class="rb-globe-land"/>` : ''}${dots}`;
    }
    function globe(w, r) {
      const { m, rows, total, placed } = globeRows(w, r);
      if (!rows.length) return '<p class="rb-note">No country has a value above zero for these dates.</p>';
      const lost = rows.filter((x) => !Array.isArray(x.point) && x.label !== '(not set)').length;
      const v = globeState(w, placed);
      if (v.sel && !rows.some((x) => x.label === v.sel)) v.sel = null;
      const top = rows.slice(0, 8);
      const max = rows[0].values[m];
      const list = top
        .map((x, i) => {
          const col = globeColor(i),
            share = total ? x.values[m] / total : 0;
          return `<li${v.sel === x.label ? ' class="is-on"' : ''}>${button('globe-pick', `<i class="rb-globe-rank" style="background:${col}">${i + 1}</i><span class="rb-globe-name">${esc(x.label)}</span><span class="rb-globe-bar"><s style="width:${Math.max(2, (x.values[m] / max) * 100).toFixed(1)}%;background:${col}"></s></span><b>${esc(fmt(x.values[m], r.fields[m], r.currency, w))}</b><small>${(share * 100).toFixed(share < 0.1 ? 1 : 0)}%</small>`, `data-id="${esc(w.id)}" data-value="${esc(x.label)}" aria-pressed="${v.sel === x.label}"`)}</li>`;
        })
        .join('');
      return `<div class="rb-globe" data-globe="${esc(w.id)}"><figure><form class="rb-globe-find" data-globe-find role="search"><input type="search" list="${esc('rbgl-' + String(w.id).replace(/[^A-Za-z0-9_-]/g, ''))}" placeholder="${hosted || !client ? 'Find a country' : 'Find a country, state or city'}" aria-label="Find a place on the globe" autocomplete="off" maxlength="80"><button type="submit">Go</button><datalist id="${esc('rbgl-' + String(w.id).replace(/[^A-Za-z0-9_-]/g, ''))}">${rows.slice(0, 60).map((x) => `<option value="${esc(x.label)}"></option>`).join('')}</datalist></form><p class="rb-globe-found" role="status" aria-live="polite"></p><div class="rb-globe-stage"><svg viewBox="0 0 400 400" tabindex="0" role="img" data-globe-svg aria-label="${esc(w.title)}: drag or use the arrow keys to spin. ${esc(top.map((x) => x.label).join(', '))}">${globeSvg(w, r, v)}</svg><div class="rb-globe-tip" role="status" hidden></div></div><figcaption>${hosted ? '' : button('turn-globe', '← West', `data-id="${esc(w.id)}" data-step="-45"`)}<span class="rb-globe-how">Drag to spin · click a bubble</span>${hosted ? '' : button('turn-globe', 'East →', `data-id="${esc(w.id)}" data-step="45"`)}</figcaption></figure><div class="rb-globe-side"><ol class="rb-globe-list">${list}</ol><section class="rb-globe-detail" aria-live="polite">${globeDetail(w, r)}</section></div>${lost ? `<p class="rb-note">${lost} ${lost === 1 ? 'country is' : 'countries are'} not placed on the globe (no known point); ${lost === 1 ? 'it is' : 'they are'} in the country tables.</p>` : ''}</div>`;
    }
    function globeSplitsFor(w, country = '') {
      // [field, tab label, dataset] for the breakdowns this globe can read.
      const usable = (ds, k) => {
        const f = cfg.catalog[ds]?.fields?.[k];
        return f && f.kind !== 'metric' && !f.reason;
      };
      return globeSplits
        .map(([k, label, ds]) => [k, k === 'region' ? globeStates[country] || label : label, ds || w.dataset])
        .filter(([k, , ds]) => usable(ds, k))
        .slice(0, 4);
    }
    function globeTab(w, country) {
      const splits = globeSplitsFor(w, country);
      return splits.some(([k]) => k === globeView[w.id]?.tab) ? globeView[w.id].tab : splits[0]?.[0];
    }
    function globeDetail(w, r) {
      const v = globeView[w.id];
      const { m, rows, total } = globeRows(w, r);
      const i = v?.sel ? rows.findIndex((x) => x.label === v.sel) : -1;
      if (i < 0)
        return `<p class="rb-globe-hint">Click a bubble or a country to spin to it and see what is there.</p><p class="rb-globe-sum"><b>${esc(fmt(total, r.fields[m], r.currency, w))}</b> ${esc(r.fields[m].label.toLowerCase())} from <b>${rows.length}</b> ${rows.length === 1 ? 'country' : 'countries'}</p>`;
      const x = rows[i],
        share = total ? x.values[m] / total : 0,
        col = globeColor(i);
      const next = rows[i + 1];
      const splits = globeSplitsFor(w, x.label);
      const tab = globeTab(w, x.label);
      // Round 206: a state opened from the States tab shows its cities.
      const sub = tab === 'region' && v.sub ? v.sub : '';
      const held = tab ? v.splits[globeKey(x.label, tab, sub)] : null;
      const stateWord = splits.find(([k]) => k === 'region')?.[1] || 'Regions';
      let body = '';
      if (hosted || !client) body = '';
      else if (!tab) body = '<p class="rb-note">This source has no finer breakdown for a country.</p>';
      else if (!held || held.status === 'loading') body = '<p class="rb-note" role="status">Loading the breakdown…</p>';
      else if (held.status !== 'ok')
        body = `<p class="rb-note">${esc(held.message || 'The breakdown could not be read just now.')}</p>${button('globe-retry', 'Try again', `data-id="${esc(w.id)}"`)}`;
      else {
        const ms = held.metrics.filter((k) => held.fields[k]);
        const top = held.rows.filter((row) => row.values[ms[0]] > 0).slice(0, 6);
        // Round 206: a searched city past the top six is shown after them.
        if (tab === 'city' && v.markRow && v.markKey === globeKey(x.label, 'city') && !top.some((row) => row.label === v.markRow.label))
          top.push(v.markRow);
        const hi = Math.max(...top.map((row) => row.values[ms[0]]), 1);
        body = top.length
          ? `${sub ? `<p class="rb-globe-sub">${button('globe-unsub', `← All ${esc(stateWord.toLowerCase())}`, `data-id="${esc(w.id)}"`)}<b>Cities in ${esc(sub)}</b></p>` : ''}<table class="rb-globe-split"><thead><tr><th>${esc(sub ? 'City' : tab === 'region' ? globeSingular(stateWord) : globeOne[tab])}</th>${ms.map((k) => `<th>${esc(held.fields[k].label)}</th>`).join('')}</tr></thead><tbody>${top
              .map(
                (row, j) =>
                  `<tr${v.mark && row.label.toLowerCase() === v.mark.toLowerCase() ? ' class="is-on"' : ''}><td><span class="rb-globe-bar"><s style="width:${((row.values[ms[0]] / hi) * 100).toFixed(1)}%;background:${globeHeat[(globeHeat.length - 1 - j) % globeHeat.length]}"></s></span>${tab === 'region' && !sub && row.label !== '(not set)' ? button('globe-sub', esc(row.label), `data-id="${esc(w.id)}" data-value="${esc(row.label)}" title="Cities in ${esc(row.label)}"`) : esc(row.label)}</td>${ms.map((k) => `<td>${esc(fmt(row.values[k], held.fields[k], held.currency, w))}</td>`).join('')}</tr>`,
              )
              .join('')}</tbody></table>`
          : '<p class="rb-note">Nothing recorded at this level for these dates.</p>';
        // Review: a page filter this table does not have is said, never hidden.
        if (held.ignored?.length) body += `<p class="rb-note">Not filtered by: ${esc(held.ignored.join('; '))}</p>`;
      }
      const tabs =
        splits.length > 1 && !hosted && client
          ? `<div class="rb-globe-tabs" role="group" aria-label="Breakdown">${splits.map(([k, label]) => button('globe-tab', esc(label), `data-id="${esc(w.id)}" data-tab="${esc(k)}" aria-pressed="${k === tab}"`)).join('')}</div>${tab === 'region' && !sub ? `<p class="rb-globe-hint">Click a ${esc(globeSingular(stateWord).toLowerCase())} to see its cities.</p>` : ''}`
          : '';
      return `<header><i style="background:${col}"></i><h4>${esc(x.label)}</h4><small>#${i + 1} of ${rows.length}</small>${button('globe-close', '×', `data-id="${esc(w.id)}" aria-label="Close ${esc(x.label)}"`)}</header><div class="rb-globe-kpis"><p><b>${esc(fmt(x.values[m], r.fields[m], r.currency, w))}</b><small>${esc(r.fields[m].label)}</small></p><p><b>${(share * 100).toFixed(1)}%</b><small>of all countries</small></p>${next && next.values[m] > 0 ? `<p><b>${(x.values[m] / next.values[m]).toFixed(1)}×</b><small>${esc(next.label)}</small></p>` : ''}</div><span class="rb-globe-share"><s style="width:${Math.max(1, share * 100).toFixed(1)}%;background:${col}"></s></span>${tabs}${body}${hosted ? '' : `<p class="rb-globe-actions">${button('drill', `Filter the dashboard to ${esc(x.label)}`, `data-id="${esc(w.id)}" data-value="${esc(x.label)}"`)}</p>`}`;
    }
    function globeKey(label, tab, sub = '') {
      // The dates and filters are part of the key: a breakdown read for
      // another window is never shown beside this window's totals.
      return JSON.stringify([label, tab, sub, state.window, scoped()]);
    }
    function globeFind(el) {
      const id = el?.dataset.globe;
      const w = activePage().widgets.find((x) => x.id === id);
      const r = w ? state.results[w.id] : null;
      return w && r && r.rows && r._definition === JSON.stringify(w) ? { w, r } : null;
    }
    function globePaint(el, detail = false) {
      const got = globeFind(el);
      if (!got) return;
      const svg = el.querySelector('[data-globe-svg]');
      if (svg) svg.innerHTML = globeSvg(got.w, got.r, globeView[got.w.id]);
      if (detail) {
        const d = el.querySelector('.rb-globe-detail');
        if (d) {
          // A redraw of the panel keeps the button that had focus focused.
          const f = d.contains(document.activeElement) ? document.activeElement : null;
          const want = f && f.dataset ? [f.dataset.action, f.dataset.tab || ''] : null;
          d.innerHTML = globeDetail(got.w, got.r);
          if (want)
            [...d.querySelectorAll('[data-action]')].find((b) => b.dataset.action === want[0] && (b.dataset.tab || '') === want[1])?.focus();
        }
        const sel = globeView[got.w.id].sel;
        el.querySelectorAll('.rb-globe-list li').forEach((li) => {
          const b = li.querySelector('button');
          const on = b?.dataset.value === sel;
          li.classList.toggle('is-on', on);
          b?.setAttribute('aria-pressed', String(on));
        });
      }
    }
    function globeSpin(el, w, lat, lon) {
      const v = globeView[w.id];
      const from = { lat: v.lat, lon: v.lon };
      let dl = ((lon - from.lon + 540) % 360) - 180;
      const to = { lat: Math.max(-60, Math.min(60, lat)), lon: from.lon + dl };
      v.anim = (v.anim || 0) + 1;
      const run = v.anim;
      const quiet = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
      if (quiet) {
        v.lat = to.lat;
        v.lon = to.lon;
        globePaint(el);
        return;
      }
      const t0 = performance.now(),
        span = 700;
      const step = (t) => {
        if (run !== v.anim || !el.isConnected) return;
        const k = Math.min(1, (t - t0) / span),
          e = k < 0.5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2;
        v.lat = from.lat + (to.lat - from.lat) * e;
        v.lon = from.lon + (to.lon - from.lon) * e;
        globePaint(el);
        if (k < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    }
    async function globeAsk(w, ds, dim, extra, limit = 8) {
      // Round 206: one read of a GA4 table for the globe (a breakdown or a
      // search), through the dashboard's own query: its client, dates and
      // filters, plus the globe's own filters. Never more than one row set.
      const f = cfg.catalog[ds].fields;
      const first = f[w.metrics[0]]?.kind === 'metric' ? w.metrics[0] : 'sessions';
      const metrics = [first, 'newUsers', 'keyEvents'].filter((k, i, a) => f[k] && f[k].kind === 'metric' && a.indexOf(k) === i).slice(0, 3);
      const q = Object.assign(copy(w), { id: String(w.id).slice(0, 56) + '-split', kind: 'table', dataset: ds, dimension: dim, metrics, filters: [], formula: null, sort: 'desc', sort_by: metrics[0], then_by: null, limit, parameters: {} });
      let data;
      try {
        const res = await fetch(address('/query'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Report-Token': cfg.token },
          body: payload({ widget: q, window: state.window, filters: scoped().concat(extra) }),
          credentials: 'same-origin',
          cache: 'no-store',
        });
        try {
          data = await res.json();
        } catch {
          data = { status: 'unavailable', message: refusal(res.status) };
        }
      } catch {
        data = { status: 'unavailable', message: 'The connection was interrupted.' };
      }
      return { data: data || {}, metrics };
    }
    async function globeSplit(el, w, label, tab, sub = '') {
      const v = globeView[w.id];
      const key = globeKey(label, tab, sub);
      if (hosted || !client || !tab || (v.splits[key] && v.splits[key].status !== 'unavailable')) return;
      v.splits[key] = { status: 'loading' };
      const ds = globeSplitsFor(w, label).find(([k]) => k === tab)?.[2] || w.dataset;
      const extra = [{ field: 'country', op: 'eq', value: label }].concat(sub ? [{ field: 'region', op: 'eq', value: sub }] : []);
      const { data, metrics } = await globeAsk(w, ds, sub ? 'city' : tab, extra);
      const ok = data.status === 'ok' && Array.isArray(data.rows);
      v.splits[key] = ok
        ? { status: 'ok', rows: data.rows, fields: data.fields || {}, metrics, currency: data.currency, ignored: data.ignored_filters || [] }
        : { status: data.status === 'empty' ? 'ok' : 'unavailable', rows: [], fields: data.fields || {}, metrics, message: data.message || data.error };
      if (v.sel === label && el.isConnected) globePaint(el, true);
    }
    function globeOpen(el, w, label, tab = null, sub = '', mark = '') {
      // Round 206: open a country (never toggling it shut), optionally on a
      // tab, a state's cities, and a row to mark: what search lands on.
      const got = globeFind(el);
      if (!got) return;
      const v = globeView[w.id];
      const row = got.r.rows.find((x) => x.label === label);
      v.sel = label;
      if (tab) v.tab = tab;
      v.sub = sub;
      v.mark = mark;
      if (!mark) v.markRow = null;
      if (Array.isArray(row?.point)) globeSpin(el, w, row.point[0], row.point[1]);
      globePaint(el, true);
      const t = globeTab(w, label);
      globeSplit(el, w, label, t, t === 'region' ? sub : '');
    }
    async function globeSearch(el, w, text) {
      // Round 206 (Jefe, Oct 9): type a country, state or city; the globe
      // spins to it and opens it. Countries are matched on the card's own
      // rows; a state or city is looked up in GA4 geography (one read for
      // where, one for which), only after the search is sent.
      const got = globeFind(el);
      const say = el.querySelector('.rb-globe-found');
      const tell = (msg) => {
        if (say) say.textContent = msg;
      };
      const q = String(text || '').trim();
      if (!got || q.length < 2) return tell(q ? 'Type at least two letters.' : '');
      const { rows } = globeRows(w, got.r);
      const low = q.toLowerCase();
      const v = globeView[w.id];
      const ask = (v.ask = (v.ask || 0) + 1);
      const land = (hit) => {
        tell(`${hit.label}: ${fmt(hit.values[globeRows(w, got.r).m], got.r.fields[w.metrics[0]], got.r.currency, w)} ${got.r.fields[w.metrics[0]].label.toLowerCase()}`);
        return globeOpen(el, w, hit.label);
      };
      // Review: an exact country answers at once; a partial one waits for
      // the state and city lookup, so "Georgia" can be the state.
      const exact = rows.find((x) => x.label.toLowerCase() === low);
      if (exact) return land(exact);
      const near = rows.find((x) => x.label.toLowerCase().startsWith(low)) || rows.find((x) => x.label.toLowerCase().includes(low));
      const geo = cfg.catalog.ga4_geo?.fields || {};
      if (hosted || !client || !geo.country) return near ? land(near) : tell(`No country called “${q}” has data for these dates.`);
      tell(`Looking for “${q}”…`);
      for (const field of ['region', 'city']) {
        if (!geo[field]) continue;
        const where = await globeAsk(w, 'ga4_geo', 'country', [{ field, op: 'contains', value: q }], 5);
        if (ask !== v.ask || !el.isConnected) return;
        const top = (where.data.status === 'ok' && where.data.rows || []).find((x) => rows.some((y) => y.label === x.label));
        if (!top) continue;
        const which = await globeAsk(w, 'ga4_geo', field, [{ field: 'country', op: 'eq', value: top.label }, { field, op: 'contains', value: q }], 5);
        if (ask !== v.ask || !el.isConnected) return;
        const found = ((which.data.status === 'ok' && which.data.rows) || [])[0];
        const name = found?.label || q;
        v.markRow = field === 'city' && found ? found : null;
        v.markKey = globeKey(top.label, 'city');
        tell(`${name}, ${top.label}`);
        // Review: without the exact name, the country opens on its list.
        if (!found) return globeOpen(el, w, top.label, field);
        return field === 'region' ? globeOpen(el, w, top.label, 'region', name, '') : globeOpen(el, w, top.label, 'city', '', name);
      }
      if (near) return land(near);
      tell(`Nothing called “${q}” has data for these dates.`);
    }
    function globePick(el, w, label) {
      const got = globeFind(el);
      if (!got) return;
      const v = globeView[w.id];
      const row = got.r.rows.find((x) => x.label === label);
      v.sel = v.sel === label ? null : label;
      v.ask = (v.ask || 0) + 1; // review: a search still looking never lands after this
      v.sub = v.mark = '';
      v.markRow = null;
      if (v.sel && Array.isArray(row?.point)) globeSpin(el, w, row.point[0], row.point[1]);
      else globePaint(el);
      globePaint(el, true);
      if (v.sel) globeSplit(el, w, v.sel, globeTab(w, v.sel));
    }
    function globeWire(el) {
      // Called after each draw of a globe card: the SVG is new, so its
      // listeners go with it.
      const box = el.querySelector('[data-globe]');
      const got = globeFind(box);
      if (!got) return;
      globeLoadLand();
      const { w, r } = got;
      const svg = box.querySelector('[data-globe-svg]'),
        tip = box.querySelector('.rb-globe-tip'),
        stage = box.querySelector('.rb-globe-stage');
      const v = globeView[w.id];
      const { m, total, placed } = globeRows(w, r);
      let drag = null;
      const dotOf = (t) => {
        const g = t?.closest?.('[data-globe-dot]');
        return g ? placed[Number(g.dataset.globeDot)] : null;
      };
      const showTip = (x, e) => {
        if (!x) {
          tip.hidden = true;
          return;
        }
        const share = total ? x.values[m] / total : 0;
        tip.innerHTML = `<b>${esc(x.label)}</b><span>${esc(fmt(x.values[m], r.fields[m], r.currency, w))} ${esc(r.fields[m].label.toLowerCase())}</span><small>${(share * 100).toFixed(1)}% of the total</small>`;
        const box2 = stage.getBoundingClientRect();
        tip.hidden = false;
        const tx = Math.min(box2.width - tip.offsetWidth - 4, Math.max(4, e.clientX - box2.left + 14));
        const ty = Math.max(4, e.clientY - box2.top - tip.offsetHeight - 10);
        tip.style.transform = `translate(${tx.toFixed(0)}px, ${ty.toFixed(0)}px)`;
      };
      let frame = 0;
      const paintSoon = () => {
        // One repaint per frame while dragging, however fast the mouse.
        if (frame) return;
        frame = requestAnimationFrame(() => {
          frame = 0;
          globePaint(box);
        });
      };
      const release = () => {
        if (!drag) return;
        if (drag.card) drag.card.draggable = true;
        svg.classList.remove('is-dragging');
        drag = null;
      };
      svg.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        // In Customize the card itself is draggable (to move it on the
        // grid); while the globe is held, the card stays put.
        const card = svg.closest('[draggable="true"]');
        if (card) card.draggable = false;
        drag = { x: e.clientX, y: e.clientY, lon: v.lon, lat: v.lat, moved: false, id: e.pointerId, card };
        svg.setPointerCapture?.(e.pointerId);
        v.anim = (v.anim || 0) + 1; // a drag stops a spin in flight
      });
      svg.addEventListener('lostpointercapture', release);
      svg.addEventListener('pointermove', (e) => {
        if (drag && drag.id === e.pointerId) {
          const dx = e.clientX - drag.x,
            dy = e.clientY - drag.y;
          if (!drag.moved && Math.hypot(dx, dy) > 4) {
            drag.moved = true;
            svg.classList.add('is-dragging');
            tip.hidden = true;
          }
          if (drag.moved) {
            const scale = 180 / Math.max(svg.getBoundingClientRect().width, 1);
            v.lon = drag.lon - dx * scale;
            v.lat = Math.max(-60, Math.min(60, drag.lat + dy * scale));
            paintSoon();
          }
          return;
        }
        showTip(dotOf(e.target), e);
      });
      const end = (e) => {
        if (!drag || drag.id !== e.pointerId) return;
        const was = drag;
        release();
        if (!was.moved && e.type === 'pointerup') {
          const x = dotOf(document.elementFromPoint(e.clientX, e.clientY) || e.target);
          if (x) globePick(box, w, x.label);
        }
      };
      svg.addEventListener('pointerup', end);
      svg.addEventListener('pointercancel', end);
      svg.addEventListener('pointerleave', () => {
        if (!drag) tip.hidden = true;
      });
      svg.addEventListener('keydown', (e) => {
        if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
        const step = { ArrowLeft: [0, -15], ArrowRight: [0, 15], ArrowUp: [15, 0], ArrowDown: [-15, 0] }[e.key];
        if (!step) return;
        e.preventDefault();
        globeSpin(box, w, v.lat + step[0], v.lon + step[1]);
      });
      // The globe's own buttons are handled on the card (Report Studio
      // draws cards outside the builder's root); the drill button inside
      // goes on to the builder as before.
      box.addEventListener('click', (e) => {
        const b = e.target.closest('[data-action^="globe-"], [data-action="turn-globe"]');
        if (!b || !box.contains(b)) return;
        e.stopPropagation();
        const a = b.dataset.action;
        if (a === 'turn-globe') globeSpin(box, w, v.lat, v.lon + Number(b.dataset.step || 0));
        else if (a === 'globe-pick') globePick(box, w, b.dataset.value);
        else if (a === 'globe-close') {
          v.sel = null;
          v.ask = (v.ask || 0) + 1;
          globePaint(box);
          globePaint(box, true);
          svg.focus();
        } else if (a === 'globe-tab' && v.sel) {
          v.tab = b.dataset.tab;
          v.ask = (v.ask || 0) + 1;
          v.sub = v.mark = '';
          v.markRow = null;
          globePaint(box, true);
          box.querySelector(`[data-action="globe-tab"][data-tab="${cssq(v.tab)}"]`)?.focus();
          globeSplit(box, w, v.sel, v.tab);
        } else if (a === 'globe-sub' && v.sel) {
          // Round 206: a state's cities.
          v.tab = 'region';
          v.sub = b.dataset.value;
          globePaint(box, true);
          box.querySelector('[data-action="globe-unsub"]')?.focus();
          globeSplit(box, w, v.sel, 'region', v.sub);
        } else if (a === 'globe-unsub' && v.sel) {
          v.sub = '';
          globePaint(box, true);
          globeSplit(box, w, v.sel, 'region');
        } else if (a === 'globe-retry' && v.sel) {
          const tab = globeTab(w, v.sel),
            sub = tab === 'region' ? v.sub || '' : '';
          delete v.splits[globeKey(v.sel, tab, sub)];
          globePaint(box, true);
          globeSplit(box, w, v.sel, tab, sub);
        }
      });
      const find = box.querySelector('[data-globe-find]');
      // Review: Report Studio's editor selects an element on pointerdown;
      // typing in the search box must keep its focus.
      find?.addEventListener('pointerdown', (e) => e.stopPropagation());
      find?.addEventListener('submit', (e) => {
        e.preventDefault();
        e.stopPropagation();
        globeSearch(box, w, find.querySelector('input')?.value);
      });
      if (v.sel) {
        const tab = globeTab(w, v.sel);
        globeSplit(box, w, v.sel, tab, tab === 'region' ? v.sub || '' : '');
      }
    }
    function bars(w, r, metrics) {
      const stage = w.kind === 'stages';
      const rows = stage
        ? metrics.map((m) => ({ label: r.fields[m].label, values: { [metrics[0]]: r.total[m] } }))
        : r.rows.slice(0, w.limit);
      const ms = stage ? [metrics[0]] : metrics;
      if (new Set(metrics.map((m) => r.fields[m]?.unit)).size > 1)
        return '<p class="rb-note">Use metrics with the same unit, or switch to a table.</p>';
      const values = rows.flatMap((x) => ms.map((m) => x.values[m]));
      if (values.some((v) => v < 0))
        return '<p class="rb-note">Signed values are best shown in a time series or table.</p>';
      // Round 151a: the bar plot. The older 'stacked' chart type is stacked
      // bars; 100 percent stacked draws each row's share of its own total.
      const plot = w.kind === 'stacked' ? (w.plot === 'percent' ? 'percent' : 'stacked') : stage ? 'clustered' : w.plot || 'clustered';
      const stacked = plot !== 'clustered';
      const rowTotal = (row) => ms.reduce((n, m) => n + (row.values[m] || 0), 0);
      const max = Math.max(
        1,
        ...rows.map((row) => (stacked ? rowTotal(row) : Math.max(...ms.map((m) => row.values[m] || 0)))),
      );
      const width = (row, m) =>
        plot === 'percent' ? (rowTotal(row) ? ((row.values[m] || 0) / rowTotal(row)) * 100 : 0) : ((row.values[m] || 0) / max) * 100;
      const share = (row, m) => (rowTotal(row) ? (((row.values[m] || 0) / rowTotal(row)) * 100).toFixed(1) + '%' : '0%');
      return `${!stage && ms.length > 1 ? `<div class="rb-legend">${ms.map((m, i) => `<span><i style="background:${i ? palettes[i % 5] : w.color}"></i>${esc(r.fields[m].label)}</span>`).join('')}</div>` : ''}${stage ? '<p class="rb-note">Aggregate activity counts. These are not a sequential cohort or a conversion rate funnel.</p>' : ''}<div class="rb-bars" data-plot="${plot}">${rows.map((row) => `<div><div class="rb-bar-name">${stage ? esc(row.label) : button('drill', esc(row.label), `data-id="${esc(w.id)}" data-value="${esc(row.label)}"`)}<span>${ms.map((m) => fmt(row.values[m], r.fields[m], r.currency, w) + (plot === 'percent' ? ' (' + share(row, m) + ')' : '')).join(' · ')}</span></div>${stacked ? `<div class="rb-bar-track" style="display:flex">${ms.map((m, i) => `<span style="width:${width(row, m)}%;background:${i ? palettes[i % 5] : w.color}"><title>${esc(r.fields[m].label)}</title></span>`).join('')}</div>` : ms.map((m, i) => `<div class="rb-bar-track" style="margin-top:3px"><span style="width:${width(row, m)}%;background:${i ? palettes[i % 5] : w.color}"></span></div>`).join('')}</div>`).join('')}</div>`;
    }
    // Round 678: metrics the answer left out (a card's when_recorded
    // metrics the client never recorded) are not drawn as empty columns.
    function shownMetrics(w, r) {
      const gone = r?.dropped_metrics || [];
      return w.metrics.filter((m) => !gone.includes(m)).concat(w.formula ? ['calculated'] : []);
    }
    function table(w, r, metrics, all = false) {
      let rows = [...r.rows];
      const sorting = state.sorts[w.id];
      if (sorting)
        rows.sort((a, b) =>
          sorting.key === 'label'
            ? a.label.localeCompare(b.label) * (sorting.desc ? -1 : 1)
            : ((a.values[sorting.key] ?? -Infinity) - (b.values[sorting.key] ?? -Infinity)) * (sorting.desc ? -1 : 1),
        );
      const page = all ? 0 : Math.min(state.pagination[w.id] || 0, Math.max(0, Math.ceil(rows.length / w.limit) - 1)),
        items = all ? rows : rows.slice(page * w.limit, (page + 1) * w.limit);
      return `<div class="rb-table-wrap" tabindex="0" aria-label="${esc(w.title)} table"><table class="rb-table"><thead><tr><th>${button('sort-table', esc(fieldMetric(w.dataset, w.dimension)?.label || 'Dimension'), `data-id="${esc(w.id)}" data-key="label"`)}</th>${metrics.map((m) => `<th>${button('sort-table', esc(r.fields[m].label), `data-id="${esc(w.id)}" data-key="${esc(m)}"`)}</th>`).join('')}</tr></thead><tbody>${items.map((row) => `<tr><td title="${esc(row.label)}">${button('drill', esc(row.label) + (row.entity_id ? ` <small>· ${esc(row.entity_id)}</small>` : ''), `data-id="${esc(w.id)}" data-value="${esc(row.label)}" data-entity="${esc(row.entity_id || '')}"`)}</td>${metrics.map((m) => `<td>${esc(fmt(row.values[m], r.fields[m], r.currency, w))}</td>`).join('')}</tr>`).join('')}</tbody></table></div>${!all ? `<div class="rb-pagination"><span>${rows.length ? `${page * w.limit + 1} to ${Math.min((page + 1) * w.limit, rows.length)} of ${rows.length}` : 'No matching rows'}</span>${button('prev-rows', '←', `data-id="${esc(w.id)}" aria-label="Previous rows" ${page === 0 ? 'disabled' : ''}`)}${button('next-rows', '→', `data-id="${esc(w.id)}" aria-label="Next rows" ${(page + 1) * w.limit >= rows.length ? 'disabled' : ''}`)}</div>` : ''}`;
    }
    function creatives(w, r, metrics) {
      return `<div class="rb-creatives">${r.rows
        .slice(0, w.limit)
        .map((row) => {
          const c = row.creative || {};
          return `<div class="rb-creative">${c.image ? `<img src="${esc(c.image)}" alt="${esc(row.label)}" loading="lazy" referrerpolicy="no-referrer">` : '<div class="rb-empty">Preview ' + (c.status === 'unavailable' ? 'temporarily unavailable' : 'not recorded') + '</div>'}<h4>${esc(row.label)}</h4><small>${esc(row.entity_id || row.label)}${c.video ? ' · Video thumbnail' : ''}</small>${metrics.map((m) => `<p>${esc(r.fields[m].label)} <b>${esc(fmt(row.values[m], r.fields[m], r.currency, w))}</b></p>`).join('')}${button('drill', 'Filter to this ad', `data-id="${esc(w.id)}" data-value="${esc(row.label)}" data-entity="${esc(row.entity_id)}"`)}${c.preview ? `<a href="${esc(c.preview)}" target="_blank" rel="noopener noreferrer">Open ad preview ↗</a>` : ''}</div>`;
        })
        .join(
          '',
        )}</div>${definitions(r, metrics)}<small>Performance of your own ad accounts. Metadata is joined by ad ID; previews do not change totals.</small>`;
    }
    function pivot(w, r, m) {
      if (!r.pivot) return table(w, r, [m]);
      const dates = [...new Set(r.pivot.map((x) => x.date))].sort();
      const groups = {};
      r.pivot.forEach((x) => {
        (groups[x.label + (x.entity_id ? ' · ' + x.entity_id : '')] ||= {})[x.date] = x.values[m];
      });
      return `<div class="rb-table-wrap" tabindex="0"><table class="rb-table"><thead><tr><th>${esc(r.fields[m].label)}</th>${dates.map((d) => `<th>${esc(d.slice(5))}</th>`).join('')}</tr></thead><tbody>${Object.entries(
        groups,
      )
        .slice(0, w.limit)
        .map(
          ([l, vs]) =>
            `<tr><td>${esc(l)}</td>${dates.map((d) => `<td class="${vs[d] != null ? 'rb-held' : ''}">${esc(fmt(vs[d], r.fields[m], r.currency, w))}</td>`).join('')}</tr>`,
        )
        .join('')}</tbody></table></div><small>Daily values; missing cells are unavailable.</small>`;
    }
    async function query() {
      controller?.abort();
      controller = new AbortController();
      const signal = controller.signal,
        epoch = ++state.queryEpoch;
      state.results = {};
      root.querySelectorAll('[data-card-body]').forEach(drawCard);
      // No client chosen: nothing to read until one is chosen in Filters.
      if (!client) return;
      const widgets = activePage().widgets.filter(
        (w) => !w.hidden && !hiddenSections().includes(w.section) && w.kind !== 'text' && !waitsFor(w).length,
      );
      let cursor = 0;
      async function work() {
        while (cursor < widgets.length && !signal.aborted) {
          const w = copy(widgets[cursor++]);
          try {
            const r = await fetch(address('/query'), {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-Report-Token': cfg.token },
              body: payload({ widget: asViewed(w), window: state.window, filters: scoped() }),
              signal,
              credentials: 'same-origin',
              cache: 'no-store',
            });
            let data;
            try {
              data = await r.json();
            } catch {
              data = { status: 'unavailable', message: refusal(r.status) };
            }
            if (epoch !== state.queryEpoch) return;
            state.results[w.id] = {
              ...(data.error ? { status: 'unavailable', message: data.error } : data),
              _definition: JSON.stringify(w),
            };
          } catch (e) {
            if (e.name === 'AbortError') return;
            if (epoch !== state.queryEpoch) return;
            state.results[w.id] = {
              status: 'unavailable',
              message: 'The connection was interrupted. Your layout is safe; retry this source.',
              _definition: JSON.stringify(w),
            };
          }
          if (epoch === state.queryEpoch) {
            const el = [...root.querySelectorAll('[data-card-body]')].find((el) => el.dataset.cardBody === w.id);
            if (el) drawCard(el);
          }
        }
      }
      await Promise.all([work(), work(), work()]);
    }
    async function queryOne(id) {
      // Round 151a: after a card's Save, only that card is read again.
      const held = activePage().widgets.find((x) => x.id === id);
      if (!client || !held || held.hidden || held.kind === 'text' || waitsFor(held).length) return;
      const w = copy(held),
        epoch = state.queryEpoch,
        // Round 308: the newest read of a card wins (R308-T2).
        seq = (state.oneSeq[id] = (state.oneSeq[id] || 0) + 1);
      let data;
      try {
        const r = await fetch(address('/query'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Report-Token': cfg.token },
          body: payload({ widget: asViewed(w), window: state.window, filters: scoped() }),
          credentials: 'same-origin',
          cache: 'no-store',
        });
        try {
          data = await r.json();
        } catch {
          data = { status: 'unavailable', message: refusal(r.status) };
        }
      } catch {
        data = { status: 'unavailable', message: 'The connection was interrupted. Your layout is safe; retry this source.' };
      }
      if (epoch !== state.queryEpoch || seq !== state.oneSeq[id]) return;
      state.results[w.id] = { ...(data.error ? { status: 'unavailable', message: data.error } : data), _definition: JSON.stringify(w) };
      const el = [...root.querySelectorAll('[data-card-body]')].find((x) => x.dataset.cardBody === w.id);
      if (el) drawCard(el);
    }
    root.addEventListener('change', (e) => {
      // Round 308: a viewer's new value for a rule they may change; only
      // that card is read again.
      const el = e.target;
      if (!el.matches?.('[data-viewrule]')) return;
      const w = activePage().widgets.find((x) => x.id === el.dataset.id);
      const i = Number(el.dataset.index);
      const f = w?.filters?.[i];
      const note = root.querySelector('[data-viewrule-error]');
      if (!f || !f.show) return;
      let value;
      try {
        value = ruleValue(f.op, el.value);
      } catch (err) {
        el.setAttribute('aria-invalid', 'true');
        if (note) note.textContent = err.message;
        return;
      }
      el.removeAttribute('aria-invalid');
      if (note) note.textContent = '';
      const key = viewKey(w);
      const mine = (state.viewRules[key] ??= {});
      if (JSON.stringify(value) === JSON.stringify(f.value)) delete mine[i];
      else mine[i] = { field: f.field, op: f.op, value };
      if (!Object.keys(mine).length) delete state.viewRules[key];
      el.classList.toggle('rb-changed', !!mine[i]);
      const reset = root.querySelector('[data-action="reset-filters"]');
      if (reset) reset.disabled = !(state.filters.length || Object.keys(state.viewRules).length);
      queryOne(w.id);
    });
    // Round 154: the builder's dialogs (filters, data details, saved
    // revisions) are shared panels (panels.js): Close, Escape from anywhere
    // and a tap on the shade close them, and focus goes back to the button
    // that opened them. Tab stays inside while one is open.
    function modal(title, body) {
      const old = document.querySelector('.rb-modal');
      if (old) old.dismiss ? old.dismiss() : old.remove();
      const parent = document.createElement('div');
      parent.className = 'rb-modal';
      parent.innerHTML = `<section class="rb-dialog" role="dialog" aria-modal="true" aria-label="${esc(title)}" tabindex="-1" data-panel><div class="rb-dialog-head"><h2>${esc(title)}</h2>${button('close-modal', 'Close', 'data-panel-close')}</div>${body}</section>`;
      const before = document.activeElement,
        dialog = parent.querySelector('.rb-dialog');
      // The opener says the dialog is open, so the press that opened it (a
      // click, or Enter or Space with no press) never counts as outside.
      const opener = before?.matches?.('[data-panel-opener]') ? before : null;
      if (opener) {
        dialog._septOpener = opener;
        opener.setAttribute('aria-expanded', 'true');
      }
      document.body.append(parent);
      const close = (focus = true) => {
        document.removeEventListener('keydown', hold, true);
        if (!parent.isConnected) return;
        parent.remove();
        if (opener) opener.setAttribute('aria-expanded', 'false');
        if (!focus) return;
        // A builder that drew itself again while the dialog was open has a
        // new copy of the opener; focus goes to that one.
        const again =
          before && !before.isConnected && before.dataset?.action
            ? root.querySelector(`[data-action="${cssq(before.dataset.action)}"]${before.dataset.id ? `[data-id="${cssq(before.dataset.id)}"]` : ''}`)
            : null;
        (again || before)?.focus();
      };
      // Apply and Restore close the dialog without moving focus, as before.
      parent.dismiss = () => close(false);
      // The Escape that closes this dialog closes only it: the chart drawer
      // under it stays open (the builder's own Escape skips a handled key).
      const hold = (e) => {
        if (!parent.isConnected) document.removeEventListener('keydown', hold, true);
        else if (e.key === 'Escape') e.preventDefault();
      };
      document.addEventListener('keydown', hold, true);
      parent.addEventListener('sept:panel-close', () => close());
      parent.addEventListener('click', (e) => {
        if (e.target.closest('[data-action="close-modal"]')) close();
      });
      parent.addEventListener('keydown', (e) => {
        if (e.key === 'Tab') {
          const els = [...parent.querySelectorAll('button,input,select,textarea,a[href]')].filter((x) => !x.disabled);
          if (e.shiftKey && document.activeElement === els[0]) {
            e.preventDefault();
            els.at(-1)?.focus();
          } else if (!e.shiftKey && document.activeElement === els.at(-1)) {
            e.preventDefault();
            els[0]?.focus();
          }
        }
      });
      dialog.focus();
      return parent;
    }
    function filterDialog(local = false) {
      const w = selected(),
        fields =
          local === true
            ? cfg.catalog[w.dataset].fields
            : Object.assign(
                {},
                ...Object.values(cfg.catalog)
                  .filter((d) => d.status === 'available')
                  .map((d) => d.fields),
              );
      const parent = modal(
        local === 'page' ? 'Filter this page' : local ? 'Filter this chart' : 'Filter the dashboard',
        `<p>Only compatible charts use this filter. Other charts explain their scope.</p><div class="rb-row"><label>Field<select id="filter-field">${options(
          Object.entries(fields).map(([id, f]) => [id, f.label + ' · ' + id]),
          '',
        )}</select></label><label>Condition<select id="filter-op">${options(
          OPERATORS,
          'eq',
        )}</select></label><label>Value<input id="filter-value"></label></div><p class="rb-note" data-filter-error role="alert"></p><p class="rb-note">Metric thresholds narrow the groups shown; total cards keep the scope their dimension filters set.</p><button type="button" id="apply-filter" class="btn primary">Apply filter</button>`,
      );
      parent.querySelector('#apply-filter').onclick = () => {
        const f = {
          field: parent.querySelector('#filter-field').value,
          op: parent.querySelector('#filter-op').value,
          value: parent.querySelector('#filter-value').value,
        };
        try {
          f.value = ruleValue(f.op, f.value);
        } catch (err) {
          const note = parent.querySelector('[data-filter-error]');
          if (note) note.textContent = err.message;
          return;
        }
        parent.dismiss();
        if (local === 'page')
          touch(() => {
            activePage().filters ??= [];
            activePage().filters.push(f);
          });
        else if (local) touch(() => w.filters.push(f));
        else {
          state.filters.push(f);
          if (state.editing) state.dirty = true;
          state.pagination = {};
          render();
          query();
        }
      };
    }
    root.addEventListener('click', async (e) => {
      const b = e.target.closest('[data-action]');
      if (!b || b.disabled) return;
      const a = b.dataset.action,
        w = activePage().widgets.find((x) => x.id === b.dataset.id) || selected(),
        p = activePage();
      // A click on a card selects it for Chart properties, except inside its
      // own menus and forms.
      if (a === 'select' && b.tagName === 'ARTICLE' && e.target !== b && e.target.closest('input,select,textarea,label,.rb-card-menu,.rb-confirm,.rb-move,.rb-globe'))
        return;
      if (a === 'select' && b.tagName === 'ARTICLE' && b.dataset.id === state.selected) return;
      const menus = ['more', 'move-section', 'move-apply', 'move-cancel', 'ask-delete', 'confirm-delete', 'keep-widget'];
      if (!menus.includes(a) && (state.more || state.confirmDelete || state.moving)) {
        state.more = state.confirmDelete = state.moving = null;
        if (['duplicate', 'up', 'down', 'hide', 'select', 'open-editor'].includes(a) === false) render();
      }
      try {
        switch (a) {
          case 'edit':
            if (!canEdit()) break;
            // Round 1055: Customize loads the editor first, then runs again.
            if (!state.editing && !editor()) {
              loadEditor(b);
              break;
            }
            if (!state.editing && cfg.catalog_full === false) {
              // One read at a time; a redraw while it runs may draw a new
              // Customize button, so the flag, not the button, holds it.
              if (opening) break;
              opening = true;
              b.disabled = true;
              toast('Opening the editor…');
              const ready = await ensureFull();
              opening = false;
              // Turbo may have left this page while the catalog was read.
              if (!root.isConnected) return;
              b.disabled = false;
              if (!ready) {
                toast('The editor could not open just now. Your dashboard is still here; press Customize to try again.', true);
                break;
              }
              toast('');
              state.editing = true;
            } else state.editing = !state.editing;
            // A viewer's own rule values end when customizing starts, so
            // what is saved next is what every card reads (R308-T1).
            if (state.editing && Object.keys(state.viewRules).length) {
              state.viewRules = {};
              query();
            }
            syncUrl();
            render();
            break;
          case 'save':
            await save();
            break;
          case 'reload':
            await load();
            break;
          case 'refresh':
            query();
            toast('Refreshing this dashboard.');
            break;
          case 'page':
            state.confirmPage = false;
            state.naming = null;
            state.page = b.dataset.id;
            state.selected = null;
            state.pagination = {};
            syncUrl();
            render();
            query();
            break;
          case 'filters':
            // Round 736: every available field, as before; a failed read
            // still opens the dialog with the fields this view carries.
            if (cfg.catalog_full === false) {
              const ready = await ensureFull();
              if (!root.isConnected) return;
              if (!ready) toast('The full field list could not be read just now. These are the fields this dashboard uses.', true);
            }
            filterDialog();
            break;
          case 'remove-filter':
            state.filters.splice(Number(b.dataset.index), 1);
            if (state.editing) state.dirty = true;
            render();
            query();
            break;
          case 'reset-filters':
            if (state.filters.length && state.editing) state.dirty = true;
            state.filters = [];
            state.viewRules = {};
            state.pagination = {};
            render();
            query();
            break;
          case 'apply-formula': {
            const expr = root.querySelector('#rb-calc').value,
              label = root.querySelector('#rb-calc-label').value,
              unit = root.querySelector('#rb-calc-unit').value;
            touch(() => {
              w.formula = { expression: expr, label, unit };
            });
            break;
          }
          case 'remove-formula':
            touch(() => {
              w.formula = null;
            });
            break;
          case 'prev-rows':
            state.pagination[w.id] = Math.max(0, (state.pagination[w.id] || 0) - 1);
            render();
            break;
          case 'next-rows':
            state.pagination[w.id] = (state.pagination[w.id] || 0) + 1;
            render();
            break;
          case 'sort-table': {
            const old = state.sorts[w.id];
            state.sorts[w.id] = { key: b.dataset.key, desc: old?.key === b.dataset.key ? !old.desc : true };
            render();
            break;
          }
          case 'drill': {
            let field = w.dimension,
              value = b.dataset.value;
            const idField = {
              campaign_name: 'campaign_id',
              adset_name: 'adset_id',
              ad_name: 'ad_id',
              ad_group_name: 'ad_group_id',
              ad_group_ad_ad_name: 'ad_group_ad_ad_id',
            }[field];
            if (idField && b.dataset.entity) {
              field = idField;
              value = b.dataset.entity;
            }
            state.filters.push({ field, op: 'eq', value });
            if (state.editing) state.dirty = true;
            state.pagination = {};
            render();
            query();
            toast('Filtered to ' + b.dataset.value + '. Reset filters to return.');
            break;
          }
          case 'details': {
            const r = state.results[w.id];
            if (!r || !r.fields || r.kind === 'budget') {
              toast(r?.message || 'No data yet.', true);
              break;
            }
            const metrics = shownMetrics(w, r);
            modal(
              w.title,
              `<p class="rb-note">${esc(r.source)} · ${esc(r.start)} to ${esc(r.end)} · ${esc(r.currency)}<br>${esc(r.account_scope || '')}<br>${esc(r.provenance)}<br>Retrieved ${esc(r.retrieved_at)}<br>${esc(r.grain)}</p><dl>${metrics.map((m) => `<dt><b>${esc(r.fields[m].label)}</b></dt><dd>${esc(r.fields[m].description)}</dd>`).join('')}</dl><div class="rb-table-wrap"><table class="rb-table"><thead><tr><th>${r.series.length ? 'Date' : 'Group'}</th>${metrics.map((m) => `<th>${esc(r.fields[m].label)}</th>`).join('')}</tr></thead><tbody>${(r.series.length ? r.series : r.rows).map((row) => `<tr><td>${esc(row.label)}</td>${metrics.map((m) => `<td>${row.filtered ? 'Filtered out' : esc(fmt(row.values[m], r.fields[m], r.currency))}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`,
            );
            break;
          }
          case 'csv': {
            if (!client || w.kind === 'budget') break;
            const r = await fetch(address('/query'), {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-Report-Token': cfg.token },
              body: payload({ widget: asViewed(w), window: state.window, filters: scoped(), export: 'csv' }),
              credentials: 'same-origin',
              cache: 'no-store',
            });
            if (!r.ok) {
              let why = refusal(r.status);
              try {
                const j = await r.json();
                why = j.error || j.message || why;
              } catch {
                /* not JSON: the status says enough */
              }
              throw new Error(why);
            }
            if (!r.headers.get('Content-Type')?.includes('text/csv'))
              throw new Error('No exportable data for this chart.');
            const url = URL.createObjectURL(await r.blob());
            const el = document.createElement('a');
            el.href = url;
            el.download = (cfg.file_stem || 'dashboard') + '.csv';
            el.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
            break;
          }
          case 'print': {
            toast('Print or save the current page as PDF. For large tables, use CSV for all rows.');
            window.print();
            break;
          }
          case 'retry':
            query();
            break;
          case 'restore-version': {
            if (!canEdit()) break;
            const parent = modal(
              'Restore a saved revision',
              state.history
                .map(
                  (h) =>
                    `<p><button type="button" data-restore="${esc(h.revision)}">Restore revision ${esc(h.revision)}</button></p>`,
                )
                .join('') + '<p class="rb-note">A restored revision opens as an unsaved draft.</p>',
            );
            parent.querySelectorAll('[data-restore]').forEach(
              (el) =>
                (el.onclick = async () => {
                  try {
                    const r = await api('/restore?revision=' + encodeURIComponent(el.dataset.restore));
                    parent.dismiss();
                    touch(() => {
                      const keep = state.definition.title;
                      state.definition = r.definition;
                      state.definition.title = keep;
                      state.filters = copy(r.definition.filters || []);
                      state.selected = null;
                    });
                    toast('Revision restored as an unsaved draft. Save to publish it.');
                  } catch (err) {
                    toast(err.message, true);
                  }
                }),
            );
            break;
          }
          default:
            // Round 1055: every other action is the editor's (report-builder-edit.js),
            // loaded on the first one.
            if (editor()) await E.click(a, b, w, p, e);
            else loadEditor(b);
        }
      } catch (err) {
        toast(err.message, true);
      }
    });
    editor();
    render();
    if (!hosted) query();
    // Round 159: a hosted builder holds the widgets it was asked to edit or
    // draw on its one page.
    function hold(w) {
      const p = activePage(),
        at = p.widgets.findIndex((x) => x.id === w.id);
      if (at < 0) p.widgets.push(copy(w));
      else p.widgets[at] = copy(w);
    }
    return {
      root,
      edit: (w, tab = 'data') => {
        hold(w);
        ed('openEditor', w.id, tab);
        return !!state.drawer;
      },
      draw: (el, w, result) => {
        hold(w);
        state.results[w.id] = { ...result, _definition: JSON.stringify(activePage().widgets.find((x) => x.id === w.id)) };
        el.dataset.cardBody = w.id;
        drawCard(el);
      },
      isDirty: () => state.dirty && root.isConnected,
      definition: () => copy(state.definition),
      // QA-151A-3: Escape closes the drawer wherever focus is.
      escape: () => {
        if (!state.drawer || !root.isConnected || document.querySelector('.rb-modal')) return false;
        ed('closeEditor');
        return true;
      },
      stop: () => controller?.abort(),
    };
  }

  // Leaving with unsaved layout changes asks first, by Turbo or by the browser.
  document.addEventListener('turbo:before-visit', (e) => {
    if (current?.isDirty() && !confirm('Leave without saving your dashboard changes?')) e.preventDefault();
  });
  window.addEventListener('beforeunload', (e) => {
    if (current?.isDirty()) {
      e.preventDefault();
      e.returnValue = '';
    }
  });
  document.addEventListener('turbo:before-render', () => current?.stop());
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !e.defaultPrevented && current?.escape?.()) e.preventDefault();
  });
  document.addEventListener('turbo:before-cache', () => {
    const root = document.getElementById('report-builder');
    if (root) {
      delete root.dataset.rbBound;
      root.innerHTML = '';
    }
  });
  document.addEventListener('DOMContentLoaded', boot);
  document.addEventListener('turbo:load', boot);
  // Loaded only on the pages that need it, it may arrive after turbo:load.
  if (document.readyState !== 'loading') boot();
})();
