/* Round 139: the audit and budget workspace's small behaviors. Everything
   works without it (the menu is links, a check's detail is a page with the
   detail open, the grid's filters are a form); this adds the dialogs, the
   grid's columns and its instant search. Preferences live in this browser
   only, and a browser that refuses storage still works. Round 251: the old
   menu's own fold is gone; the menu is the rail, which folds with the rail. */
(function () {
  if (window.septAdsWorkspace) return;
  window.septAdsWorkspace = true;
  const COLS = 'sept.axgrid.hidden';
  const get = (k) => { try { return window.localStorage.getItem(k); } catch (_e) { return null; } };
  const put = (k, v) => { try { window.localStorage.setItem(k, v); } catch (_e) { /* private window */ } };

  function open(id) {
    const d = document.getElementById(id);
    if (!d || d.tagName !== 'DIALOG' || typeof d.showModal !== 'function') return false;
    if (d.open) d.close();
    d.showModal();
    return true;
  }

  function hiddenCols() {
    try { return new Set(JSON.parse(get(COLS) || '[]')); } catch (_e) { return new Set(); }
  }

  function applyCols(grid, hidden) {
    grid.querySelectorAll('[data-col]').forEach((cell) => {
      cell.hidden = cell.dataset.col !== 'account' && hidden.has(cell.dataset.col);
    });
    document.querySelectorAll('[data-ax-col]').forEach((box) => { box.checked = !hidden.has(box.dataset.axCol); });
  }

  function search(grid, text) {
    const t = (text || '').trim().toLowerCase();
    grid.querySelectorAll('tbody tr').forEach((row) => {
      row.hidden = !!t && !row.textContent.toLowerCase().includes(t);
    });
  }

  function boot() {
    // A detail opened by its address (?open=) is shown as the dialog it is.
    document.querySelectorAll('dialog[data-ax-dialog][open]').forEach((d) => {
      if (typeof d.showModal === 'function' && !d.matches(':modal')) { d.close(); d.showModal(); }
    });
    if (location.hash && /^#(boost-\d+|ax-d-\w+)$/.test(location.hash)) open(location.hash.slice(1));
    const grid = document.querySelector('[data-ax-grid]');
    if (grid) applyCols(grid, hiddenCols());
  }

  document.addEventListener('click', (ev) => {
    const o = ev.target.closest('[data-ax-open],[data-ax-show]');
    if (o && !ev.metaKey && !ev.ctrlKey && !ev.shiftKey) {
      if (open(o.dataset.axOpen || o.dataset.axShow)) ev.preventDefault();
      return;
    }
    const d = ev.target.closest('dialog[data-ax-dialog]');
    if (d && ev.target === d && d.matches(':modal')) {
      const r = d.getBoundingClientRect();
      const inside = ev.clientX >= r.left && ev.clientX <= r.right && ev.clientY >= r.top && ev.clientY <= r.bottom;
      if (!inside) d.close();
    }
  });

  document.addEventListener('change', (ev) => {
    const box = ev.target.closest('[data-ax-col]');
    if (box) {
      const hidden = hiddenCols();
      if (box.checked) hidden.delete(box.dataset.axCol); else hidden.add(box.dataset.axCol);
      put(COLS, JSON.stringify([...hidden]));
      const grid = document.querySelector('[data-ax-grid]');
      if (grid) applyCols(grid, hidden);
      return;
    }
    const sel = ev.target.closest('[data-ax-alert-filter]');
    if (sel && sel.form) sel.form.requestSubmit ? sel.form.requestSubmit() : sel.form.submit();
  });

  document.addEventListener('input', (ev) => {
    const s = ev.target.closest('[data-ax-search]');
    const grid = document.querySelector('[data-ax-grid]');
    if (s && grid) search(grid, s.value);
  });

  document.addEventListener('DOMContentLoaded', boot);
  document.addEventListener('turbo:load', boot);
  if (document.readyState !== 'loading') boot();
})();
