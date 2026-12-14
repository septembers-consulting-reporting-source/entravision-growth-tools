/* Dashboards, the editor (round 1055): Customize, the widget drawer, the
   field library, section and widget pickers, card tools, resizing, drag and
   drop, custom metrics and widget templates. The filter dialog stays in the
   view, since every viewer can add a filter. Split from
   report-builder.js so a named or a client's read only dashboard loads only
   the view; report-builder.js asks for this file on the first editor action.
   It only registers the factory: report-builder.js calls it once per mount
   with the view's own parts, and its listeners go on that mount's root. */
(() => {
  'use strict';
  window.DashboardBuilderEditor = function (h) {
    // Made for view version 1 (report-builder.js EDITOR_VERSION).
    if (!h || h.v !== 1) return null;
    const { root, cfg, uid, state, canEdit, blocked, fieldMetric, touch, activePage, selected, toast, esc, button, SOURCE_MARKS, options, api, render, syncUrl, cssq, client, deps, futureKinds, pacingSets, ruleText, KINDS, PLOTS, kindLabel, OPERATORS, NO_VALUE, colors, FORMATS, palettes, copy, hosted, globeReady, payload, scoped, address, ruleValue, cacheSaved, queryOne, MAX_SECTIONS, filterDialog, hiddenSections, stepFilters, query } = h;
    let dragged = null;
    function newWidget(ds, metric, kind = 'scorecard') {
      const fields = cfg.catalog[ds].fields;
      return {
        id: uid('chart'),
        title: fields[metric]?.label || 'New chart',
        dataset: ds,
        metrics: [metric],
        kind,
        dimension: fields.date ? 'date' : Object.keys(fields).find((k) => fields[k].kind === 'dimension'),
        width: kind === 'scorecard' ? 4 : 12,
        height: 300,
        hidden: false,
        section: 'Performance',
        filters: [],
        filter_mode: 'all',
        sort: 'desc',
        limit: 10,
        color: '#3F83E8',
        note: '',
        date_override: null,
        formula: null,
        parameters: {},
        compare_detail: false,
        plot: 'clustered',
        sort_by: null,
        then_by: null,
        show_header: true,
        show_source: true,
        show_change: true,
        number_format: 'auto',
        decimals: null,
      };
    }
    function addMetric(ds, id) {
      if (!state.editing || !canEdit() || blocked(cfg.catalog[ds])) return;
      const f = fieldMetric(ds, id);
      if (!f || f.waits) return;
      if (ds === 'ingest_coverage') {
        // The receipts make one kind of card: the data last updated stamp.
        touch(() => {
          const nw = newWidget(ds, 'row_count', 'freshness');
          Object.assign(nw, { title: 'Data last updated', dimension: 'report', width: 12, section: 'Data freshness' });
          activePage().widgets.push(nw);
          state.selected = nw.id;
        });
        return;
      }
      touch(() => {
        const w = selected();
        if (w && w.dataset === ds && w.kind !== 'budget' && w.kind !== 'freshness') {
          if (f.kind === 'dimension') {
            w.dimension = id;
            if (w.kind === 'scorecard') w.kind = 'bar';
          } else if (!w.metrics.includes(id) && w.metrics.length < 5) w.metrics.push(id);
        } else {
          const metric =
            f.kind === 'metric'
              ? id
              : Object.keys(cfg.catalog[ds].fields).find((x) => cfg.catalog[ds].fields[x].kind === 'metric');
          const nw = newWidget(ds, metric, f.kind === 'dimension' ? 'table' : 'scorecard');
          if (f.kind === 'dimension') {
            nw.dimension = id;
            nw.title = (cfg.catalog[ds].fields[metric]?.label || 'Results') + ' by ' + f.label.toLowerCase();
          }
          activePage().widgets.push(nw);
          state.selected = nw.id;
        }
      });
    }
    function movePage(id, to) {
      const ps = state.definition.pages,
        from = ps.findIndex((x) => x.id === id);
      if (from < 0 || to < 0 || to >= ps.length || to === from) return false;
      touch(() => {
        const [moved] = ps.splice(from, 1);
        ps.splice(to, 0, moved);
      });
      toast(`Moved to place ${to + 1} of ${ps.length}. Save changes to keep it.`);
      return true;
    }
    function pageConfirm(p) {
      const n = p.widgets.length;
      return `<div class="rb-confirm rb-page-confirm" role="group" aria-label="Delete this section?"><p>Delete the section ${esc(p.title)}${n ? ` and its ${n} chart${n === 1 ? '' : 's'}` : ''}? Undo brings it back until you save.</p>${button('keep-page', 'Keep')}${button('confirm-delete-page', 'Delete section', 'class="btn danger"')}</div>`;
    }
    function namingForm() {
      const n = state.naming;
      return `<div class="rb-move rb-naming" role="group" aria-label="Save this section as a template" data-naming><label>Template name<input data-section-name maxlength="80" required value="${esc(n.name)}"></label>${button('save-section', n.busy ? 'Saving…' : 'Save template', `class="btn primary" ${n.busy ? 'disabled' : ''}`)}${button('cancel-save-section', 'Cancel')}<small>Saved for your agency. Your team can add it to any dashboard; changing a copy never changes the template.</small>${n.error ? `<p class="rb-drawer-error" role="alert">${esc(n.error)}</p>` : ''}</div>`;
    }
    function srcIcons(sources) {
      return (sources || [])
        .map((x) => `<span class="rb-src rb-src-${esc(x.id)}" role="img" aria-label="${esc(x.label)}" title="${esc(x.label)}">${esc(SOURCE_MARKS[x.id] || x.label.slice(0, 2))}</span>`)
        .join('');
    }
    function picker() {
      const k = state.picker,
        r = k.result;
      const opts = (list, value, all) =>
        `<option value="">${all}</option>` + list.map((x) => {
          const [v, l] = typeof x === 'string' ? [x, x] : [x.id, x.label];
          return `<option value="${esc(v)}" ${v === value ? 'selected' : ''}>${esc(l)}</option>`;
        }).join('');
      const cards = r
        ? r.items
            .map(
              (it) => `<article class="rb-picker-card" data-section="${esc(it.id)}"><div class="rb-picker-thumb">${it.preview}</div><div class="rb-picker-body"><h3>${esc(it.name)}</h3><p class="rb-picker-meta"><span class="rb-srcs">${srcIcons(it.sources)}</span><span>Used ${esc(it.used)} time${it.used === 1 ? '' : 's'}</span></p><p class="rb-picker-from">${esc(it.template)} · ${esc(it.type)} · ${esc(it.cards)} chart${it.cards === 1 ? '' : 's'}</p>${button('picker-add', 'Add', `class="btn" data-id="${esc(it.id)}" aria-label="Add ${esc(it.name)}" ${k.busy ? 'disabled' : ''}`)}</div></article>`,
            )
            .join('')
        : '';
      const count = !r ? (k.error ? '' : 'Loading the library…') : r.total ? `${r.total} section${r.total === 1 ? '' : 's'}${r.pages > 1 ? ` · page ${r.page} of ${r.pages}` : ''}` : 'No sections match. Clear the search or the filters.';
      return `<div class="rb-picker-scrim" data-picker-scrim></div><section class="rb-picker" id="rb-section-picker" role="dialog" aria-modal="true" aria-labelledby="rb-picker-title" data-panel><div class="rb-picker-head"><h2 id="rb-picker-title">Create a new section</h2><button type="button" class="rb-picker-close" data-panel-close aria-label="Close"><span aria-hidden="true">×</span> Close</button></div><div class="rb-picker-tools"><input type="search" data-picker="q" aria-label="Search sections" placeholder="Search sections" maxlength="80" value="${esc(k.q)}"><select data-picker="source" aria-label="Source">${opts(r?.sources || k.sources || [], k.source, 'All sources')}</select><select data-picker="type" aria-label="Type">${opts(r?.types || k.types || [], k.type, 'All types')}</select><select data-picker="sort" aria-label="Sort">${options([['used', 'Most used'], ['newest', 'Newest']], k.sort)}</select>${button('picker-blank', '＋ Blank section', 'class="btn primary"')}</div><p class="rb-picker-count" role="status" aria-live="polite">${esc(count)}</p>${k.error ? `<p class="rb-drawer-error" role="alert">${esc(k.error)}</p>` : ''}<div class="rb-picker-grid">${cards}</div>${r && r.pages > 1 ? `<nav class="rb-picker-pages" aria-label="Library pages">${button('picker-prev', '← Previous', r.page <= 1 ? 'disabled' : '')}<span>Page ${esc(r.page)} of ${esc(r.pages)}</span>${button('picker-next', 'Next →', r.page >= r.pages ? 'disabled' : '')}</nav>` : ''}</section>`;
    }
    function redrawPicker(focus) {
      const el = root.querySelector('.rb-picker');
      if (!el || !state.picker) return;
      const active = document.activeElement,
        sel = active && el.contains(active) && active.dataset.picker ? `[data-picker="${active.dataset.picker}"]` : '';
      const caret = sel && active.selectionStart !== undefined ? active.selectionStart : null;
      const tmp = document.createElement('div');
      tmp.innerHTML = picker();
      el.replaceWith(tmp.querySelector('.rb-picker'));
      const back = root.querySelector('.rb-picker ' + (focus || sel || '.rb-picker-close'));
      if (focus || sel) back?.focus();
      if (sel && caret !== null && back?.setSelectionRange && back.type === 'search') {
        try {
          back.setSelectionRange(caret, caret);
        } catch {
          /* not every input keeps a caret */
        }
      }
    }
    async function loadLibrary(focus) {
      const k = state.picker;
      if (!k) return;
      const epoch = ++k.epoch;
      const qs = new URLSearchParams({ q: k.q, source: k.source, type: k.type, sort: k.sort, page: String(k.page) });
      try {
        const r = await api('/sections/library?' + qs.toString());
        if (state.picker !== k || epoch !== k.epoch) return; // a later search answered first, or it closed
        k.result = r;
        k.page = r.page;
        k.error = '';
        k.sources = r.sources;
        k.types = r.types;
      } catch (err) {
        if (state.picker !== k || epoch !== k.epoch) return;
        k.error = err.message;
      }
      redrawPicker(focus);
    }
    function openPicker(opener) {
      state.picker = { q: '', source: '', type: '', sort: 'used', page: 1, result: null, error: '', busy: false,
        epoch: 0, opener };
      state.confirmPage = false;
      state.naming = null;
      render();
      root.querySelector('.rb-picker [data-picker="q"]')?.focus();
      loadLibrary();
    }
    function closePicker() {
      if (!state.picker) return;
      const opener = state.picker.opener;
      state.picker = null;
      render();
      (root.querySelector(`[data-action="${opener}"]`) || root.querySelector('[data-action="add-section"]'))?.focus();
    }
    function addSection(np, words) {
      state.picker = null;
      touch(() => {
        state.definition.pages.push(np);
        state.page = np.id;
        state.selected = null;
      });
      syncUrl();
      toast(words);
      root.querySelector('.rb-tab.active')?.focus();
    }
    // Pointer drag for the tabs: one code path for a mouse, a finger or a pen.
    let tabDrag = null;
    function tabAt(x) {
      const tabs = [...root.querySelectorAll('.rb-tab[data-tab-drag]')];
      let at = tabs.length - 1;
      for (let i = 0; i < tabs.length; i++) {
        const b = tabs[i].getBoundingClientRect();
        if (x < b.left + b.width / 2) {
          at = i;
          break;
        }
      }
      return at;
    }
    root.addEventListener('pointerdown', (e) => {
      const tab = e.target.closest?.('.rb-tab[data-tab-drag]');
      if (!tab || !state.editing || e.button > 0) return;
      // A finger or a pen starts a drag on the grip, so the row still scrolls.
      if (e.pointerType && e.pointerType !== 'mouse' && !e.target.closest('[data-tab-grip]')) return;
      tabDrag = { id: tab.dataset.id, x: e.clientX, moved: false, el: tab };
    });
    root.addEventListener('pointermove', (e) => {
      if (!tabDrag) return;
      if (!tabDrag.moved && Math.abs(e.clientX - tabDrag.x) < 6) return;
      tabDrag.moved = true;
      e.preventDefault();
      tabDrag.el.classList.add('dragging');
      // QA-152C-2: near either end of a row that scrolls, the row scrolls.
      const row = tabDrag.el.closest('.rb-tabs');
      if (row && row.scrollWidth > row.clientWidth) {
        const box = row.getBoundingClientRect();
        if (e.clientX < box.left + 40) row.scrollLeft = Math.max(0, row.scrollLeft - 16);
        else if (e.clientX > box.right - 40) row.scrollLeft = Math.min(row.scrollWidth - row.clientWidth, row.scrollLeft + 16);
      }
      const at = tabAt(e.clientX);
      root.querySelectorAll('.rb-tab[data-tab-drag]').forEach((t, i) => t.classList.toggle('drop-before', i === at && t !== tabDrag.el));
    });
    function endTabDrag(e, cancel) {
      if (!tabDrag) return;
      const d = tabDrag;
      tabDrag = null;
      d.el.classList.remove('dragging');
      root.querySelectorAll('.drop-before').forEach((t) => t.classList.remove('drop-before'));
      if (!d.moved || cancel) return;
      // The click that ends a drag never also switches the tab.
      const swallow = (ev) => {
        ev.stopPropagation();
        ev.preventDefault();
      };
      root.addEventListener('click', swallow, { capture: true, once: true });
      setTimeout(() => root.removeEventListener('click', swallow, { capture: true }), 0);
      if (!movePage(d.id, tabAt(e.clientX))) render();
      root.querySelector(`.rb-tab[data-id="${cssq(d.id)}"]`)?.focus();
    }
    root.addEventListener('pointerup', (e) => endTabDrag(e, false));
    root.addEventListener('pointercancel', (e) => endTabDrag(e, true));
    // Round 153a (docket 5c): drag to resize a card in Customize. A handle on
    // the right edge sets the width; one on the corner sets width and height.
    // Widths snap to the grid's own spans and heights to the Chart height
    // slider's steps, so a drag can only make a size the drawer could make.
    // One code path for a mouse, a finger or a pen; Shift with the arrow keys
    // on the focused card is the keyboard way. The size shows while dragging
    // and is kept by the same Undo and Save as every other change. Moving a
    // card stays the browser's own drag; a resize turns it off until it ends.
    const GRID_WIDTHS = [3, 4, 6, 8, 12],
      WIDTH_WORDS = { 3: 'Quarter', 4: 'Third', 6: 'Half', 8: 'Two thirds', 12: 'Full width' },
      HEIGHT_MIN = 180,
      HEIGHT_MAX = 800,
      HEIGHT_STEP = 20;
    let gridResize = null;
    const snapWidth = (cols) => GRID_WIDTHS.reduce((best, n) => (Math.abs(n - cols) < Math.abs(best - cols) ? n : best), GRID_WIDTHS[0]);
    const snapHeight = (px) => Math.min(HEIGHT_MAX, Math.max(HEIGHT_MIN, Math.round(px / HEIGHT_STEP) * HEIGHT_STEP));
    const resizes = (w) => !['budget'].includes(w.kind); // pacing has no Chart height
    const sizeWords = (width, height, tall) => `${WIDTH_WORDS[width]}${tall ? `, ${height} pixels tall` : ''}`;
    function resizeHandles(w) {
      const title = 'Drag to resize. Shift with the arrow keys resizes it too.';
      return `<span class="rb-resize rb-resize-e" data-resize="e" title="${title}" aria-hidden="true"></span>${resizes(w) ? `<span class="rb-resize rb-resize-se" data-resize="se" title="${title}" aria-hidden="true"></span>` : ''}<span class="rb-resize-size" aria-hidden="true"></span>`;
    }
    function resizeTo(id, width, height, quiet) {
      const w = activePage().widgets.find((x) => x.id === id);
      if (!w || (w.width === width && w.height === height)) return false;
      touch(() => {
        w.width = width;
        w.height = height;
      });
      if (!quiet) toast(`Size: ${sizeWords(width, height, resizes(w))}. Undo puts it back; Save keeps it.`);
      return true;
    }
    root.addEventListener('pointerdown', (e) => {
      const handle = e.target.closest?.('[data-resize]');
      if (!handle || !state.editing || e.button > 0) return;
      const card = handle.closest('.rb-card[data-widget]'),
        grid = card?.closest('.rb-grid'),
        w = card && activePage().widgets.find((x) => x.id === card.dataset.widget);
      if (!w || !grid) return;
      e.preventDefault();
      e.stopPropagation();
      const gap = parseFloat(getComputedStyle(grid).columnGap) || 16,
        box = card.getBoundingClientRect();
      gridResize = {
        id: w.id,
        el: card,
        tall: handle.dataset.resize === 'se' && resizes(w),
        x: e.clientX,
        y: e.clientY,
        // One column and its gap, in pixels, so a drag counts in columns.
        step: Math.max(1, (grid.getBoundingClientRect().width - 11 * gap) / 12 + gap),
        width: w.width,
        height: w.height,
        boxHeight: box.height || w.height,
        to: { width: w.width, height: w.height },
        style: card.getAttribute('style') || '',
        moved: false,
        pointer: e.pointerId,
      };
      card.draggable = false;
      // QA-153A-1: Escape cancels wherever focus is (even on the body), so
      // it is heard on the document, first, for as long as the drag lasts.
      document.addEventListener('keydown', escapeResize, true);
      try {
        if (e.pointerId !== undefined) handle.setPointerCapture?.(e.pointerId);
      } catch (_) {
        /* a synthetic pointer has nothing to capture */
      }
    });
    root.addEventListener('pointermove', (e) => {
      const r = gridResize;
      if (!r) return;
      const dx = e.clientX - r.x,
        dy = e.clientY - r.y;
      if (!r.moved && Math.abs(dx) < 4 && Math.abs(dy) < 4) return;
      r.moved = true;
      e.preventDefault();
      r.to = {
        width: snapWidth(r.width + dx / r.step),
        height: r.tall ? snapHeight(r.height + dy) : r.height,
      };
      // The live picture: the span the card will take, and its new height.
      // The style is written whole so the grid's own rules still read --span.
      r.el.setAttribute('style', `--span:${r.to.width}${r.tall ? `;height:${Math.max(120, r.boxHeight + (r.to.height - r.height))}px` : ''}`);
      r.el.classList.add('resizing');
      const tag = r.el.querySelector('.rb-resize-size');
      if (tag) tag.textContent = sizeWords(r.to.width, r.to.height, r.tall);
    });
    function escapeResize(e) {
      if (!gridResize || e.key !== 'Escape') return;
      e.preventDefault();
      e.stopImmediatePropagation();
      endResize(true);
    }
    function endResize(cancel) {
      document.removeEventListener('keydown', escapeResize, true);
      const r = gridResize;
      if (!r) return false;
      gridResize = null;
      r.el.classList.remove('resizing');
      r.el.setAttribute('style', r.style);
      r.el.draggable = true;
      const tag = r.el.querySelector('.rb-resize-size');
      if (tag) tag.textContent = '';
      if (!r.moved) return true;
      // The click that ends a resize never also selects or opens anything.
      const swallow = (ev) => {
        ev.stopPropagation();
        ev.preventDefault();
      };
      root.addEventListener('click', swallow, { capture: true, once: true });
      setTimeout(() => root.removeEventListener('click', swallow, { capture: true }), 0);
      if (!cancel && resizeTo(r.id, r.to.width, r.to.height)) root.querySelector(`.rb-card[data-widget="${cssq(r.id)}"]`)?.focus();
      return true;
    }
    root.addEventListener('pointerup', () => endResize(false));
    root.addEventListener('pointercancel', () => endResize(true));
    root.addEventListener('keydown', (e) => {
      // The keyboard way: Shift with Left or Right steps the width through
      // the spans; Shift with Up or Down steps the height.
      const card = e.target;
      if (!state.editing || !e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || !card.matches?.('article.rb-card[data-widget]')) return;
      if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
      const w = activePage().widgets.find((x) => x.id === card.dataset.widget);
      if (!w) return;
      e.preventDefault();
      e.stopPropagation();
      let width = w.width,
        height = w.height;
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        const at = GRID_WIDTHS.indexOf(snapWidth(w.width)) + (e.key === 'ArrowRight' ? 1 : -1);
        width = GRID_WIDTHS[Math.min(GRID_WIDTHS.length - 1, Math.max(0, at))];
      } else if (resizes(w)) {
        height = snapHeight(w.height + (e.key === 'ArrowDown' ? HEIGHT_STEP : -HEIGHT_STEP));
      }
      if (resizeTo(w.id, width, height)) root.querySelector(`.rb-card[data-widget="${cssq(w.id)}"]`)?.focus();
      else toast(`Size: ${sizeWords(w.width, w.height, resizes(w))}. This is as far as it goes.`);
    });
    function library() {
      const dsid =
        state.libraryDataset ||
        selected()?.dataset ||
        Object.keys(cfg.catalog).find((k) => cfg.catalog[k].status === 'available') ||
        Object.keys(cfg.catalog)[0];
      state.libraryDataset = dsid;
      const ds = cfg.catalog[dsid];
      const why =
        ds.status === 'not_connected' && client
          ? `${client.name} does not have this source connected. Cards from it show data for every client that has it.`
          : ds.status !== 'available'
            ? ds.reason
            : '';
      return `<aside class="rb-library" aria-label="Field library"><h2>Build your dashboard</h2>${button('x-open-lib', 'Add widget from library', `class="rb-lib-open" data-opener="fields" data-panel-opener aria-haspopup="dialog" aria-controls="rb-widget-library" aria-expanded="${state.x153?.lib ? 'true' : 'false'}"`)}<small>A metric is a number to measure. A dimension groups that number, such as campaign or channel.</small><label class="rb-sr" for="rb-source">Data source</label><select id="rb-source" data-control="library-dataset">${options(
        Object.values(cfg.catalog).map((d) => [
          d.id,
          d.label + (d.status !== 'available' ? ' · ' + d.status.replace('_', ' ') : ''),
        ]),
        dsid,
      )}</select><input aria-label="Search fields" placeholder="Search fields…" data-control="field-search" value="${esc(state.search)}">${why ? `<p class="rb-note">${esc(why)}</p>` : ''}<div id="rb-field-list">${fieldList(ds)}</div><details class="rb-versions"><summary>Layout and versions</summary><label>Starting layout<select data-control="preset">${options(Object.entries(cfg.presets), state.definition.preset)}</select></label>${cfg.template && state.definition.preset === cfg.template ? button('reset-layout', 'Reset to template') : button('reset-layout', 'Restore starting layout')}${button('restore-version', 'Restore a saved revision', `data-panel-opener aria-haspopup="dialog"${state.history.length ? '' : ' disabled'}`)}${button('reload', 'Reload saved dashboard')}</details></aside>`;
    }
    function fieldList(ds) {
      const groups = {};
      for (const [id, f] of Object.entries(ds.fields)) {
        if (!`${f.label} ${f.description} ${id}`.toLowerCase().includes(state.search.toLowerCase())) continue;
        (groups[f.category] ||= []).push([id, f]);
      }
      return (
        Object.entries(groups)
          .map(
            ([cat, fs]) =>
              `<details open><summary>${esc(cat)} <small>${fs.length}</small></summary>${fs.map(([id, f]) => `<div class="rb-field" draggable="true" data-field="${esc(id)}" data-dataset="${esc(ds.id)}"><span class="type ${f.kind}">${f.kind === 'metric' ? '123' : 'ABC'}</span><div><b>${esc(f.label)}</b><small>${esc(f.description)}</small></div>${f.waits ? `<small class="rb-field-waits">${esc((deps[f.waits] || {}).label || 'Waiting')}</small>` : ''}${button('add-field', '+', `data-field="${esc(id)}" data-dataset="${esc(ds.id)}" aria-label="Add ${esc(f.label)}" ${blocked(ds) || f.waits ? 'disabled' : ''}`)}</div>`).join('')}</details>`,
          )
          .join('') || '<small>No matching fields.</small>'
      );
    }
    function inspector(w) {
      if (!w)
        return '<aside class="rb-inspector"><h2>Chart properties</h2><p class="rb-note">Select a card to configure its fields, appearance and filters.</p></aside>';
      const ds = cfg.catalog[w.dataset],
        f = ds.fields;
      const pacing = w.kind === 'budget';
      const fresh = w.kind === 'freshness';
      const datasets = Object.values(cfg.catalog).filter((d) =>
        fresh ? d.id === 'ingest_coverage' : d.id !== 'ingest_coverage' && (!pacing || pacingSets.includes(d.id)),
      );
      return `<aside class="rb-inspector" aria-label="Chart properties"><h2>Chart properties</h2><small>${esc(w.title)}</small><div class="rb-props"><label>Title<input data-prop="title" value="${esc(w.title)}" maxlength="160"></label><label>Group<input data-prop="section" value="${esc(w.section)}" maxlength="80"></label><label>Chart type<select data-prop="kind">${options(
        (fresh
          ? []
          : [
              'scorecard',
              'line',
              'area',
              'bar',
              'stacked',
              'combo',
              'donut',
              'table',
              'pivot',
              'stages',
              'text',
              'budget',
              'creative',
              'globe',
            ]
        )
          .concat(fresh || futureKinds[w.kind] ? [w.kind] : [])
          .map((k) => [
            k,
            { stages: 'Stage activity', combo: 'Combined trend', budget: 'Budget and pacing', freshness: 'Data freshness' }[k] ||
              (futureKinds[k] ? (deps[futureKinds[k]]?.label || k) + ' (waiting)' : k[0].toUpperCase() + k.slice(1)),
          ]),
        w.kind,
      )}</select></label>${w.kind === 'scorecard' ? `<label class="check"><input type="checkbox" data-control="compare-detail" ${w.compare_detail ? 'checked' : ''}>Show the change and the prior value</label>` : ''}<label>Dataset<select data-prop="dataset">${options(
        datasets.map((d) => [d.id, d.label]),
        w.dataset,
      )}</select></label>${
        pacing
          ? `<p class="rb-note">Pacing reads this client's own plan for the platform, inside the plan's own dates, whatever dates the dashboard shows. With no plan the card says so. Nothing here changes an ad account budget.</p>`
          : `<label>Dimension<select data-prop="dimension">${options(
              Object.entries(f)
                .filter(([, f]) => f.kind === 'dimension')
                .map(([id, f]) => [id, f.label]),
              w.dimension,
            )}</select></label><details open><summary>Metrics (up to five)</summary>${Object.entries(f)
              .filter(([, f]) => f.kind === 'metric')
              .map(
                ([id, f]) =>
                  `<label class="check" title="${esc(f.description)}"><input type="checkbox" data-metric="${esc(id)}" ${w.metrics.includes(id) ? 'checked' : ''}>${esc(f.label)}</label>`,
              )
              .join('')}</details>`
      }<label>Width<select data-prop="width">${options(
        [
          [3, 'Quarter'],
          [4, 'Third'],
          [6, 'Half'],
          [8, 'Two thirds'],
          [12, 'Full width'],
        ].map(([n, l]) => [String(n), l]),
        String(w.width),
      )}</select></label>${
        pacing
          ? ''
          : `<label>Chart height<input type="range" min="180" max="800" step="20" data-prop="height" value="${w.height}"></label><label>Color<input type="color" data-prop="color" value="${esc(w.color)}"></label><label>Sort<select data-prop="sort">${options(
              [
                ['desc', 'Largest first'],
                ['asc', 'Smallest first'],
                ['label', 'Label / date'],
              ],
              w.sort,
            )}</select></label><label>Rows per page<input type="number" min="1" max="100" data-prop="limit" value="${w.limit}"></label>`
      }<label>Annotation<textarea data-prop="note" maxlength="2000">${esc(w.note)}</textarea></label>
${
  pacing
    ? ''
    : `<details><summary>Chart filters (${w.filters.length})</summary><label>Match<select data-prop="filter_mode">${options(
        [
          ['all', 'All filters (AND)'],
          ['any', 'Any filter (OR)'],
        ],
        w.filter_mode,
      )}</select></label>${w.filters.map((f, i) => `<div class="rb-filter">${esc(ruleText(f))} ${button('delete-chart-filter', 'Remove', `data-index="${i}"`)}</div>`).join('')}${button('chart-filter', '＋ Chart filter', 'data-panel-opener aria-haspopup="dialog"')}</details>
<details><summary>Date override</summary><label class="check"><input type="checkbox" data-control="date-override" ${w.date_override ? 'checked' : ''}>Use custom dates</label>${w.date_override ? `<label>From<input type="date" data-date-prop="start" value="${esc(w.date_override.start)}"></label><label>Through<input type="date" data-date-prop="end" value="${esc(w.date_override.end)}"></label>` : '<small>Uses the dates chosen at the top of the page.</small>'}</details>
<details><summary>Calculated metric</summary><small>Arithmetic on aggregate metric IDs. Example: spend / primary_conversions. No scripts or arbitrary SQL.</small><label>Name<input id="rb-calc-label" value="${esc(w.formula?.label || 'Custom metric')}"></label><label>Expression<input id="rb-calc" value="${esc(w.formula?.expression || '')}" placeholder="spend / primary_conversions"></label><label>Format<select id="rb-calc-unit">${options(
        ['number', 'money', 'percent', 'multiple'].map((x) => [x, x]),
        w.formula?.unit || 'number',
      )}</select></label>${button('apply-formula', 'Apply calculation')}${button('remove-formula', 'Remove calculation')}</details>`
}
${
  w.dataset === 'crm_pipeline'
    ? `<label>Stored touch<select data-control="crm-model">${options(
        [
          ['first', 'First touch'],
          ['signup', 'Signup touch'],
          ['last', 'Last touch'],
        ],
        w.parameters.model || 'first',
      )}</select></label><small>Associated touch on or before the stage transition, not causal attribution.</small>`
    : ''
}
${button('ask-delete', 'Delete chart', `data-id="${esc(w.id)}"`)}
</div></aside>`;
    }
    let effectTimer = 0;
    let effectAbort = null;
    function cardTools(w) {
      const id = esc(w.id),
        open = state.more === w.id;
      const tools = `<div class="rb-card-tools" role="toolbar" aria-label="${esc(w.title)} tools"><span class="rb-grip" aria-hidden="true">⠿</span>${button('open-editor', 'Edit', `data-id="${id}" data-tab="data" data-opener="edit"`)}${button('open-editor', 'Edit filters', `data-id="${id}" data-tab="filters" data-opener="filters"`)}${button('open-editor', 'Date', `data-id="${id}" data-tab="filters" data-opener="date"`)}${button('ask-delete', 'Delete', `data-id="${id}"`)}${button('more', 'More', `data-id="${id}" aria-haspopup="menu" aria-expanded="${open}"`)}</div>`;
      const menu = open
        ? `<div class="rb-card-menu" role="menu" data-panel aria-label="More for ${esc(w.title)}">${[
            ['duplicate', 'Duplicate'],
            ['move-section', 'Move to group'],
            ['up', 'Move up'],
            ['down', 'Move down'],
            ['hide', 'Hide'],
            ['x-tpl-ask', 'Save as widget template'],
            ['more', 'Close'],
          ]
            .map(([a, l]) => button(a, l, `role="menuitem" data-id="${id}"`))
            .join('')}</div>`
        : '';
      const ask =
        state.confirmDelete === w.id
          ? `<div class="rb-confirm" role="alertdialog" aria-label="Delete ${esc(w.title)}"><p>Delete this chart? You can undo this until you save the dashboard.</p>${button('confirm-delete', 'Delete chart', `class="btn danger" data-id="${id}"`)}${button('keep-widget', 'Keep it', `data-id="${id}"`)}</div>`
          : '';
      const sectionsHere = [...new Set(activePage().widgets.map((x) => x.section))];
      const move =
        state.moving === w.id
          ? `<div class="rb-move" role="group" aria-label="Move ${esc(w.title)} to a group"><label>Group<select data-move-section>${options(
              sectionsHere.map((x) => [x, x]).concat([['', 'A new group']]),
              w.section,
            )}</select></label><label>New group name<input data-move-name maxlength="80"></label>${button('move-apply', 'Move', `class="btn primary" data-id="${id}"`)}${button('move-cancel', 'Cancel', `data-id="${id}"`)}</div>`
          : '';
      return tools + menu + ask + move + cardNaming(w);
    }
    function okDataset(w) {
      const fresh = w.kind === 'freshness',
        pacing = w.kind === 'budget';
      return (d) =>
        fresh ? d.id === 'ingest_coverage' : d.id !== 'ingest_coverage' && (!pacing || pacingSets.includes(d.id));
    }
    function metricList(w) {
      const fs = cfg.catalog[w.dataset]?.fields || {};
      const q = (state.drawer?.search || '').trim().toLowerCase();
      const items = Object.entries(fs).filter(
        ([id, f]) => f.kind === 'metric' && (!q || `${f.label} ${id} ${f.category || ''}`.toLowerCase().includes(q)),
      );
      return (
        items
          .map(
            ([id, f]) =>
              `<label class="check" title="${esc(f.description)}"><input type="checkbox" data-d="metric" value="${esc(id)}" ${w.metrics.includes(id) ? 'checked' : ''} ${f.waits ? 'disabled' : ''}>${esc(f.label)}</label>`,
          )
          .join('') || '<small>No metric matches that search.</small>'
      );
    }
    function dataPanel(w) {
      const ds = cfg.catalog[w.dataset],
        fs = ds?.fields || {};
      const ok = okDataset(w),
        pacing = w.kind === 'budget';
      const kinds = w.kind === 'freshness' ? ['freshness'] : KINDS.concat(futureKinds[w.kind] ? [w.kind] : []);
      const sets = Object.values(cfg.catalog).filter(ok);
      const sources = [...new Map(sets.map((d) => [d.source, d.source_label || d.source])).entries()];
      const views = sets.filter((d) => d.source === ds?.source);
      const metricNames = w.metrics.map((m) => [m, fs[m]?.label || m]);
      const first = w.sort_by || w.metrics[0];
      return `<label>Widget type<select data-d="kind">${options(
        kinds.map((k) => [k, kindLabel(k)]),
        w.kind,
      )}</select></label>${
        w.kind === 'bar'
          ? `<fieldset class="rb-plot"><legend>Plot type</legend>${PLOTS.map(([v, l]) => `<label class="check"><input type="radio" name="rb-plot" data-d="plot" value="${v}" ${(w.plot || 'clustered') === v ? 'checked' : ''}>${l}</label>`).join('')}</fieldset>`
          : ''
      }<label>Data source<select data-d="source">${options(sources, ds?.source)}</select></label><label>Dataview<select data-d="dataset">${options(
        views.map((d) => [d.id, d.label + (d.status && d.status !== 'available' ? ' · ' + d.status.replace('_', ' ') : '')]),
        w.dataset,
      )}</select></label>${
        pacing
          ? '<p class="rb-note">Pacing reads this client\'s own plan for the platform, inside the plan\'s own dates. Nothing here changes an ad account budget.</p>'
          : `<fieldset class="rb-metrics"><legend>Metrics (up to five)</legend><input type="search" data-d="metric-search" aria-label="Search metrics" placeholder="Search metrics" value="${esc(state.drawer.search)}"><div class="rb-metric-list" data-metric-list>${metricList(w)}</div></fieldset><label>Dimension<select data-d="dimension">${options(
              Object.entries(fs)
                .filter(([, f]) => f.kind === 'dimension')
                .map(([id, f]) => [id, f.label]),
              w.dimension,
            )}</select></label><fieldset class="rb-sorting"><legend>Sorting</legend><label>Order<select data-d="sort">${options(
              [
                ['desc', 'Largest first'],
                ['asc', 'Smallest first'],
                ['label', 'By label or date'],
              ],
              w.sort,
            )}</select></label><label>Sort by<select data-d="sort_by">${options(
              [['', 'First metric']].concat(metricNames),
              w.sort_by || '',
            )}</select></label><label>Then by<select data-d="then_field">${options(
              [
                ['', 'Nothing'],
                ['label', 'Label'],
              ].concat(metricNames.filter(([m]) => m !== first)),
              w.then_by?.field || '',
            )}</select></label>${
              w.then_by
                ? `<label>Then order<select data-d="then_dir">${options(
                    [
                      ['desc', 'Largest first'],
                      ['asc', 'Smallest first'],
                    ],
                    w.then_by.dir,
                  )}</select></label>`
                : ''
            }</fieldset><label>Row limit<input type="number" min="1" max="100" data-d="limit" value="${esc(w.limit)}"></label>${w.kind === 'text' || w.kind === 'freshness' || cfg.catalog[w.dataset]?.source === 'crm' ? '' : customBlock(w)}`
      }`;
    }
    function filtersPanel(w) {
      const fs = cfg.catalog[w.dataset]?.fields || {};
      const join = w.filter_mode === 'any' ? 'or' : 'and';
      const rules = w.filters
        .map(
          (f, i) =>
            `${i ? `<p class="rb-join">${join}</p>` : ''}<div class="rb-rule" role="group" aria-label="Rule ${i + 1}"><label>Field<select data-d="rule-field" data-index="${i}">${options(
              Object.entries(fs).map(([id, x]) => [id, x.label]),
              f.field,
            )}</select></label><label>Operator<select data-d="rule-op" data-index="${i}">${options(OPERATORS, f.op)}</select></label><label>Value<input data-d="rule-value" data-index="${i}" ${NO_VALUE.includes(f.op) ? 'disabled placeholder="No value needed"' : `placeholder="${f.op === 'between' ? '10, 50' : f.op === 'in' || f.op === 'nin' ? 'Brand, *YouTube*, *YT*' : ''}"`} value="${esc(NO_VALUE.includes(f.op) ? '' : Array.isArray(f.value) ? f.value.join(', ') : f.value)}"></label><label class="check"><input type="checkbox" data-d="rule-show" data-index="${i}" ${f.show ? 'checked' : ''}>Viewers can change this on the dashboard</label>${button('rule-remove', 'Remove', `data-index="${i}" aria-label="Remove rule ${i + 1}"`)}</div>`,
        )
        .join('');
      const own = !!w.date_override;
      return `<fieldset class="rb-rules"><legend>Rules</legend>${rules || '<small>No rules. This chart reads every row its dashboard and page filters allow.</small>'}${w.filters.length ? `<p class="rb-note rb-effect" data-rule-effect aria-live="polite">${esc(effectText())}</p><small>Separate list values with commas. Use * for any text in Is, Is not and the lists, for example *YouTube*.</small>` : ''}${button('rule-add', 'Add rule')}</fieldset><fieldset class="rb-dates"><legend>Date range</legend><label class="check"><input type="radio" name="rb-date-mode" data-d="date-mode" value="follow" ${own ? '' : 'checked'}>Follow the dashboard dates</label><label class="check"><input type="radio" name="rb-date-mode" data-d="date-mode" value="own" ${own ? 'checked' : ''}>Use dates of its own</label>${
        own
          ? `<label>From<input type="date" data-d="date-start" value="${esc(w.date_override.start)}"></label><label>Through<input type="date" data-d="date-end" value="${esc(w.date_override.end)}"></label>`
          : `<small>Now ${esc(state.window.start)} to ${esc(state.window.end)}.</small>`
      }</fieldset>`;
    }
    function stylesPanel(w) {
      return `<label>Title<input data-d="title" maxlength="160" value="${esc(w.title)}"></label><label class="check"><input type="checkbox" data-d="show_header" ${w.show_header !== false ? 'checked' : ''}>Show header</label><label class="check"><input type="checkbox" data-d="show_source" ${w.show_source !== false ? 'checked' : ''}>Show source icon</label><fieldset class="rb-swatches"><legend>Color</legend>${colors()
        .map(
          (c, i) =>
            `<label class="rb-swatch"><input type="radio" name="rb-color" data-d="color" value="${esc(c)}" ${String(w.color).toUpperCase() === c.toUpperCase() ? 'checked' : ''}><span style="background:${esc(c)}" aria-hidden="true"></span><span class="rb-sr">${i === 0 && cfg.palette?.length > palettes.length ? 'Brand color ' : 'Color '}${esc(c)}</span></label>`,
        )
        .join('')}</fieldset><label>Number format<select data-d="number_format">${options(FORMATS, w.number_format || 'auto')}</select></label><label>Decimal places<select data-d="decimals">${options(
        [['', 'Automatic']].concat([0, 1, 2, 3, 4].map((n) => [String(n), String(n)])),
        w.decimals === null || w.decimals === undefined ? '' : String(w.decimals),
      )}</select></label><label class="check"><input type="checkbox" data-d="show_change" ${w.show_change !== false ? 'checked' : ''}>Comparison arrows</label>`;
    }
    function drawer() {
      const d = state.drawer,
        w = d.draft;
      const tabs = [
        ['data', 'Data'],
        ['filters', 'Filters'],
        ['styles', 'Styles'],
      ];
      const panel = d.tab === 'filters' ? filtersPanel(w) : d.tab === 'styles' ? stylesPanel(w) : dataPanel(w);
      return `<aside class="rb-drawer" role="dialog" data-panel aria-labelledby="rb-drawer-title"><div class="rb-drawer-head"><h2 id="rb-drawer-title">Edit chart</h2><small>${esc(w.title)}</small></div><div class="rb-drawer-tabs" role="tablist" aria-label="Chart settings">${tabs
        .map(
          ([id, l]) =>
            `<button type="button" role="tab" id="rb-tab-${id}" aria-controls="rb-panel-${id}" aria-selected="${d.tab === id}" tabindex="${d.tab === id ? 0 : -1}" data-action="drawer-tab" data-tab="${id}">${l}</button>`,
        )
        .join('')}</div><div class="rb-drawer-panel" role="tabpanel" id="rb-panel-${d.tab}" aria-labelledby="rb-tab-${d.tab}">${panel}</div>${d.error ? `<p class="rb-drawer-error" role="alert">${esc(d.error)}</p>` : ''}<div class="rb-drawer-foot">${button('drawer-cancel', 'Cancel')}${button('drawer-save', d.busy ? 'Saving…' : 'Save', `class="btn primary" ${d.busy ? 'disabled' : ''}`)}</div></aside>`;
    }
    function redrawDrawer(focus) {
      const el = root.querySelector('.rb-drawer');
      if (!el || !state.drawer) return;
      const tmp = document.createElement('div');
      tmp.innerHTML = drawer();
      el.replaceWith(tmp.firstElementChild);
      if (state.drawer.busy) root.querySelectorAll('.rb-drawer button, .rb-drawer input, .rb-drawer select, .rb-drawer textarea').forEach((x) => { x.disabled = true; });
      if (focus) root.querySelector('.rb-drawer ' + focus)?.focus();
      scheduleEffect();
    }
    function refocus(opener) {
      if (!opener) return;
      const el = [...root.querySelectorAll(`[data-action="${opener.action}"]`)].find(
        (x) => x.dataset.id === opener.id && (!opener.tag || x.dataset.opener === opener.tag),
      );
      el?.focus();
    }
    function openEditor(id, tab, tag) {
      const w = activePage().widgets.find((x) => x.id === id);
      if (!w || !state.editing || !canEdit() || state.drawer?.busy || state.saveBusy) return;
      const draft = Object.assign(
        { plot: 'clustered', sort_by: null, then_by: null, show_header: true, show_source: true, show_change: true,
          number_format: 'auto', decimals: null },
        copy(w),
      );
      if (draft.kind === 'stacked') {
        // The older chart type is stacked bars.
        draft.kind = 'bar';
        if (draft.plot !== 'percent') draft.plot = 'stacked';
      }
      state.drawer = { id, page: activePage().id, draft, tab, opener: { action: 'open-editor', id, tag }, search: '',
        error: '', busy: false };
      state.more = state.confirmDelete = state.moving = null;
      if (state.x153) state.x153.naming = null;
      if (!X().loaded) loadCustom();
      render();
      const target =
        tag === 'date' ? '[data-d="date-mode"]:checked' : '[role="tab"][aria-selected="true"]';
      root.querySelector('.rb-drawer ' + target)?.focus();
      scheduleEffect();
    }
    function closeEditor() {
      // A request already sent cannot be cancelled by closing its UI.
      if (state.drawer?.busy) return;
      const opener = state.drawer?.opener;
      clearTimeout(effectTimer);
      effectAbort?.abort();
      state.drawer = null;
      render();
      if (hosted) hosted.close?.();
      else refocus(opener);
    }
    function tidySort(w) {
      if (w.sort_by && !w.metrics.includes(w.sort_by)) w.sort_by = null;
      const first = w.sort_by || w.metrics[0];
      if (w.then_by && (w.then_by.field === first || (w.then_by.field !== 'label' && !w.metrics.includes(w.then_by.field))))
        w.then_by = null;
    }
    function setDataset(w, id) {
      const fs = cfg.catalog[id]?.fields;
      if (!fs) return;
      w.dataset = id;
      w.dimension = fs.date ? 'date' : Object.keys(fs).find((k) => fs[k].kind === 'dimension');
      w.metrics = [Object.keys(fs).find((k) => fs[k].kind === 'metric' && !fs[k].waits) || Object.keys(fs).find((k) => fs[k].kind === 'metric')];
      if (w.kind === 'creative' || (w.kind === 'budget' && !pacingSets.includes(id))) w.kind = 'table';
      w.filters = [];
      w.formula = null;
      w.parameters = {};
      w.sort_by = null;
      w.then_by = null;
    }
    function drawerChange(el, typing = false) {
      if (state.drawer?.busy) return;
      const d = state.drawer,
        w = d.draft,
        key = el.dataset.d,
        i = Number(el.dataset.index);
      d.error = '';
      switch (key) {
        case 'metric-search':
          d.search = el.value;
          root.querySelector('.rb-drawer [data-metric-list]').innerHTML = metricList(w);
          return;
        case 'title':
          w.title = el.value;
          return;
        case 'rule-value':
          w.filters[i].value = el.value;
          scheduleEffect();
          return;
      }
      if (typing) return;
      switch (key) {
        case 'kind':
          w.kind = el.value;
          if (w.kind !== 'bar') w.plot = 'clustered';
          if (w.kind === 'globe') globeReady(w);
          if (w.kind === 'creative') {
            if (w.dataset === 'meta_video_retention') w.metrics = ['hook_rate', 'hold_rate'];
            else {
              w.dataset = 'meta_ads';
              w.metrics = ['spend', 'primary_conversions', 'ctr'];
            }
            w.dimension = 'ad_name';
            w.filters = [];
            w.formula = null;
          }
          if (w.kind === 'budget' && !pacingSets.includes(w.dataset)) {
            setDataset(w, pacingSets.find((k) => cfg.catalog[k]?.status === 'available') || pacingSets.find((k) => cfg.catalog[k]) || w.dataset);
            w.kind = 'budget';
          }
          if (w.kind === 'budget') {
            const f = cfg.catalog[w.dataset].fields;
            w.metrics = [f.spend ? 'spend' : f.cost ? 'cost' : Object.keys(f).find((k) => f[k].kind === 'metric')];
            w.date_override = null;
            w.width = Math.max(w.width, 6);
          }
          tidySort(w);
          break;
        case 'plot':
          w.plot = el.value;
          break;
        case 'source': {
          const first = Object.values(cfg.catalog).find((x) => x.source === el.value && okDataset(w)(x));
          if (first) setDataset(w, first.id);
          break;
        }
        case 'dataset':
          setDataset(w, el.value);
          break;
        case 'metric':
          if (el.checked && w.metrics.length >= 5) {
            d.error = 'A chart takes up to five metrics.';
          } else if (!el.checked && w.metrics.length === 1) {
            d.error = 'A chart needs at least one metric.';
          } else {
            w.metrics = el.checked ? [...w.metrics, el.value] : w.metrics.filter((m) => m !== el.value);
            tidySort(w);
          }
          break;
        case 'dimension':
          w.dimension = el.value;
          break;
        case 'sort':
          w.sort = el.value;
          break;
        case 'sort_by':
          w.sort_by = el.value || null;
          tidySort(w);
          break;
        case 'then_field':
          w.then_by = el.value ? { field: el.value, dir: w.then_by?.dir || 'desc' } : null;
          break;
        case 'then_dir':
          if (w.then_by) w.then_by.dir = el.value;
          break;
        case 'limit':
          w.limit = Number(el.value);
          break;
        case 'rule-field':
          w.filters[i].field = el.value;
          break;
        case 'rule-op':
          w.filters[i].op = el.value;
          break;
        case 'rule-show':
          if (el.checked) w.filters[i].show = true;
          else delete w.filters[i].show;
          break;
        case 'date-mode':
          w.date_override = el.value === 'own' ? w.date_override || copy(state.window) : null;
          break;
        case 'date-start':
          w.date_override.start = el.value;
          break;
        case 'date-end':
          w.date_override.end = el.value;
          break;
        case 'show_header':
        case 'show_source':
        case 'show_change':
          w[key] = el.checked;
          break;
        case 'color':
          w.color = el.value;
          break;
        case 'number_format':
          w.number_format = el.value;
          break;
        case 'decimals':
          w.decimals = el.value === '' ? null : Number(el.value);
          break;
        default:
          return;
      }
      const sel =
        el.type === 'radio' || el.type === 'checkbox'
          ? `[data-d="${key}"][value="${cssq(el.value)}"]`
          : `[data-d="${key}"]${el.dataset.index !== undefined ? `[data-index="${el.dataset.index}"]` : ''}`;
      redrawDrawer(sel);
    }
    // Round 307 (TapClicks parity P4): while rules are edited, the drawer
    // counts the chart rows they keep and remove for the dates shown. One
    // read at a time, after typing pauses; nothing is saved.
    function effectText() {
      const e = state.drawer?.effect;
      if (!client) return 'Choose a client to see how many rows these rules keep.';
      if (!e || e.state === 'loading') return 'Counting the rows these rules keep…';
      if (e.state === 'incomplete') return e.message;
      if (e.state === 'na') return 'This source applies the rules before the rows reach the chart, so there is no row count here.';
      if (e.state === 'error') return 'The row count is not available just now.';
      const n = (x) => `${x.toLocaleString()} row${x === 1 ? '' : 's'}`;
      return `Keeps ${n(e.kept)}, removes ${n(e.removed)}, for the dates shown.`;
    }
    function paintEffect() {
      const el = root.querySelector('.rb-drawer [data-rule-effect]');
      if (el) el.textContent = effectText();
    }
    function scheduleEffect() {
      const d = state.drawer;
      if (!d || d.tab !== 'filters' || !client || !d.draft.filters.length) return;
      let w;
      try {
        w = finished(d.draft);
      } catch (err) {
        clearTimeout(effectTimer);
        d.effectKey = '';
        d.effect = { state: 'incomplete', message: err.message };
        paintEffect();
        return;
      }
      const body = payload({ widget: w, window: state.window, filters: scoped() });
      if (body === d.effectKey) return paintEffect();
      d.effectKey = body;
      d.effect = { state: 'loading' };
      paintEffect();
      clearTimeout(effectTimer);
      effectTimer = setTimeout(async () => {
        effectAbort?.abort();
        const ctl = (effectAbort = new AbortController());
        let next;
        try {
          const r = await fetch(address('/query'), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Report-Token': cfg.token },
            body,
            signal: ctl.signal,
            credentials: 'same-origin',
            cache: 'no-store',
          });
          const data = await r.json();
          next = data.rule_effect
            ? { state: 'ok', kept: Number(data.rule_effect.kept) || 0, removed: Number(data.rule_effect.removed) || 0 }
            : r.ok && (data.status === 'ok' || data.status === 'empty')
              ? { state: 'na' }
              : { state: 'error' };
        } catch (err) {
          if (err.name === 'AbortError') return;
          next = { state: 'error' };
        }
        if (state.drawer !== d || d.effectKey !== body) return;
        // A failed count is asked again on the next change or redraw.
        if (next.state === 'error') d.effectKey = '';
        d.effect = next;
        paintEffect();
      }, 450);
    }
    function finished(draft) {
      // What Save sends: the copy, its rules made whole. Missing values are
      // said here rather than sent.
      const w = copy(draft);
      w.filters = w.filters.map((f) => ({ field: f.field, op: f.op, value: ruleValue(f.op, f.value), ...(f.show ? { show: true } : {}) }));
      if (w.date_override && (!w.date_override.start || !w.date_override.end || w.date_override.start > w.date_override.end))
        throw new Error('Choose a start date on or before the end date.');
      if (!String(w.title).trim()) throw new Error('Give the chart a title.');
      return w;
    }
    async function saveEditor() {
      const d = state.drawer;
      if (!d || d.busy || !canEdit() || state.saveBusy) return;
      let w;
      try {
        w = finished(d.draft);
      } catch (e) {
        d.error = e.message;
        redrawDrawer('[data-action="drawer-save"]');
        return;
      }
      d.busy = true;
      redrawDrawer();
      if (hosted) {
        try {
          const kept = (await hosted.save(copy(w))) || w;
          const page = activePage(),
            at = page.widgets.findIndex((x) => x.id === w.id);
          if (at < 0) page.widgets.push(copy(kept));
          else page.widgets[at] = copy(kept);
          d.busy = false;
          if (state.drawer === d) closeEditor();
        } catch (e) {
          if (state.drawer !== d) return;
          d.busy = false;
          d.error = e.message;
          redrawDrawer('[data-action="drawer-save"]');
        }
        return;
      }
      try {
        const r = await api('/widget', 'PUT', { revision: state.revision, page: d.page, widget: w });
        cacheSaved(r);
        state.revision = r.revision;
        state.history = r.history || [];
        const page = state.definition.pages.find((x) => x.id === d.page);
        if (page) {
          const at = page.widgets.findIndex((x) => x.id === r.widget.id);
          if (at < 0) page.widgets.push(copy(r.widget));
          else page.widgets[at] = copy(r.widget);
        }
        toast('Chart saved. Every client sees it.');
        d.busy = false;
        if (state.drawer === d) closeEditor();
        queryOne(r.widget.id);
      } catch (e) {
        if (state.drawer !== d) return;
        d.busy = false;
        d.error = e.message;
        redrawDrawer('[data-action="drawer-save"]');
      }
    }
    function moveTab(current, step) {
      const order = ['data', 'filters', 'styles'];
      const i = order.indexOf(current);
      const next = step === 'first' ? 0 : step === 'last' ? 2 : (i + step + 3) % 3;
      state.drawer.tab = order[next];
      redrawDrawer(`[role="tab"][data-tab="${order[next]}"]`);
    }
    // ---------------------------------------------------------------- Round 153b: custom metrics, dimensions, widget templates
    // The editor drawer's Data tab offers the agency's custom metrics and
    // custom dimensions for the card's dataset, and makes, edits or deletes
    // them (delete asks first). The server checks every formula before it
    // is kept. "Save as widget template" in More keeps a card for the agency;
    // the widget library (from the page tools or the field library) adds an
    // editable copy with a fresh id. Every panel here is a data-panel.
    const X = () => (state.x153 ||= { metrics: [], dimensions: [], loaded: false, error: '', lib: null, naming: null });
    const UNITS153 = [['number', 'Number'], ['money', 'Money'], ['percent', 'Percent']];
    const RULE_OPS153 = [['contains', 'Contains'], ['eq', 'Equals'], ['starts', 'Starts with'], ['ends', 'Ends with']];
    async function loadCustom() {
      const x = X();
      try {
        const r = await api('/custom');
        x.metrics = r.metrics || [];
        x.dimensions = r.dimensions || [];
        x.error = '';
      } catch (err) {
        x.error = err.message;
      }
      x.loaded = true;
      if (state.drawer && state.drawer.tab === 'data') redrawDrawer();
    }
    function customBlock(w) {
      const x = X(),
        d = state.drawer,
        f = d.cm,
        fs = cfg.catalog[w.dataset]?.fields || {};
      if (!x.loaded) return '<fieldset class="rb-custom"><legend>Custom metrics and dimensions</legend><small>Loading your agency\'s custom metrics…</small></fieldset>';
      const mine = x.metrics.filter((m) => m.dataset === w.dataset),
        dims = x.dimensions.filter((m) => m.dataset === w.dataset);
      const pm = w.parameters?.custom_metric || '',
        pd = w.parameters?.custom_dimension || '';
      let form = '';
      if (f && f.kind === 'metric') {
        form = `<div class="rb-custom-form" role="group" aria-label="${f.id ? 'Edit' : 'New'} custom metric"><label>Name<input data-x="cm-name" maxlength="80" value="${esc(f.name)}"></label><label>Formula<input data-x="cm-expression" maxlength="240" value="${esc(f.expression)}" placeholder="spend / purchases" aria-describedby="rb-cm-help"></label><small id="rb-cm-help">Use the field names below with + - * / and parentheses. A zero divisor shows no value.</small><label>Format<select data-x="cm-unit">${options(UNITS153, f.unit)}</select></label><details data-x-fields ${f.error || f.fieldsOpen ? 'open' : ''}><summary>Field names</summary><p class="rb-custom-fields">${Object.entries(fs).filter(([, v]) => v.kind === 'metric').map(([id, v]) => `<code title="${esc(v.label)}">${esc(id)}</code>`).join(' ')}</p></details>${f.error ? `<p class="rb-drawer-error" role="alert">${esc(f.error)}</p>` : ''}${button('x-cm-save', f.busy ? 'Saving…' : 'Save custom metric', `class="btn primary" ${f.busy ? 'disabled' : ''}`)}${button('x-cm-cancel', 'Cancel')}<small>Saved for your agency. Any dashboard can use it on this data source.</small></div>`;
      } else if (f && f.kind === 'dimension') {
        const rules = f.rules
          .map((r, i) => `<div class="rb-rule" role="group" aria-label="Rule ${i + 1}"><label>When<select data-x="cd-op" data-index="${i}">${options(RULE_OPS153, r.op)}</select></label><label>Value<input data-x="cd-value" data-index="${i}" maxlength="100" value="${esc(r.value)}"></label><label>Label<input data-x="cd-label" data-index="${i}" maxlength="80" value="${esc(r.label)}"></label>${button('x-cd-rule-remove', 'Remove', `data-index="${i}" aria-label="Remove rule ${i + 1}" ${f.rules.length < 2 ? 'disabled' : ''}`)}</div>`)
          .join('');
        form = `<div class="rb-custom-form" role="group" aria-label="${f.id ? 'Edit' : 'New'} custom dimension"><label>Name<input data-x="cd-name" maxlength="80" value="${esc(f.name)}"></label><label>Groups<select data-x="cd-field">${options(Object.entries(fs).filter(([id, v]) => v.kind === 'dimension' && id !== 'date').map(([id, v]) => [id, v.label]), f.field)}</select></label><fieldset><legend>Rules, first match wins</legend>${rules}${button('x-cd-rule-add', 'Add rule', f.rules.length >= 20 ? 'disabled' : '')}</fieldset><label>Everything else<input data-x="cd-fallback" maxlength="80" value="${esc(f.fallback)}"></label>${f.error ? `<p class="rb-drawer-error" role="alert">${esc(f.error)}</p>` : ''}${button('x-cd-save', f.busy ? 'Saving…' : 'Save custom dimension', `class="btn primary" ${f.busy ? 'disabled' : ''}`)}${button('x-cm-cancel', 'Cancel')}</div>`;
      }
      const ask = d.cmDelete
        ? `<div class="rb-confirm" role="group" aria-label="Delete ${esc(d.cmDelete.name)}?"><p>Delete the custom ${d.cmDelete.kind} ${esc(d.cmDelete.name)} for your agency? Cards that use it keep their last copy.</p>${button('x-cm-delete', 'Delete', 'class="btn danger"')}${button('x-cm-keep', 'Keep')}</div>`
        : '';
      const chosen = mine.find((m) => m.id === pm),
        dchosen = dims.find((m) => m.id === pd);
      return `<fieldset class="rb-custom"><legend>Custom metrics and dimensions</legend>${x.error ? `<p class="rb-drawer-error" role="alert">${esc(x.error)}</p>` : ''}<label>Custom metric<select data-x="cm-pick"><option value="">None</option>${mine.map((m) => `<option value="${esc(m.id)}" ${m.id === pm ? 'selected' : ''}>${esc(m.name)}</option>`).join('')}</select></label>${chosen ? `<small>${esc(chosen.expression)} · ${esc(chosen.unit)}</small>` : ''}<div class="rb-custom-tools">${button('x-cm-new', 'New custom metric', f ? 'disabled' : '')}${chosen ? button('x-cm-edit', 'Edit', `data-id="${esc(chosen.id)}"`) + button('x-cm-ask', 'Delete', `data-id="${esc(chosen.id)}" data-kind="metric"`) : ''}</div><label>Custom dimension<select data-x="cd-pick"><option value="">None</option>${dims.map((m) => `<option value="${esc(m.id)}" ${m.id === pd ? 'selected' : ''}>${esc(m.name)}</option>`).join('')}</select></label><div class="rb-custom-tools">${button('x-cd-new', 'New custom dimension', f ? 'disabled' : '')}${dchosen ? button('x-cd-edit', 'Edit', `data-id="${esc(dchosen.id)}"`) + button('x-cm-ask', 'Delete', `data-id="${esc(dchosen.id)}" data-kind="dimension"`) : ''}</div>${ask}${form}</fieldset>`;
    }
    function pickMetric(w, id) {
      const m = X().metrics.find((x) => x.id === id);
      w.parameters = { ...(w.parameters || {}) };
      if (m) {
        // QA-153B-1: a title still at its default follows the metric's name.
        const was = X().metrics.find((x) => x.id === w.parameters.custom_metric);
        const defaults = ['', 'New chart', 'Untitled', w.formula?.label, was?.name,
          cfg.catalog[w.dataset]?.fields[w.metrics[0]]?.label].filter((t) => t !== undefined);
        if (defaults.includes(String(w.title || '').trim())) w.title = m.name;
        w.parameters.custom_metric = m.id;
        w.formula = { expression: m.expression, label: m.name, unit: m.unit };
      } else {
        if (w.parameters.custom_metric) w.formula = null;
        delete w.parameters.custom_metric;
      }
    }
    function pickDimension(w, id) {
      const m = X().dimensions.find((x) => x.id === id);
      w.parameters = { ...(w.parameters || {}) };
      if (m) {
        w.parameters.custom_dimension = m.id;
        w.dimension = m.field;
        if (w.kind === 'scorecard') w.kind = 'table';
      } else delete w.parameters.custom_dimension;
    }
    async function saveCustom() {
      const d = state.drawer,
        f = d?.cm;
      if (!f || f.busy) return;
      const w = d.draft;
      const body =
        f.kind === 'metric'
          ? { kind: 'metric', id: f.id, name: f.name, dataset: w.dataset, expression: f.expression, unit: f.unit }
          : { kind: 'dimension', id: f.id, name: f.name, dataset: w.dataset, field: f.field, rules: f.rules, fallback: f.fallback };
      f.busy = true;
      f.error = '';
      redrawDrawer();
      try {
        const r = await api('/custom/save', 'POST', body);
        if (state.drawer !== d) return;
        const x = X(),
          list = f.kind === 'metric' ? x.metrics : x.dimensions,
          at = list.findIndex((m) => m.id === r.id);
        const kept = { ...r, dataset: w.dataset };
        if (at < 0) list.push(kept);
        else list[at] = kept;
        d.cm = null;
        if (f.kind === 'metric') pickMetric(w, r.id);
        else pickDimension(w, r.id);
        toast(`Saved the custom ${f.kind} ${r.name} for your agency. Save the chart to use it here.`);
        redrawDrawer(`[data-x="${f.kind === 'metric' ? 'cm' : 'cd'}-pick"]`);
      } catch (err) {
        if (state.drawer !== d) return;
        f.busy = false;
        f.error = err.message;
        // QA-153B-1: focus goes to the formula the refusal is about.
        if (f.kind === 'metric') f.fieldsOpen = true;
        redrawDrawer(`[data-x="${f.kind === 'metric' ? 'cm-expression' : 'cd-name'}"]`);
      }
    }
    function cardNaming(w) {
      const n = X().naming;
      if (!n || n.id !== w.id) return '';
      return `<div class="rb-move rb-naming" role="group" aria-label="Save as widget template" data-x-naming><label>Template name<input data-x="tpl-name" maxlength="80" required value="${esc(n.name)}"></label>${button('x-tpl-save', n.busy ? 'Saving…' : 'Save template', `class="btn primary" data-id="${esc(w.id)}" ${n.busy ? 'disabled' : ''}`)}${button('x-tpl-cancel', 'Cancel', `data-id="${esc(w.id)}"`)}<small>Saved for your agency. Your team can add a copy from the widget library.</small>${n.error ? `<p class="rb-drawer-error" role="alert">${esc(n.error)}</p>` : ''}</div>`;
    }
    function widgetLibrary() {
      const k = X().lib,
        r = k.result;
      const opts = (list, value, all) =>
        `<option value="">${all}</option>` +
        list.map((x) => { const [v, l] = typeof x === 'string' ? [x, x] : [x.id, x.label]; return `<option value="${esc(v)}" ${v === value ? 'selected' : ''}>${esc(l)}</option>`; }).join('');
      const full = activePage().widgets.length >= 30;
      const cards = r
        ? r.items.map((it) => `<article class="rb-picker-card" data-template="${esc(it.id)}"><div class="rb-picker-thumb">${it.preview}</div><div class="rb-picker-body"><h3>${esc(it.name)}</h3><p class="rb-picker-meta"><span class="rb-srcs">${srcIcons([it.source])}</span><span>Used ${esc(it.used)} time${it.used === 1 ? '' : 's'}</span></p><p class="rb-picker-from">${esc(it.type)} · ${esc(it.dataset)}</p>${k.ask === it.id ? `<div class="rb-confirm" role="group" aria-label="Delete ${esc(it.name)}?"><p>Delete the template ${esc(it.name)} for your agency? Dashboards that added it keep their copies.</p>${button('x-lib-delete', 'Delete template', `class="btn danger" data-id="${esc(it.id)}" ${k.busy ? 'disabled' : ''}`)}${button('x-lib-keep', 'Keep', `data-id="${esc(it.id)}"`)}</div>` : `${button('x-lib-add', 'Add', `class="btn" data-id="${esc(it.id)}" aria-label="Add ${esc(it.name)}" ${k.busy || full ? 'disabled' : ''}`)}${button('x-lib-ask', 'Delete', `data-id="${esc(it.id)}" aria-label="Delete ${esc(it.name)}"`)}`}</div></article>`).join('')
        : '';
      const count = !r ? (k.error ? '' : 'Loading the widget library…') : r.total ? `${r.total} template${r.total === 1 ? '' : 's'}${r.pages > 1 ? ` · page ${r.page} of ${r.pages}` : ''}` : (k.q || k.source || k.type ? 'No templates match. Clear the search or the filters.' : 'No widget templates yet. Use More, then Save as widget template, on any card.');
      return `<div class="rb-picker-scrim" data-picker-scrim></div><section class="rb-picker rb-wlib" id="rb-widget-library" role="dialog" aria-modal="true" aria-labelledby="rb-wlib-title" data-panel><div class="rb-picker-head"><h2 id="rb-wlib-title">Widget library</h2><button type="button" class="rb-picker-close" data-panel-close aria-label="Close"><span aria-hidden="true">×</span> Close</button></div><div class="rb-picker-tools"><input type="search" data-x="lib-q" aria-label="Search widget templates" placeholder="Search templates" maxlength="80" value="${esc(k.q)}"><select data-x="lib-source" aria-label="Source">${opts(r?.sources || [], k.source, 'All sources')}</select><select data-x="lib-type" aria-label="Type">${opts(r?.types || [], k.type, 'All types')}</select></div><p class="rb-picker-count" role="status" aria-live="polite">${esc(count)}${full ? ' · This section has 30 charts, the most it holds.' : ''}</p>${k.error ? `<p class="rb-drawer-error" role="alert">${esc(k.error)}</p>` : ''}<div class="rb-picker-grid">${cards}</div>${r && r.pages > 1 ? `<nav class="rb-picker-pages" aria-label="Library pages">${button('x-lib-prev', '← Previous', r.page <= 1 ? 'disabled' : '')}<span>Page ${esc(r.page)} of ${esc(r.pages)}</span>${button('x-lib-next', 'Next →', r.page >= r.pages ? 'disabled' : '')}</nav>` : ''}</section>`;
    }
    function redrawLib(focus) {
      const el = root.querySelector('.rb-wlib');
      if (!el || !X().lib) return;
      const active = document.activeElement,
        sel = active && el.contains(active) && active.dataset.x ? `[data-x="${active.dataset.x}"]` : '';
      const tmp = document.createElement('div');
      tmp.innerHTML = widgetLibrary();
      el.replaceWith(tmp.querySelector('.rb-wlib'));
      const back = root.querySelector('.rb-wlib ' + (focus || sel || '.rb-picker-close'));
      if (focus || sel) back?.focus();
    }
    async function loadTemplates(focus) {
      const k = X().lib;
      if (!k) return;
      const epoch = ++k.epoch;
      const qs = new URLSearchParams({ q: k.q, source: k.source, type: k.type, page: String(k.page) });
      try {
        const r = await api('/widgets/library?' + qs.toString());
        if (X().lib !== k || epoch !== k.epoch) return;
        k.result = r;
        k.page = r.page;
        k.error = '';
      } catch (err) {
        if (X().lib !== k || epoch !== k.epoch) return;
        k.error = err.message;
      }
      redrawLib(focus);
    }
    function openLib(opener) {
      state.picker = null;
      state.drawer = null;
      X().lib = { q: '', source: '', type: '', page: 1, result: null, error: '', busy: false, epoch: 0, opener };
      render();
      root.querySelector('.rb-wlib [data-x="lib-q"]')?.focus();
      loadTemplates();
    }
    function closeLib() {
      const k = X().lib;
      if (!k) return;
      X().lib = null;
      render();
      root.querySelector(`[data-action="x-open-lib"][data-opener="${k.opener}"]`)?.focus();
    }
    // TR-153B-1: Remove calculation, or a typed calculation, leaves the
    // agency's custom metric; TR-153B-2: a new Group by leaves the custom
    // dimension. These run before the editor's own handlers.
    root.addEventListener('click', (e) => {
      const b = e.target.closest('[data-action="apply-formula"], [data-action="remove-formula"]');
      if (!b) return;
      const w = activePage().widgets.find((y) => y.id === b.dataset.id) || selected();
      state.dropRef = w?.parameters?.custom_metric ? () => unlink(w, 'custom_metric') : null;
      // A mark the click did not use (nothing was touched) never outlives it.
      setTimeout(() => (state.dropRef = null));
    }, true);
    root.addEventListener('change', (e) => {
      const el = e.target;
      const w = el.matches?.('.rb-drawer [data-d="dimension"]') ? state.drawer?.draft : el.matches?.('[data-prop="dimension"]') ? selected() : null;
      if (!w?.parameters?.custom_dimension || el.value === w.dimension) return;
      // The inspector's change goes through touch(), so the link drops after
      // the undo copy; the drawer's draft is not on the page until Apply.
      if (w === state.drawer?.draft) unlink(w, 'custom_dimension');
      else {
        state.dropRef = () => unlink(w, 'custom_dimension');
        setTimeout(() => (state.dropRef = null));
      }
    }, true);
    function unlink(w, key) {
      if (!w.parameters?.[key]) return;
      w.parameters = { ...w.parameters };
      delete w.parameters[key];
    }
    root.addEventListener('toggle', (e) => {
      if (e.target.matches?.('[data-x-fields]') && state.drawer?.cm) state.drawer.cm.fieldsOpen = e.target.open;
    }, true);
    root.addEventListener('sept:panel-close', (e) => {
      if (!e.target.closest('.rb-wlib')) return;
      e.stopPropagation();
      closeLib();
    }, true);
    root.addEventListener('click', async (e) => {
      const b = e.target.closest('[data-action^="x-"]');
      if (!b) return;
      e.stopPropagation();
      if (b.disabled) return;
      const a = b.dataset.action,
        x = X(),
        d = state.drawer;
      switch (a) {
        case 'x-open-lib':
          openLib(b.dataset.opener || 'page');
          break;
        case 'x-lib-prev':
        case 'x-lib-next':
          if (x.lib) {
            x.lib.page += a === 'x-lib-next' ? 1 : -1;
            await loadTemplates('.rb-picker-pages [data-action="' + a + '"]:not([disabled])');
          }
          break;
        case 'x-lib-ask':
        case 'x-lib-keep':
          if (x.lib) {
            x.lib.ask = a === 'x-lib-ask' ? b.dataset.id : null;
            redrawLib(a === 'x-lib-ask' ? '[data-action="x-lib-keep"]' : `[data-action="x-lib-ask"][data-id="${cssq(b.dataset.id)}"]`);
          }
          break;
        case 'x-lib-delete': {
          const k = x.lib;
          if (!k || k.busy) break;
          k.busy = true;
          redrawLib();
          try {
            await api('/widgets/delete', 'POST', { id: b.dataset.id });
            if (x.lib !== k) break;
            k.busy = false;
            k.ask = null;
            toast('Template deleted. Dashboards that added it keep their copies.');
            await loadTemplates('[data-x="lib-q"]');
          } catch (err) {
            if (x.lib !== k) break;
            k.busy = false;
            k.error = err.message;
            redrawLib();
          }
          break;
        }
        case 'x-lib-add': {
          const k = x.lib;
          if (!k || k.busy || activePage().widgets.length >= 30) break;
          k.busy = true;
          redrawLib();
          try {
            const r = await api('/widgets/use', 'POST', { id: b.dataset.id });
            if (x.lib !== k) break;
            x.lib = null;
            touch(() => {
              activePage().widgets.push(r.widget);
              state.selected = r.widget.id;
            });
            toast(`${r.name} added as an editable copy. Save changes to keep it.`);
            root.querySelector(`[data-action="open-editor"][data-id="${cssq(r.widget.id)}"]`)?.focus();
          } catch (err) {
            if (x.lib !== k) break;
            k.busy = false;
            k.error = err.message;
            redrawLib();
          }
          break;
        }
        case 'x-tpl-ask': {
          const w = activePage().widgets.find((y) => y.id === b.dataset.id);
          if (!w) break;
          state.more = state.confirmDelete = state.moving = null;
          x.naming = { id: w.id, name: w.title, busy: false, error: '' };
          render();
          root.querySelector('[data-x="tpl-name"]')?.focus();
          break;
        }
        case 'x-tpl-cancel':
          x.naming = null;
          render();
          refocus({ action: 'more', id: b.dataset.id });
          break;
        case 'x-tpl-save': {
          const n = x.naming,
            w = activePage().widgets.find((y) => y.id === b.dataset.id);
          if (!n || n.busy || !w) break;
          n.name = (root.querySelector('[data-x="tpl-name"]')?.value || '').trim().slice(0, 80);
          if (!n.name) {
            n.error = 'Name the template.';
            render();
            root.querySelector('[data-x="tpl-name"]')?.focus();
            break;
          }
          n.busy = true;
          n.error = '';
          render();
          try {
            const r = await api('/widgets/save', 'POST', { name: n.name, widget: copy(w) });
            x.naming = null;
            render();
            toast(`Saved ${r.name} as a widget template. It is in the widget library for your agency.`);
            refocus({ action: 'more', id: w.id });
          } catch (err) {
            if (x.naming !== n) break;
            n.busy = false;
            n.error = err.message;
            render();
            root.querySelector('[data-x="tpl-name"]')?.focus();
          }
          break;
        }
        case 'x-cm-new':
          if (d) {
            d.cm = { kind: 'metric', id: '', name: '', expression: '', unit: 'number', busy: false, error: '' };
            d.cmDelete = null;
            redrawDrawer('[data-x="cm-name"]');
          }
          break;
        case 'x-cm-edit': {
          const m = x.metrics.find((y) => y.id === b.dataset.id);
          if (d && m) {
            d.cm = { kind: 'metric', id: m.id, name: m.name, expression: m.expression, unit: m.unit, busy: false, error: '' };
            redrawDrawer('[data-x="cm-name"]');
          }
          break;
        }
        case 'x-cd-new':
        case 'x-cd-edit': {
          if (!d) break;
          const m = x.dimensions.find((y) => y.id === b.dataset.id);
          const fs = cfg.catalog[d.draft.dataset]?.fields || {};
          const first = d.draft.dimension !== 'date' && fs[d.draft.dimension] ? d.draft.dimension : Object.keys(fs).find((k) => fs[k].kind === 'dimension' && k !== 'date') || '';
          d.cm = m
            ? { kind: 'dimension', id: m.id, name: m.name, field: m.field, rules: copy(m.rules), fallback: m.fallback, busy: false, error: '' }
            : { kind: 'dimension', id: '', name: '', field: first, rules: [{ op: 'contains', value: '', label: '' }], fallback: 'Other', busy: false, error: '' };
          d.cmDelete = null;
          redrawDrawer('[data-x="cd-name"]');
          break;
        }
        case 'x-cd-rule-add':
          if (d?.cm?.rules && d.cm.rules.length < 20) {
            d.cm.rules.push({ op: 'contains', value: '', label: '' });
            redrawDrawer(`[data-x="cd-value"][data-index="${d.cm.rules.length - 1}"]`);
          }
          break;
        case 'x-cd-rule-remove':
          if (d?.cm?.rules && d.cm.rules.length > 1) {
            d.cm.rules.splice(Number(b.dataset.index), 1);
            redrawDrawer('[data-action="x-cd-rule-add"]');
          }
          break;
        case 'x-cm-cancel':
          if (d) {
            const kind = d.cm?.kind;
            d.cm = null;
            redrawDrawer(`[data-action="${kind === 'dimension' ? 'x-cd-new' : 'x-cm-new'}"]`);
          }
          break;
        case 'x-cm-save':
        case 'x-cd-save':
          await saveCustom();
          break;
        case 'x-cm-ask': {
          const list = b.dataset.kind === 'metric' ? x.metrics : x.dimensions,
            m = list.find((y) => y.id === b.dataset.id);
          if (d && m) {
            d.cmDelete = { kind: b.dataset.kind, id: m.id, name: m.name };
            d.cm = null;
            redrawDrawer('[data-action="x-cm-keep"]');
          }
          break;
        }
        case 'x-cm-keep':
          if (d) {
            d.cmDelete = null;
            redrawDrawer('[data-x="cm-pick"]');
          }
          break;
        case 'x-cm-delete': {
          const del = d?.cmDelete;
          if (!del) break;
          try {
            await api('/custom/delete', 'POST', { kind: del.kind, id: del.id });
            if (del.kind === 'metric') x.metrics = x.metrics.filter((y) => y.id !== del.id);
            else x.dimensions = x.dimensions.filter((y) => y.id !== del.id);
            toast(`Deleted the custom ${del.kind} ${del.name}.`);
          } catch (err) {
            toast(err.message, true);
          }
          if (state.drawer !== d) break;
          d.cmDelete = null;
          redrawDrawer('[data-x="cm-pick"]');
          break;
        }
      }
    }, true);
    function customInput(el, isChange) {
      const k = el.dataset.x,
        x = X(),
        d = state.drawer,
        f = d?.cm,
        i = Number(el.dataset.index);
      if (k.startsWith('lib-') && x.lib) {
        if (k === 'lib-q' && isChange) return;
        if (k !== 'lib-q' && !isChange) return;
        x.lib[k.slice(4)] = el.value;
        x.lib.page = 1;
        clearTimeout(x.timer);
        if (k === 'lib-q') x.timer = setTimeout(() => loadTemplates(), 180);
        else loadTemplates();
        return;
      }
      if (k === 'tpl-name' && x.naming) x.naming.name = el.value;
      if (!d) return;
      if (k === 'cm-pick' && isChange) {
        pickMetric(d.draft, el.value);
        redrawDrawer('[data-x="cm-pick"]');
      } else if (k === 'cd-pick' && isChange) {
        pickDimension(d.draft, el.value);
        redrawDrawer('[data-x="cd-pick"]');
      } else if (f) {
        if (k === 'cm-name' || k === 'cd-name') f.name = el.value;
        else if (k === 'cm-expression') f.expression = el.value;
        else if (k === 'cm-unit') f.unit = el.value;
        else if (k === 'cd-field') f.field = el.value;
        else if (k === 'cd-fallback') f.fallback = el.value;
        else if (k === 'cd-op') f.rules[i].op = el.value;
        else if (k === 'cd-value') f.rules[i].value = el.value;
        else if (k === 'cd-label') f.rules[i].label = el.value;
      }
    }
    root.addEventListener('input', (e) => {
      if (!e.target.dataset?.x) return;
      e.stopPropagation();
      customInput(e.target, false);
    }, true);
    root.addEventListener('change', (e) => {
      if (!e.target.dataset?.x) return;
      e.stopPropagation();
      customInput(e.target, true);
    }, true);
    root.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' || !e.target.dataset?.x) return;
      const go = { 'tpl-name': 'x-tpl-save', 'cm-expression': 'x-cm-save', 'cm-name': 'x-cm-save' }[e.target.dataset.x];
      if (!go) return;
      e.preventDefault();
      e.stopPropagation();
      e.target.closest('[role="group"]')?.querySelector(`[data-action="${go}"]`)?.click();
    }, true);
    const change = (e) => {
      const pk = e.target.dataset?.picker;
      if (pk && pk !== 'q' && state.picker) {
        state.picker[pk] = e.target.value;
        state.picker.page = 1;
        loadLibrary();
        return;
      }
      const el = e.target,
        w = selected();
      if (el.dataset.d && state.drawer && el.closest('.rb-drawer')) {
        drawerChange(el);
        return;
      }
      if (el.closest('.rb-move')) return;
      try {
        if (el.dataset.prop && w) {
          const prop = el.dataset.prop;
          touch(() => {
            w[prop] = ['width', 'height', 'limit'].includes(prop) ? Number(el.value) : el.value;
            if (prop === 'dataset') {
              w.dimension = cfg.catalog[w.dataset].fields.date
                ? 'date'
                : Object.keys(cfg.catalog[w.dataset].fields).find(
                    (k) => cfg.catalog[w.dataset].fields[k].kind === 'dimension',
                  );
              if (w.kind !== 'budget' || !pacingSets.includes(w.dataset)) w.kind = 'table';
              w.parameters = {};
              w.metrics = [
                Object.keys(cfg.catalog[w.dataset].fields).find(
                  (k) => cfg.catalog[w.dataset].fields[k].kind === 'metric',
                ),
              ];
              w.filters = [];
              w.formula = null;
              state.libraryDataset = w.dataset;
            }
            if (prop === 'kind' && w.kind === 'globe') globeReady(w);
            if (prop === 'kind' && w.kind === 'creative') {
              // Round 148: video retention cards keep their dataset (hook and hold rate).
              if (w.dataset === 'meta_video_retention') {
                w.metrics = ['hook_rate', 'hold_rate'];
              } else {
                w.dataset = 'meta_ads';
                w.metrics = ['spend', 'primary_conversions', 'ctr'];
              }
              w.dimension = 'ad_name';
              w.filters = [];
              w.formula = null;
            }
            if (prop === 'kind' && w.kind === 'budget') {
              // Pacing reads a platform's own plan: Meta campaigns or Google
              // Ads campaigns, the client's plan for that platform.
              if (!pacingSets.includes(w.dataset)) {
                w.dataset =
                  pacingSets.find((k) => cfg.catalog[k]?.status === 'available') ||
                  pacingSets.find((k) => cfg.catalog[k]) ||
                  w.dataset;
                const fs = cfg.catalog[w.dataset].fields;
                w.dimension = fs.date ? 'date' : Object.keys(fs).find((k) => fs[k].kind === 'dimension');
              }
              const f = cfg.catalog[w.dataset].fields;
              w.metrics = [f.spend ? 'spend' : f.cost ? 'cost' : Object.keys(f).find((k) => f[k].kind === 'metric')];
              w.filters = [];
              w.formula = null;
              w.date_override = null;
              w.parameters = {};
              w.width = Math.max(w.width, 6);
              state.libraryDataset = w.dataset;
            }
          });
          return;
        }
        if (el.dataset.metric && w) {
          if (!el.checked && w.metrics.length === 1) {
            el.checked = true;
            return;
          }
          if (el.checked && w.metrics.length === 5) {
            el.checked = false;
            toast('A chart supports up to five metrics.', true);
            return;
          }
          touch(() => {
            w.metrics = el.checked ? [...w.metrics, el.dataset.metric] : w.metrics.filter((m) => m !== el.dataset.metric);
          });
          return;
        }
        if (el.dataset.dateProp && w) {
          touch(() => {
            w.date_override[el.dataset.dateProp] = el.value;
          });
          return;
        }
        switch (el.dataset.control) {
          case 'library-dataset':
            state.libraryDataset = el.value;
            state.search = '';
            render();
            break;
          case 'title':
            touch(() => (state.definition.title = el.value));
            break;
          case 'page-title':
            touch(() => (activePage().title = el.value));
            break;
          case 'preset':
            touch(() => (state.definition.preset = el.value));
            toast('Starting layout chosen. Use Restore starting layout to replace this layout.');
            break;
          case 'date-override':
            touch(() => {
              w.date_override = el.checked ? copy(state.window) : null;
            });
            break;
          case 'crm-model':
            touch(() => (w.parameters = { model: el.value }));
            break;
          case 'compare-detail':
            touch(() => (w.compare_detail = el.checked));
            break;
        }
      } catch (err) {
        toast(err.message, true);
      }
    };
    root.addEventListener('change', change);
    const keydown = (e) => {
      const el = e.target;
      // Round 152c: "Create a new section" keeps focus inside. Escape, Close
      // and a tap outside are the shared closing behavior (panels.js), heard
      // below as sept:panel-close.
      if (state.picker) {
        if (e.key === 'Tab') {
          const els = [...root.querySelectorAll('.rb-picker button,.rb-picker input,.rb-picker select')].filter((x) => !x.disabled);
          if (!el.closest?.('.rb-picker')) {
            e.preventDefault();
            els[0]?.focus();
          } else if (e.shiftKey && el === els[0]) {
            e.preventDefault();
            els.at(-1)?.focus();
          } else if (!e.shiftKey && el === els.at(-1)) {
            e.preventDefault();
            els[0]?.focus();
          }
        }
        return;
      }
      // The keyboard alternative to dragging a tab: Alt with an arrow key.
      if (e.altKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight') && el.matches?.('.rb-tab[data-tab-drag]')) {
        e.preventDefault();
        const id = el.dataset.id,
          at = state.definition.pages.findIndex((x) => x.id === id);
        if (movePage(id, at + (e.key === 'ArrowLeft' ? -1 : 1)))
          root.querySelector(`.rb-tab[data-id="${cssq(id)}"]`)?.focus();
        return;
      }
      if (el.matches?.('[data-section-name]') && e.key === 'Enter') {
        e.preventDefault();
        root.querySelector('[data-action="save-section"]')?.click();
        return;
      }
      if (e.key === 'Escape' && (state.confirmPage || state.naming)) {
        const back = state.confirmPage ? 'delete-page' : 'ask-save-section';
        state.confirmPage = false;
        state.naming = null;
        render();
        root.querySelector(`[data-action="${back}"]`)?.focus();
        return;
      }
      if (state.drawer && el.closest?.('.rb-drawer')) {
        if (e.key === 'Escape') {
          e.preventDefault();
          closeEditor();
          return;
        }
        if (e.key === 'Tab') {
          // QA-151A-2: focus stays inside the open drawer.
          const els = [...root.querySelectorAll('.rb-drawer button,.rb-drawer input,.rb-drawer select,.rb-drawer textarea')].filter(
            (x) => !x.disabled && x.tabIndex !== -1 && !(x.type === 'radio' && !x.checked && root.querySelector(`.rb-drawer input[name="${x.name}"]:checked`)),
          );
          if (e.shiftKey && el === els[0]) {
            e.preventDefault();
            els.at(-1)?.focus();
          } else if (!e.shiftKey && el === els.at(-1)) {
            e.preventDefault();
            els[0]?.focus();
          }
          return;
        }
        if (el.getAttribute('role') === 'tab') {
          const step = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: 1, ArrowUp: -1, Home: 'first', End: 'last' }[e.key];
          if (step !== undefined) {
            e.preventDefault();
            moveTab(el.dataset.tab, step);
          }
        }
        return;
      }
      if (e.key === 'Escape' && (state.more || state.confirmDelete || state.moving)) {
        const id = state.more || state.confirmDelete || state.moving,
          action = state.confirmDelete ? 'ask-delete' : 'more';
        state.more = state.confirmDelete = state.moving = null;
        render();
        refocus({ action, id });
        return;
      }
      if (e.key === 'Enter' && el.tagName === 'ARTICLE' && el.dataset.action === 'select') el.click();
    };
    root.addEventListener('keydown', keydown);
    // Round 152a: a tap outside the drawer or a card's menu closes it
    // (panels.js, the one closing behavior on every page).
    root.addEventListener('sept:panel-close', (e) => {
      if (e.target.closest('.rb-picker')) {
        closePicker();
        return;
      }
      if (e.target.closest('.rb-drawer') && state.drawer && !document.querySelector('.rb-modal')) closeEditor();
      else if (e.target.closest('.rb-card-menu') && state.more) {
        const id = state.more;
        state.more = null;
        render();
        refocus({ action: 'more', id });
      }
    });
    let pickerTimer = null;
    root.addEventListener('input', (e) => {
      if (e.target.matches('[data-section-name]') && state.naming) {
        state.naming.name = e.target.value;
        return;
      }
      if (e.target.dataset.picker === 'q' && state.picker) {
        state.picker.q = e.target.value;
        state.picker.page = 1;
        clearTimeout(pickerTimer);
        pickerTimer = setTimeout(() => loadLibrary(), 180);
        return;
      }
      if (e.target.dataset.d && state.drawer && e.target.closest('.rb-drawer')) {
        drawerChange(e.target, true);
        return;
      }
      if (e.target.dataset.control === 'field-search') {
        state.search = e.target.value;
        root.querySelector('#rb-field-list').innerHTML = fieldList(cfg.catalog[state.libraryDataset]);
      }
    });
    root.addEventListener('dragstart', (e) => {
      if (!state.editing) return;
      // Round 153a: a resize in progress is never also a move.
      if (gridResize) {
        e.preventDefault();
        return;
      }
      const f = e.target.closest('[data-field]'),
        card = e.target.closest('[data-widget]');
      if (f) {
        dragged = { field: f.dataset.field, dataset: f.dataset.dataset };
      } else if (card) {
        dragged = { widget: card.dataset.widget };
      }
      if (dragged) {
        e.dataTransfer.setData('text/plain', JSON.stringify(dragged));
        e.dataTransfer.effectAllowed = 'move';
      }
    });
    root.addEventListener('dragover', (e) => {
      if (state.editing && e.target.closest('.rb-canvas')) e.preventDefault();
    });
    root.addEventListener('drop', (e) => {
      if (!state.editing || !dragged) return;
      e.preventDefault();
      const target = e.target.closest('[data-widget]');
      if (dragged.field) {
        state.selected = target?.dataset.widget || null;
        addMetric(dragged.dataset, dragged.field);
      } else if (target && target.dataset.widget !== dragged.widget) {
        const from = dragged.widget,
          to = target.dataset.widget;
        touch(() => {
          const p = activePage(),
            a = p.widgets.find((x) => x.id === from),
            b = p.widgets.find((x) => x.id === to);
          if (!a || !b) return;
          a.section = b.section;
          p.widgets.splice(p.widgets.indexOf(a), 1);
          p.widgets.splice(p.widgets.indexOf(b), 0, a);
        });
      }
      dragged = null;
    });
    root.addEventListener('dragend', () => (dragged = null));
    // The editor's cases of the builder's click handler; true when handled.
    async function click(a, b, w, p, e) {
      switch (a) {
          case 'open-editor':
            openEditor(b.dataset.id, b.dataset.tab || 'data', b.dataset.opener || 'edit');
            break;
          case 'drawer-tab':
            if (state.drawer) {
              state.drawer.tab = b.dataset.tab;
              redrawDrawer(`[role="tab"][data-tab="${b.dataset.tab}"]`);
            }
            break;
          case 'drawer-cancel':
            closeEditor();
            break;
          case 'drawer-save':
            await saveEditor();
            break;
          case 'rule-add':
            if (state.drawer) {
              const dw = state.drawer.draft;
              const fs = cfg.catalog[dw.dataset]?.fields || {};
              dw.filters.push({ field: dw.dimension in fs ? dw.dimension : Object.keys(fs)[0], op: 'eq', value: '' });
              redrawDrawer(`[data-d="rule-field"][data-index="${dw.filters.length - 1}"]`);
            }
            break;
          case 'rule-remove':
            if (state.drawer) {
              state.drawer.draft.filters.splice(Number(b.dataset.index), 1);
              redrawDrawer('[data-action="rule-add"]');
            }
            break;
          case 'more':
            state.more = state.more === b.dataset.id ? null : b.dataset.id;
            state.confirmDelete = state.moving = null;
            render();
            root.querySelector(state.more ? '.rb-card-menu [role="menuitem"]' : `[data-action="more"][data-id="${cssq(b.dataset.id)}"]`)?.focus();
            break;
          case 'ask-delete':
            state.confirmDelete = b.dataset.id;
            state.more = state.moving = null;
            render();
            root.querySelector('.rb-confirm [data-action="keep-widget"]')?.focus();
            break;
          case 'keep-widget':
            state.confirmDelete = null;
            render();
            refocus({ action: 'ask-delete', id: b.dataset.id });
            break;
          case 'confirm-delete': {
            state.confirmDelete = null;
            // QA-151A-4: focus moves to the next card, else the one before,
            // else the canvas.
            const shown = [...root.querySelectorAll('.rb-card[data-widget]')].map((x) => x.dataset.widget);
            const at = shown.indexOf(b.dataset.id);
            const next = shown[at + 1] || shown[at - 1] || null;
            touch(() => {
              p.widgets = p.widgets.filter((x) => x.id !== b.dataset.id);
              if (state.selected === b.dataset.id) state.selected = null;
            });
            toast('Chart deleted. Undo brings it back; Save changes makes it final.');
            ([...root.querySelectorAll('.rb-card[data-widget]')].find((x) => x.dataset.widget === next) || root.querySelector('.rb-canvas'))?.focus();
            break;
          }
          case 'move-section':
            state.moving = b.dataset.id;
            state.more = null;
            render();
            root.querySelector('.rb-move [data-move-section]')?.focus();
            break;
          case 'move-cancel':
            state.moving = null;
            render();
            refocus({ action: 'more', id: b.dataset.id });
            break;
          case 'move-apply': {
            const form = b.closest('.rb-move');
            const chosen = form.querySelector('[data-move-section]').value;
            const name = (chosen || form.querySelector('[data-move-name]').value).trim().slice(0, 80);
            if (!name) {
              toast('Name the new group, or choose one.', true);
              break;
            }
            state.moving = null;
            touch(() => {
              const at = p.widgets.indexOf(w);
              p.widgets.splice(at, 1);
              w.section = name;
              const last = p.widgets.map((x) => x.section).lastIndexOf(name);
              p.widgets.splice(last < 0 ? p.widgets.length : last + 1, 0, w);
            });
            toast(`Moved to ${name}.`);
            break;
          }
          case 'select':
            state.selected = b.dataset.id;
            state.libraryDataset = w.dataset;
            render();
            break;
          case 'add-field':
            addMetric(b.dataset.dataset, b.dataset.field);
            break;
          case 'add-page':
            touch(() => {
              const np = { id: uid('page'), title: 'New page', widgets: [] };
              state.definition.pages.push(np);
              state.page = np.id;
              state.selected = null;
            });
            syncUrl();
            break;
          case 'page-left':
          case 'page-right':
            touch(() => {
              const ps = state.definition.pages,
                i = ps.indexOf(p),
                j = i + (a === 'page-left' ? -1 : 1);
              if (j >= 0 && j < ps.length) [ps[i], ps[j]] = [ps[j], ps[i]];
            });
            break;
          case 'duplicate-page':
            if (state.definition.pages.length >= MAX_SECTIONS) break;
            touch(() => {
              const np = copy(p);
              np.id = uid('page');
              np.title += ' copy';
              np.widgets.forEach((w) => (w.id = uid('chart')));
              state.definition.pages.push(np);
              state.page = np.id;
            });
            break;
          case 'delete-page':
            // Round 152c: asked in the page, never by window.confirm.
            if (state.definition.pages.length < 2) break;
            state.confirmPage = true;
            state.naming = null;
            render();
            root.querySelector('.rb-page-confirm [data-action="keep-page"]')?.focus();
            break;
          case 'keep-page':
            state.confirmPage = false;
            render();
            root.querySelector('[data-action="delete-page"]')?.focus();
            break;
          case 'confirm-delete-page': {
            state.confirmPage = false;
            const at = state.definition.pages.indexOf(p);
            touch(() => {
              state.definition.pages = state.definition.pages.filter((x) => x !== p);
              state.page = (state.definition.pages[at] || state.definition.pages[at - 1] || state.definition.pages[0]).id;
              state.selected = null;
            });
            syncUrl();
            toast(`Section ${p.title} deleted. Undo brings it back; Save changes makes it final.`);
            root.querySelector('.rb-tab.active')?.focus();
            break;
          }
          case 'add-section':
            if (state.definition.pages.length >= MAX_SECTIONS) break;
            openPicker('add-section');
            break;
          case 'picker-blank':
            if (state.definition.pages.length >= MAX_SECTIONS) break;
            addSection({ id: uid('page'), title: 'New section', widgets: [], filters: [], hidden_sections: [] },
              'Blank section added. Name it, add charts, then Save changes.');
            break;
          case 'picker-prev':
          case 'picker-next':
            if (state.picker) {
              state.picker.page += a === 'picker-next' ? 1 : -1;
              await loadLibrary('.rb-picker-pages [data-action="' + a + '"]:not([disabled])');
              if (document.activeElement === document.body || !root.contains(document.activeElement))
                root.querySelector('.rb-picker [data-picker="q"]')?.focus();
            }
            break;
          case 'picker-add': {
            const k = state.picker;
            if (!k || k.busy || state.definition.pages.length >= MAX_SECTIONS) break;
            k.busy = true;
            redrawPicker();
            try {
              const r = await api('/sections/use', 'POST', { id: b.dataset.id });
              if (state.picker !== k) break;
              addSection(r.section, `${r.name} added as an editable copy. Save changes to keep it.`);
            } catch (err) {
              if (state.picker !== k) break;
              k.busy = false;
              k.error = err.message;
              redrawPicker();
            }
            break;
          }
          case 'ask-save-section':
            state.naming = { name: p.title, busy: false, error: '' };
            state.confirmPage = false;
            render();
            root.querySelector('[data-section-name]')?.select?.();
            root.querySelector('[data-section-name]')?.focus();
            break;
          case 'cancel-save-section':
            state.naming = null;
            render();
            root.querySelector('[data-action="ask-save-section"]')?.focus();
            break;
          case 'save-section': {
            const n = state.naming;
            if (!n || n.busy) break;
            n.name = (root.querySelector('[data-section-name]')?.value || '').trim().slice(0, 80);
            if (!n.name) {
              n.error = 'Name the template.';
              render();
              root.querySelector('[data-section-name]')?.focus();
              break;
            }
            n.busy = true;
            n.error = '';
            render();
            try {
              const r = await api('/sections/save', 'POST', { name: n.name, section: copy(p) });
              state.naming = null;
              render();
              toast(`Saved ${r.name} as a template. It is in Add section for your agency.`);
              root.querySelector('[data-action="ask-save-section"]')?.focus();
            } catch (err) {
              if (state.naming !== n) break;
              n.busy = false;
              n.error = err.message;
              render();
              root.querySelector('[data-section-name]')?.focus();
            }
            break;
          }
          case 'add-text': {
            const ds = Object.keys(cfg.catalog).find((k) => cfg.catalog[k].status === 'available') || 'ga4_traffic';
            const m = Object.keys(cfg.catalog[ds].fields).find((k) => cfg.catalog[ds].fields[k].kind === 'metric');
            touch(() => {
              const w = newWidget(ds, m, 'text');
              w.title = 'Notes';
              w.note = 'Add context, decisions, and what happens next.';
              p.widgets.push(w);
              state.selected = w.id;
            });
            break;
          }
          case 'up':
          case 'down':
            touch(() => {
              const i = p.widgets.indexOf(w),
                j = i + (a === 'up' ? -1 : 1);
              if (j >= 0 && j < p.widgets.length) {
                w.section = p.widgets[j].section;
                [p.widgets[i], p.widgets[j]] = [p.widgets[j], p.widgets[i]];
              }
            });
            break;
          case 'section-up':
          case 'section-down':
            touch(() => {
              const gs = [...new Set(p.widgets.map((x) => x.section))],
                i = gs.indexOf(b.dataset.section),
                j = i + (a === 'section-up' ? -1 : 1);
              if (j >= 0 && j < gs.length) {
                [gs[i], gs[j]] = [gs[j], gs[i]];
                p.widgets.sort((x, y) => gs.indexOf(x.section) - gs.indexOf(y.section));
              }
            });
            break;
          case 'duplicate':
            touch(() => {
              const nw = copy(w);
              nw.id = uid('chart');
              nw.title += ' copy';
              p.widgets.splice(p.widgets.indexOf(w) + 1, 0, nw);
              state.selected = nw.id;
            });
            break;
          case 'hide':
            touch(() => {
              w.hidden = true;
              state.selected = null;
            });
            break;
          case 'restore-widget':
            touch(() => {
              w.hidden = false;
            });
            break;
          case 'duplicate-section':
            touch(() => {
              const source = b.dataset.section;
              let name = source.slice(0, 65) + ' copy',
                i = 2;
              while (p.widgets.some((x) => x.section === name)) name = source.slice(0, 65) + ' copy ' + i++;
              p.widgets.push(
                ...p.widgets
                  .filter((x) => x.section === source)
                  .map((x) => ({ ...copy(x), id: uid('chart'), section: name })),
              );
            });
            break;
          case 'hide-section':
            touch(() => {
              hiddenSections().push(b.dataset.section);
            });
            break;
          case 'restore-section':
            touch(() => {
              p.hidden_sections = hiddenSections().filter((x) => x !== b.dataset.section);
            });
            break;
          case 'delete-widget':
            touch(() => {
              p.widgets = p.widgets.filter((x) => x !== w);
              state.selected = null;
            });
            break;
          case 'undo':
            if (state.undo.length) {
              const back = state.undo.pop();
              const forward = copy(state.definition);
              if (stepFilters.has(back)) {
                stepFilters.set(forward, copy(state.filters || []));
                state.filters = stepFilters.get(back);
              }
              state.redo.push(forward);
              state.definition = back;
              state.dirty = true;
              render();
              query();
            }
            break;
          case 'redo':
            if (state.redo.length) {
              const forward = state.redo.pop();
              const back = copy(state.definition);
              if (stepFilters.has(forward)) {
                stepFilters.set(back, copy(state.filters || []));
                state.filters = stepFilters.get(forward);
              }
              state.undo.push(back);
              state.definition = forward;
              state.dirty = true;
              render();
              query();
            }
            break;
          case 'reset-layout':
            if (
              cfg.defaults[state.definition.preset] &&
              confirm(
                cfg.template && state.definition.preset === cfg.template
                  ? 'Reset this dashboard to its template? You can undo this, and nothing changes until you save.'
                  : 'Replace this layout with its starting layout? You can undo this.',
              )
            ) {
              touch(() => {
                const keep = state.definition.title;
                state.definition = copy(cfg.defaults[state.definition.preset]);
                state.definition.title = keep;
                state.filters = [];
                state.selected = null;
              });
              if (cfg.template && state.definition.preset === cfg.template)
                toast('Template layout restored as a draft. Save to apply it for every client. It stays your own dashboard; it does not take later template updates.');
            }
            break;
          case 'chart-filter':
            filterDialog(true);
            break;
          case 'delete-chart-filter':
            touch(() => w.filters.splice(Number(b.dataset.index), 1));
            break;
          case 'page-filter':
            filterDialog('page');
            break;
          case 'clear-page-filters':
            touch(() => (activePage().filters = []));
            break;
        default:
          return false;
      }
      return true;
    }
    return { click, change, keydown, library, pageConfirm, namingForm, inspector, drawer, picker, widgetLibrary, cardTools, resizeHandles, openEditor, closeEditor };
  };
})();
