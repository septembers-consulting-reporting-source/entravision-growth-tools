/* Round 152a (docket item 2): one closing behavior for every panel.

   Jefe: "Every sheet, drawer, picker and dialog has a visible Close and a
   Cancel, closes on Escape and on a tap outside, and returns focus to what
   opened it."

   A panel is any element marked data-panel: a <details> (its summary opens
   it), a <dialog>, or an element a button marked data-panel-opener names
   with aria-controls (its aria-expanded says whether the panel is open). This one
   script, loaded on every page, closes them all the same way:
     - a control marked data-panel-close (data-dash-close, round 150b, is the
       same thing) closes the panel it sits in and gives focus back to the
       opener
     - Escape closes the innermost open panel and gives focus back (and
       any other open panel it does not sit inside)
     - a tap outside a panel and outside its opener closes it
   Nothing here touches the history: a panel is never a page.

   A panel drawn by a script that keeps its own open state (the phone site
   menu) hears a "sept:panel-close" event and closes itself; the opener's
   aria-expanded tells this script whether it is open. */
(function () {
  if (window.SeptPanels) return;
  // The dashboards pages' panels (client_dashboards.py) were marked before
  // data-panel existed; they are panels by the same rule.
  var LEGACY = '[data-dash-filters], details.dash-share, [data-dash-picker], [data-dash-pop]';
  var PANEL = '[data-panel], ' + LEGACY;
  var CLOSE = '[data-panel-close], [data-dash-close]';

  function opener(p) {
    if (p.tagName === 'DETAILS') return p.querySelector(':scope > summary');
    if (p._septOpener && p._septOpener.isConnected) return p._septOpener;
    // More than one control may name a panel (the rail's fold button names
    // the nav too); its opener is the one marked data-panel-opener.
    if (p.id) return document.querySelector('[data-panel-opener][aria-controls="' + p.id + '"]');
    return null;
  }
  function isOpen(p) {
    if (p.tagName === 'DETAILS' || p.tagName === 'DIALOG') return p.open;
    var o = opener(p);
    if (o) return o.getAttribute('aria-expanded') === 'true';
    // A panel a script draws only while it is open (the dashboard editor's
    // chart drawer and card menu) is open while it is on the page.
    return p.isConnected && !p.hidden;
  }
  function close(p, focus) {
    if (!isOpen(p)) return;
    var o = opener(p);
    if (p.tagName === 'DETAILS') p.open = false;
    else if (p.tagName === 'DIALOG') p.close();
    else {
      p.dispatchEvent(new CustomEvent('sept:panel-close', {bubbles: true}));
      if (o && o.getAttribute('aria-expanded') === 'true') { o.setAttribute('aria-expanded', 'false'); p.hidden = true; }
    }
    if (focus && o && o.isConnected && o.focus) o.focus({preventScroll: true});
  }
  function openPanels() {
    return Array.prototype.filter.call(document.querySelectorAll(PANEL), isOpen);
  }
  function innermost(list) {
    var a = document.activeElement;
    var held = list.filter(function (p) { var o = opener(p); return p.contains(a) || (o && o.contains(a)); });
    var pool = held.length ? held : list;
    return pool.filter(function (p) {
      return !pool.some(function (q) { return q !== p && p.contains(q); });
    }).pop() || null;
  }

  var atDown = null;   // the panels open when the last press began

  // The control that opens a dialog or a panel it names is the one focus
  // goes back to.
  document.addEventListener('click', function (e) {
    var od = e.target.closest && e.target.closest('[data-open-dialog], [data-panel-opener][aria-controls]');
    if (!od) return;
    var dg = document.getElementById(od.dataset.openDialog || od.getAttribute('aria-controls'));
    if (dg && dg.matches(PANEL)) dg._septOpener = od;
  }, true);
  document.addEventListener('close', function (e) {
    var d = e.target;
    if (d && d.tagName === 'DIALOG' && d.matches(PANEL) && d._septOpener && d._septOpener.isConnected) {
      d._septOpener.focus({preventScroll: true});
    }
  }, true);

  document.addEventListener('keydown', function (e) {
    atDown = null;
    if (e.key !== 'Escape') return;
    // The innermost panel (the one holding focus, if any) closes and focus
    // goes back to its opener; every other open panel closes too, apart
    // from the ones it sits inside.
    var list = openPanels(), p = innermost(list);
    if (!p) return;
    list.forEach(function (q) {
      if (q === p || q.contains(p) || q.tagName === 'DIALOG') return;
      close(q, false);
    });
    if (p.tagName === 'DIALOG') return;   // the dialog's own cancel closes it
    close(p, true);
  });
  // Only a panel already open when the press began is "outside" of it: the
  // press that opens one (and a script that draws the page again under it)
  // never closes it.
  document.addEventListener('pointerdown', function () { atDown = openPanels(); }, true);
  document.addEventListener('click', function (e) {
    var t = e.target;
    var c = t && t.closest && t.closest(CLOSE);
    if (c) {
      var p = c.closest(PANEL);
      if (p) { e.preventDefault(); close(p, true); return; }
    }
    var was = atDown;
    atDown = null;
    if (!t || !t.isConnected) return;
    openPanels().forEach(function (p) {
      if (was && was.indexOf(p) === -1) return;
      if (p.tagName === 'DIALOG') { if (t === p) close(p, true); return; }
      var o = opener(p);
      if (p.contains(t) || (o && o.contains(t))) return;
      close(p, false);
    });
  });

  window.SeptPanels = {selector: PANEL, close: close, isOpen: isOpen,
    is: function (el) { return !!(el && el.matches && el.matches(PANEL)); }};
})();
