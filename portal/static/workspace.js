/* Round 917 (WCAG 2.4.11, focus not obscured): the save bars stay stuck to the bottom of the screen
   (.cfgsave on client settings, .budget-savebar on Budgets, .le-bar on the search estimate). When Tab
   lands on a control one of them covers, the page scrolls just enough to show it above the bar. It
   runs only on keyboard focus (:focus-visible), measures again after the browser's own focus scroll
   ends, and does nothing on a page without a stuck bar, for a control inside the bar or for one
   taller than half the screen.
   Round 931 (Codex C917-1): a text field matches :focus-visible even when a click focused it, so the
   input behind the focus is tracked too: focus on the control that was pressed (mouse, pen or touch),
   within a second and with no key since, is a pointer focus and never moves the page. Focus a press
   sends elsewhere (a label, a button that focuses a field) still clears the bar, and so does Tab. */
(() => {
  if (window.SeptemberFocusClear) return;
  window.SeptemberFocusClear = true;
  const BARS = '.cfgsave, .budget-savebar, .le-bar';
  const GAP = 8;
  let pressedAt = -Infinity, pressedOn = null;
  addEventListener('pointerdown', e => { pressedAt = performance.now(); pressedOn = e.target; }, true);
  addEventListener('pointerup', () => { pressedAt = performance.now(); }, true);
  addEventListener('keydown', () => { pressedAt = -Infinity; pressedOn = null; }, true);
  function lift(t) {
    let need = 0;
    const r = t.getBoundingClientRect();
    // A control taller than half the screen is never wholly hidden (all 2.4.11 asks), so it is left.
    if ((!r.width && !r.height) || r.height > innerHeight / 2) return 0;
    for (const b of document.querySelectorAll(BARS)) {
      if (b.contains(t) || getComputedStyle(b).position !== 'sticky') continue;
      const q = b.getBoundingClientRect();
      if (q.top >= innerHeight || q.bottom < innerHeight - 40 || r.right <= q.left || r.left >= q.right) continue;
      if (r.bottom > q.top - GAP && r.top < q.bottom) need = Math.max(need, r.bottom - q.top + GAP);
    }
    return need;
  }
  document.addEventListener('focusin', e => {
    const t = e.target;
    if (!t || t === document.body || !t.getBoundingClientRect || !document.querySelector(BARS)) return;
    // Keyboard focus only: a click (even on blank space inside the tabindex -1 main) never moves the page.
    if (performance.now() - pressedAt < 1000 && pressedOn && (pressedOn === t || t.contains(pressedOn))) return;
    let shown = false;
    try { shown = t.tabIndex >= 0 && t.matches(':focus-visible'); } catch (_) { shown = false; }
    if (!shown) return;
    const go = () => {
      if (document.activeElement !== t) return;
      const n = lift(t);
      if (n > 0) window.scrollBy({top: n, left: 0, behavior: 'instant'});
    };
    // The browser's own focus scroll can still be running (smooth): check again when it ends.
    let done = false;
    const settled = () => { if (done) return; done = true; removeEventListener('scrollend', settled); go(); };
    requestAnimationFrame(go);
    addEventListener('scrollend', settled);
    setTimeout(settled, 450);
  });
})();
/* One navigation owner. The vendored Turbo library owns visits and history. */
(() => {
  if (window.September) return;
  const tabLocations = new Map();
  const scrollPositions = new Map();
  const drafts = new Map();
  let currentView=location.href, currentScope='';
  function rememberDraft(kind, value) {
    drafts.set(currentView + '::' + kind, value);
    while(drafts.size>8) drafts.delete(drafts.keys().next().value);
  }
  function takeDraft(kind) {
    const key=location.href + '::' + kind, value=drafts.get(key);
    drafts.delete(key); return value;
  }
  function restoreForms() {
    const saved=takeDraft('forms'); if(!saved) return false;
    for(const record of saved) {
      const f=Array.from(document.forms).find(f=>f.action===record.action && f.id===record.id);
      if(!f) continue;
      record.fields.forEach(([name,index,value,checked])=>{
        const el=Array.from(f.elements).filter(e=>e.name===name)[index];
        if(el && !['hidden','file','password'].includes(el.type)) { el.value=value; if(['checkbox','radio'].includes(el.type)) el.checked=checked; }
      });
    }
    return true;
  }
  const handledTransportErrors = new WeakSet();
  // Ownership of a cancelled read is marked where it happens: the vendored
  // Turbo's FetchResponse (see turbo-provenance.json) tags the AbortError
  // from a body read whose own request was aborted with
  // `septemberCancelledRead`. Nothing here guesses from timing.
  let returnScroll = null, inspected = null, dialog = null, dirty = false;
  let busy = false;
  let pinRequest = null;
  const activeTab = () => {
    const p = location.pathname;
    // Round 139: the audit and budget workspace (its own account menu marks
    // the page; the rail marks the platform, or the agency grid).
    if (/^\/(?:org\/[^/]+|admin)\/ads$/.test(p)) return 'ads';
    // Round 144: Flightdeck, the agency's pacing at the ad account level.
    if (/^\/(?:org\/[^/]+|admin)\/(?:flightdeck|adflow)(?:\/|$)/.test(p)) return 'flightdeck';
    if (/\/ads\/gads\/audit$/.test(p)) return 'ads-audit';
    if (/\/ads\/gads$/.test(p)) return 'ads-overview';
    if (/\/ads\/gads\//.test(p)) return 'gads';
    if (/\/ads\/msads\/audit$/.test(p)) return 'msads-audit';
    if (/\/ads\/msads$/.test(p)) return 'msads-overview';
    if (/\/ads\/msads\//.test(p)) return 'msads';
    const coming = p.match(/^\/c\/[^/]+\/coming\/([^/]+)\/([^/]+)$/);
    if (coming) return 'coming-' + coming[1] + '-' + coming[2];
    if (/\/pacing(?:\/|$)/.test(p)) return 'pacing';
    if (/\/budget(?:s|-change)$/.test(p)) return new URL(location.href).searchParams.get('platform') === 'gads' ? 'gads' : 'meta';
    if (p.endsWith('/attribution') || p.endsWith('/event-assurance')) return 'measurement';
    if (p.endsWith('/studio')) return 'create';
    if (p.endsWith('/meta/manage')) return 'meta-manage';
    if (p.endsWith('/manage')) return 'manage';
    if (p.endsWith('/optimize')) return 'optimize';
    if (p.endsWith('/discovery-brands')) return 'discovery';
    if (p.endsWith('/creative-intelligence')) return 'intelligence';
    if (p.endsWith('/creative')) return 'creative';
    if (p.includes('/crm')) return 'crm';
    if (p.endsWith('/creative-briefs')) return 'briefs';
    if (p.endsWith('/funnel')) return 'settings';  // round 130: Funnel Studio is a Settings tab
    if (p.endsWith('/brain')) return 'brain';
    if (p === '/admin' || p === '/admin/creative-access') return 'admin';
    if (p.startsWith('/admin/')) return 'settings';
    if (p.includes('/campaign')) return 'meta';
    const t = new URL(location.href).searchParams.get('tab') || 'overview';
    return t === 'connections' && /^\/c\//.test(p) ? 'settings' : t;  // round 130: Connections is a Settings tab
  };
  const scopeKey = () => document.body.dataset.wsScope + ':' + activeTab();
  function announce(message) {
    const live = document.getElementById('ws-status');
    if (live) live.textContent = message;
  }
  function closeInspector() {
    if (!dialog) return;
    const original = inspected;
    const content = dialog.querySelector(':scope > .cg-pop,:scope > .rcpt-pop,:scope > turbo-frame.cg-pop-frame');
    if (original && content) original.append(content);
    if (original) original.open = false;
    dialog.remove(); dialog = null; inspected = null;
    original?.querySelector('summary')?.focus({preventScroll:true});
  }
  function inspect(details) {
    if (details === inspected) return;
    closeInspector();
    // Round 5a: a creative card's evidence is a lazy Turbo frame; the frame itself moves into the inspector and loads on arrival.
    const content = details.querySelector(':scope > .cg-pop,:scope > .rcpt-pop,:scope > turbo-frame.cg-pop-frame');
    if (!content || !window.HTMLDialogElement) return;
    inspected = details;
    dialog = document.createElement('dialog');
    dialog.className = 'ws-inspector';
    dialog.setAttribute('aria-labelledby', 'ws-inspector-title');
    const head = document.createElement('div'); head.className = 'ws-inspector-head';
    const title = document.createElement('h2'); title.id = 'ws-inspector-title';
    title.textContent = details.querySelector('.cg-name')?.textContent || 'Explain this number';
    const close = document.createElement('button'); close.type = 'button'; close.dataset.close = '';
    close.textContent = 'Close'; close.addEventListener('click', closeInspector);
    head.append(title, close); dialog.append(head, content); document.body.append(dialog);
    details.open = true;
    dialog.addEventListener('cancel', e => { e.preventDefault(); closeInspector(); });
    dialog.addEventListener('click', e => { if (e.target === dialog) closeInspector(); });
    dialog.showModal(); close.focus();
  }
  window.September = {
    visit(url, {preserveScroll = false} = {}) {
      if (preserveScroll) returnScroll = [scrollX, scrollY];
      if (window.Turbo) Turbo.visit(String(url)); else location.assign(String(url));
    },
    dirty(value = true) { dirty = value; },
    isDirty() { return dirty; },
    rememberDraft, takeDraft, announce
  };
  function initialize() {
    document.documentElement.classList.add('ws-enhanced');
    const scope=document.body.dataset.wsScope;
    if(pinRequest && pinRequest.scope!==scope){ pinRequest.controller.abort(); pinRequest=null; }
    if(currentScope && scope!==currentScope) drafts.clear();
    currentScope=scope; currentView=location.href;
    const active = activeTab();
    const path = location.pathname;
    if (/^\/c\/[^/]+$/.test(path)) tabLocations.set(scopeKey(), location.href);
    document.querySelectorAll('[data-ws-tab]').forEach(a => {
      const on = a.dataset.wsTab === active;
      on ? a.setAttribute('aria-current','page') : a.removeAttribute('aria-current');
      // Only restore an actual previously visited tab, within the same client.
      const saved = tabLocations.get(document.body.dataset.wsScope + ':' + a.dataset.wsTab);
      if (saved) a.href = saved;
    });
    // Round 146: the admin sidebar stays on the page across visits (it is
    // permanent), so the page it is on is marked here: the longest of an
    // item's paths that the page is, or is under ("=" for that page only).
    const adminRail=document.querySelector('[data-ws-admin-rail]');
    if(adminRail){
      const here=location.pathname.replace(/\/+$/,'')||'/';let best=null,size=-1;
      adminRail.querySelectorAll('[data-ws-admin]').forEach(a=>(a.dataset.wsPaths||'').split(' ').forEach(x=>{
        const exact=x.startsWith('='),p=x.replace(/^=/,'');
        if(p&&(here===p||(!exact&&here.startsWith(p+'/')))&&p.length>size){best=a;size=p.length;}}));
      adminRail.querySelectorAll('[data-ws-admin]').forEach(a=>a===best?a.setAttribute('aria-current','page'):a.removeAttribute('aria-current'));
    }
    // Round 246: an open platform's menu lives in the rail, which Turbo keeps
    // between that platform's pages, so the page it is on is marked here:
    // the entry whose path (and tab, if it names one) is this page's.
    const here=new URL(location.href), hereTab=here.searchParams.get('tab')||'';
    // Round 248: the rail stays between GA4's areas, so each visit gives its
    // GA4 entries the page's own area row addresses (date range and filters
    // kept); only our own links ("/c/" or "?") are taken.
    const gaRow=document.querySelector('nav.worktabs.ga-areas');
    if(gaRow) document.querySelectorAll('.ws-rail [data-axnav][data-platform="ga4"] a[data-axnav-item]').forEach(a=>{
      const m=Array.from(gaRow.querySelectorAll('a[href]')).find(x=>{const h=x.getAttribute('href')||'';
        return /^(\/c\/|\?)/.test(h)&&new URL(h,location.href).searchParams.get('area')===a.dataset.axnavItem;});
      if(m) a.setAttribute('href',m.getAttribute('href'));
    });
    // Round 249 (Codex C248-1): the count beside Funnel & actions is the new
    // page's own "Needs a decision" chips, the same rule the server draws
    // with (app._ga4_menu_from_body), refreshed on every GA4 visit: the
    // badge and its spoken words follow the page, and both go at zero.
    const gaFunnel=gaRow&&document.querySelector('.ws-rail [data-axnav][data-platform="ga4"] a[data-axnav-item="funnel"]');
    if(gaFunnel){
      let n=0;
      document.querySelectorAll('.lr-openers[aria-label="Follow ups on GA4"] span').forEach(s=>{
        if(!s.closest('.ws-rail')&&!s.children.length&&s.textContent==='Needs a decision') n++;});
      gaFunnel.querySelectorAll('[data-axnav-count],[data-axnav-count] + .sr-only,.sr-only[data-axnav-count-words]').forEach(x=>x.remove());
      if(n>0){
        const words=n+' follow up'+(n===1?'':'s')+' need'+(n===1?'s':'')+' a decision';
        const badge=document.createElement('span');
        badge.className='axnav-count'; badge.dataset.axnavCount=''; badge.title=words; badge.setAttribute('aria-hidden','true');
        badge.textContent=String(n);
        const said=document.createElement('span');
        said.className='sr-only'; said.dataset.axnavCountWords=''; said.textContent=', '+words;
        gaFunnel.append(badge,said);
      }
    }
    document.querySelectorAll('.ws-rail [data-axnav] a[data-axnav-item],.ws-rail [data-axnav] a[data-axnav-coming]').forEach(a=>{
      const u=new URL(a.getAttribute('href'),location.href);
      // Round 248: GA4's entries share a path and tab and differ by area (no area is the Overview).
      const area=u.searchParams.get('area');
      const on=u.pathname.replace(/\/+$/,'')===here.pathname.replace(/\/+$/,'')&&(u.searchParams.get('tab')||'')===hereTab
        &&(area===null||area===(here.searchParams.get('area')||'overview'));
      a.classList.toggle('on',on);
      on ? a.setAttribute('aria-current','page') : a.removeAttribute('aria-current');
    });
    closeMobileMenu(false);
    const activeLink=document.querySelector('.ws-rail [data-ws-tab][aria-current="page"]')||document.querySelector('.ws-rail [data-ws-admin][aria-current="page"]')||document.querySelector('.ws-rail [data-axnav] a[aria-current="page"]');
    // Round 4w: the breadcrumb is rendered by the server (workspace.breadcrumb);
    // the browser only points its parent link at the rail's remembered state.
    const crumbParent=document.querySelector('[data-ws-breadcrumb] a');
    if(crumbParent && activeLink) crumbParent.href=active==='meta-manage' ? (document.querySelector('[data-ws-tab=meta]')||document.querySelector('.ws-rail [data-axnav] a[data-axnav-item=overview]')||crumbParent).href : activeLink.href;
    const mobileLabel=document.querySelector('[data-ws-current]');
    if(mobileLabel) mobileLabel.textContent=/\/budget(?:s|-change)$/.test(path)?(new URL(location.href).searchParams.get('platform')==='gads'?'Google Ads budgets':'Meta budgets'):(path.endsWith('/attribution')?'Conversion credit':(activeLink?.textContent.trim() || 'Workspace'));
    const grp=document.querySelector('.ws-group'); if(grp && !grp.dataset.pinUrl) applyPins(localPins());
    applyPins(Array.from(document.querySelectorAll('.ws-item[data-plat]')).filter(it=>!it.hidden).map(it=>it.dataset.plat));
    const rail=document.querySelector('.ws-rail nav'), selected=rail?.querySelector('[aria-current=page]');
    if(rail && selected && matchMedia('(max-width:900px)').matches) rail.scrollLeft=selected.offsetLeft-rail.offsetLeft-(rail.clientWidth-selected.clientWidth)/2;
    // Round 149b: any path segment, not only a leading one. /admin/connect/...
    // and /org/<oid>/connect/... are sign ins too; loaded inside the page they
    // hit Microsoft's or Google's page cross origin and fail ("Could not load
    // this view").
    document.querySelectorAll('a[href]').forEach(a => {
      const u = new URL(a.href, location.href);
      if (u.origin !== location.origin || /(^|\/)(connect|oauth|auth|logout|signout|login|select|go)(\/|$)/.test(u.pathname)
          || /\/paper(?:\/|$)/.test(u.pathname)) a.dataset.turbo = 'false';
    });
    document.querySelectorAll('form[action]').forEach(f => {
      const u=new URL(f.action,location.href);
      if (u.origin !== location.origin || /(^|\/)(connect|oauth|auth|logout|signout|login|select|go)(\/|$)/.test(u.pathname)) f.dataset.turbo='false';
    });
    const wide = matchMedia('(min-width:900px)').matches;
    document.querySelectorAll('.crm-rec').forEach(a => {
      a.dataset.turboFrame = wide ? 'crm-person' : '_top';
      a.dataset.turboAction = 'advance';
    });
    document.querySelectorAll('form[action$="/crm/search"],form[action^="/admin/delete/"]').forEach(f => {
      // Search stays a POST: no names or emails in URLs, history, or cache keys.
      f.dataset.turboFrame = 'ws-content';
    });
    if (returnScroll) { const pos=returnScroll; returnScroll=null; requestAnimationFrame(() => scrollTo(...pos)); }
    busy = false; dirty = restoreForms(); announce(dirty?'Unsaved edits restored. Review and save when ready.':'');
  }
  if (window.Turbo) {
    Turbo.session.drive = false; // Pages opt in via body[data-turbo]. OAuth is not a workspace visit.
    Turbo.config.drive.progressBarDelay = 100;
  }
  document.addEventListener('turbo:load', initialize);
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('turbo:before-visit', e => {
    if (dirty && !confirm('You have unsaved changes. Leave this view?')) { e.preventDefault(); returnScroll=null; return; }
    scrollPositions.set(location.href,[scrollX,scrollY]);
    if (scrollPositions.size>32) scrollPositions.delete(scrollPositions.keys().next().value);
    dirty = false;
  });
  addEventListener('beforeunload', e => { if (dirty && !busy) { e.preventDefault(); e.returnValue=''; } });
  document.addEventListener('input', e => {
    if (e.target.closest('form[method="post"]') && !e.target.closest('form[action$="/crm/search"]')) dirty=true;
  });
  // 2026-09-09: choosing an account on the connect form marked the page dirty,
  // and submitting it natively left `dirty` set, so the browser warned about
  // unsaved changes at the exact moment the changes were being saved. A
  // submission IS the save. Abandoned edits keep their protection, because
  // only a real submit clears the flag, and a submission that comes back
  // unsuccessful sets it again below.
  document.addEventListener('submit', e => {
    const f = e.target;
    if (f && f.tagName === 'FORM' && (f.method || '').toLowerCase() === 'post') {
      dirty = false; busy = true;
    }
  }, true);
  document.addEventListener('turbo:before-fetch-request', e => {
    e.detail.fetchOptions.headers['X-September-Navigation'] = 'continuous';
    busy = true; announce('Loading…');
  });
  document.addEventListener('turbo:fetch-request-error', e => {
    e.preventDefault(); busy=false; returnScroll=null;
    if(e.detail.error && typeof e.detail.error === 'object') handledTransportErrors.add(e.detail.error);
    announce('Could not load this view. Your current view is still here. Try again.');
  });
  addEventListener('unhandledrejection', e => {
    // Turbo rethrows a failed request even after the error event was handled.
    // Only suppress that exact, already reported transport error.
    if (handledTransportErrors.has(e.reason)) { e.preventDefault(); handledTransportErrors.delete(e.reason); }
    // A cancelled Turbo read is never a failure the person can act on, and
    // Turbo surfaces it as an unhandled rejection. Only a rejection the
    // vendored FetchResponse marked as its own cancelled read is quiet; an
    // AbortError from anywhere else, at any time, and any other error
    // whatever its message says, stays visible to the browser's error
    // reporting.
    else if(e.reason?.name==='AbortError' && e.reason.septemberCancelledRead===true) e.preventDefault();
  });
  document.addEventListener('turbo:submit-end', e => {
    busy=false;
    if (e.detail.success) { dirty=false; announce('Saved'); }
    else { dirty = true; announce('The request was not confirmed. Review the response before trying again.'); }
  });
  document.addEventListener('turbo:before-render', () => {
    closeInspector();
    // Back/Forward bypass before-visit. Keep unsaved text only in this page's
    // memory, never browser storage or Turbo's HTML snapshot cache.
    if(dirty) rememberDraft('forms', Array.from(document.forms)
      .filter(f=>f.method==='post' && !f.action.endsWith('/crm/search'))
      .map(f=>({action:f.action,id:f.id,fields:Array.from(f.elements)
        .filter(e=>e.name && !['hidden','file','password','submit','button'].includes(e.type))
        .map(e=>[e.name,Array.from(f.elements).filter(x=>x.name===e.name).indexOf(e),e.value,e.checked])})));
  });
  document.addEventListener('turbo:frame-load', e => {
    busy=false; announce('');
    if (e.target.id === 'crm-person') {
      document.getElementById('crm-panel')?.classList.remove('only-wide');
      document.querySelectorAll('.crm-rec').forEach(a => {
        const selected = a.href === e.target.src;
        selected ? a.setAttribute('aria-current','true') : a.removeAttribute('aria-current');
      });
      const h=e.target.querySelector('h2');
      if (h) { h.tabIndex=-1; h.focus({preventScroll:true}); }
    } else if (e.target.id === 'ws-content') initialize();
  });
  document.addEventListener('turbo:frame-missing', e => {
    e.preventDefault(); busy=false;
    // 2026-09-09: this said "your access may have expired" whatever went
    // wrong, so a server error read as a permission problem and sent the
    // reader to re-authenticate something that was never the cause.
    const st = e.detail.response.status;
    e.target.textContent = st === 401 || st === 403
      ? 'This view could not be opened. Your access may have expired. '
      : st >= 500 ? 'This section hit an error on the server. The rest of this page is unaffected. '
      : 'This section could not be loaded. ';
    const link=document.createElement('a'); link.href=e.detail.response.url; link.textContent=(e.detail.response.status>=500?'Try this section again':'Open the page to continue'); link.dataset.turbo='false'; e.target.append(link);
    announce('The requested view was unavailable.');
  });
  document.addEventListener('toggle', e => {
    if (e.target.matches('.cgd,.tile .rcpt') && e.target.open && !dialog) inspect(e.target);
  }, true);
  // Review counts filter the returned cards in place. One filter at a
  // time; pressing it again clears it. Cards are hidden, never removed,
  // and the count of shown cards is announced. Nothing is fetched.
  function reviewFilter(btn){
    const grid=document.querySelector('.cg-grid'); if(!grid) return;
    const key=btn.dataset.reviewFilter, on=btn.getAttribute('aria-pressed')!=='true';
    document.querySelectorAll('[data-review-filter]').forEach(b=>b.setAttribute('aria-pressed','false'));
    const cards=Array.from(grid.querySelectorAll('.cgd'));
    let shown=0;
    cards.forEach(c=>{
      let match=true;
      if(on){
        if(key==='evidence') match=!['refresh signal','not triggered'].includes(c.dataset.review);
        else if(key.startsWith('fresh:')){ const f=key.slice(6); match=c.dataset.review==='unavailable' && (f==='noread'?!['expired','unconfirmed'].includes(c.dataset.fresh):c.dataset.fresh===f); }
        else match=c.dataset.review===key;
      }
      c.hidden=!match; if(match) shown++;
      const fold=c.closest('.cgfold'); if(fold && match) fold.open=true;
    });
    let note=grid.parentElement.querySelector('.ws-filter-note');
    if(on){
      btn.setAttribute('aria-pressed','true');
      if(!note){ note=document.createElement('p'); note.className='ws-filter-note'; grid.before(note); }
      const label=(btn.querySelector('span')||btn).textContent.replace(/^\s*\d+\s*/,'').trim();
      note.textContent=`Showing ${shown} of ${cards.length} returned ads: ${label}. Press the count again to show all.`;
    } else if(note) note.remove();
    announce(on?`${shown} of ${cards.length} ads shown`:'All returned ads shown');
  }
  const pinStoreKey=()=>'ws-pins:'+(document.body.dataset.wsScope||'');
  function localPins(){ try{ const v=localStorage.getItem(pinStoreKey()); return v?JSON.parse(v):null; }catch(err){ return null; } }
  function applyPins(pins){
    if(!Array.isArray(pins)) return;
    document.querySelectorAll('.ws-item[data-plat]').forEach(it=>{ const on=pins.includes(it.dataset.plat); it.hidden=!on;
    });
    document.querySelectorAll('[data-pin]').forEach(b=>{
      const on=pins.includes(b.dataset.pin), label=b.dataset.label || b.dataset.pin;
      b.setAttribute('aria-pressed',on?'true':'false');
      b.setAttribute('aria-label',(on?'Unpin ':'Pin ')+label);
      b.title=(on?'Unpin ':'Pin ')+label+(on?' from the rail':' to the rail');
    });
  }
  async function togglePin(tab){
    if(pinRequest) return;
    const item=document.querySelector(`.ws-item[data-plat="${tab}"]`); if(!item) return;
    const on=item.hidden; const pins=Array.from(document.querySelectorAll('.ws-item[data-plat]')).filter(it=>it.dataset.plat===tab?on:!it.hidden).map(it=>it.dataset.plat);
    const url=document.querySelector('.ws-group')?.dataset.pinUrl;
    const label=item.querySelector('[data-pin]')?.dataset.label || tab;
    if(url){
      const request={controller:new AbortController(),scope:document.body.dataset.wsScope,rail:item.closest('.ws-rail')};
      pinRequest=request;
      document.querySelectorAll('[data-pin]').forEach(b=>b.disabled=true);
      announce('Saving your platform preference…');
      try{
        const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tab,pinned:on}),signal:request.controller.signal});
        if(!response.ok || response.redirected) throw new Error('Preference was not saved');
        const result=await response.json();
        if(result.saved!==true || !Array.isArray(result.pins)) throw new Error('Preference was not confirmed');
        if(pinRequest!==request || request.scope!==document.body.dataset.wsScope || !request.rail.isConnected) return;
        applyPins(result.pins);
        announce((on?'Pinned ':'Unpinned ')+label+(on?' to the rail.':' from the rail.'));
      }catch(error){
        if(pinRequest===request && request.scope===document.body.dataset.wsScope && error.name!=='AbortError') announce('Could not save the platform preference. Your rail is unchanged. Try again.');
      }finally{
        if(pinRequest===request){ pinRequest=null; document.querySelectorAll('[data-pin]').forEach(b=>b.disabled=false); }
      }
    } else {
      try{ localStorage.setItem(pinStoreKey(),JSON.stringify(pins)); }
      catch(error){ announce('This browser could not save your platform preference. Your rail is unchanged.'); return; }
      applyPins(pins);
      announce((on?'Pinned ':'Unpinned ')+label+(on?' to the rail in this browser.':' from the rail in this browser.'));
    }
  }
  function closeMobileMenu(restoreFocus=true){
    const rail=document.querySelector('.ws-rail'), trigger=rail?.querySelector('[data-ws-menu]');
    const wasOpen=rail?.classList.contains('ws-menu-open');
    rail?.classList.remove('ws-menu-open'); trigger?.setAttribute('aria-expanded','false');
    if(wasOpen && restoreFocus) trigger?.focus({preventScroll:true});
  }
  // Round 152a: the phone menu is a panel (its nav carries data-panel):
  // Escape and a tap outside it close it through panels.js, which asks here
  // and then returns focus to the menu button.
  document.addEventListener('sept:panel-close',e=>{ if(e.target.closest && e.target.closest('.ws-rail')) closeMobileMenu(false); });
  document.addEventListener('click', e => {
    if(e.button!==0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const menu=e.target.closest('[data-ws-menu]');
    if(menu){
      const rail=menu.closest('.ws-rail'), open=!rail.classList.contains('ws-menu-open');
      rail.classList.toggle('ws-menu-open',open); menu.setAttribute('aria-expanded',String(open)); return;
    }
    const f=e.target.closest('[data-review-filter]');
    if(f){ e.preventDefault(); reviewFilter(f); return; }
    // Round 485: the key events chart swaps with its table, both already in
    // the page (delegated, so it works after every Turbo visit).
    const kv=e.target.closest('[data-ke-view]');
    if(kv){
      const card=kv.closest('.ke-trend'), on=kv.getAttribute('aria-pressed')!=='true';
      const chart=card && card.querySelector('.ke-view-chart'), table=card && card.querySelector('.ke-view-table');
      if(!chart || !table) return;
      chart.hidden=on; table.hidden=!on;
      kv.setAttribute('aria-pressed',String(on)); kv.textContent=on?'Show as chart':'Show as table';
      return;
    }
    // A channel row's count opens or closes the source and medium rows
    // under it; the channel's own numbers stay whether or not they show.
    // A pin on a platform: the rail item shows or hides at once; the
    // preference is the person's own (their document when signed in,
    // this browser otherwise). Nothing about a client changes.
    const pin=e.target.closest('[data-pin]');
    if(pin){ e.preventDefault(); togglePin(pin.dataset.pin); return; }
    // The Budgets dialog and any other: a button names the dialog it opens.
    const od=e.target.closest('[data-open-dialog]');
    if(od){ e.preventDefault(); const dg=document.getElementById(od.dataset.openDialog); if(dg && dg.showModal) dg.showModal(); return; }
    const cd=e.target.closest('[data-close-dialog]');
    if(cd){ e.preventDefault(); const dg=cd.closest('dialog'); if(dg) dg.close(); return; }
    const t=e.target.closest('.ch-tog');
    if(t){ e.preventDefault(); const open=t.getAttribute('aria-expanded')!=='true'; t.setAttribute('aria-expanded',open?'true':'false');
      document.querySelectorAll(`[data-sub="${t.getAttribute('aria-controls')}"]`).forEach(r=>{ r.hidden=!open; }); return; }
    // A link that sets or clears one query parameter (ad set scope and the
    // like): attribute escaped server side, handled here, keeps every other
    // parameter on the URL and stays inside the running document.
    const q=e.target.closest('[data-qp-key]');
    if(q && typeof qp==='function'){ e.preventDefault(); qp(q.dataset.qpKey, q.dataset.qpValue===''?null:q.dataset.qpValue); return; }
    // Round 61 (Jefe): "whenever i click on something it take me back to the
    // top of the page ... it is across the board". Every control on these
    // pages is a server rendered link, which is what makes them work without
    // JavaScript, and a navigation starts at the top. But changing a date, a
    // comparison, a metric or a filter is not going somewhere else: it is
    // looking at the same place through a different lens, and being thrown
    // back to the top each time makes the controls hostile to use.
    //
    // So: a link that only rewrites the query string of the page you are
    // already on keeps your position. A link to a different page still starts
    // at the top, because that IS going somewhere else. Tab links keep their
    // own remembered position, which is the existing behaviour below.
    const lens=e.target.closest('a[href]');
    if(lens && !lens.hasAttribute('data-ws-tab') && !lens.target
       && lens.origin===location.origin
       && lens.pathname===location.pathname
       && lens.search!==location.search){
      returnScroll=[scrollX,scrollY];
    }
    const a=e.target.closest('a[data-ws-tab]');
    if(a) returnScroll=scrollPositions.get(a.href) || null;
    if (a && a.dataset.wsTab === activeTab() && a.pathname === location.pathname) {
      e.preventDefault(); if(activeTab()==='meta-manage')return; scrollTo({top:0, behavior:matchMedia('(prefers-reduced-motion:reduce)').matches?'auto':'smooth'});
    }
  });
  addEventListener('resize', () => {
    if(!matchMedia('(max-width:900px)').matches) closeMobileMenu(false);
    const wide=matchMedia('(min-width:900px)').matches;
    document.querySelectorAll('.crm-rec').forEach(a => a.dataset.turboFrame=wide?'crm-person':'_top');
  });
})();

// Round 8: the Google Ads rail entry carries its sub tabs. Hover or focus
// reveals them; the plus holds them open (touch has no hover). The rail is
// turbo-permanent, so this attaches once.
(function () {
  if (window.septSubToggle) return; window.septSubToggle = true;
  document.addEventListener('click', function (e) {
    const t = e.target.closest('[data-sub-toggle]');
    if (!t) return;
    const item = t.closest('.ws-item');
    const open = !item.classList.contains('open');
    item.classList.toggle('open', open);
    t.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
})();

// Round 124: a follow up (loops.py) opens in a drawer over the page that
// shows it, so the report underneath keeps its dates, filters and scroll. The
// drawer is a Turbo frame: a decision posts inside it and only the drawer
// changes. Closing it returns focus to the button that opened it, and that
// button's state chip follows the drawer's. Without JavaScript the link opens
// the follow up's own page.
(function () {
  if (window.septLoops) return; window.septLoops = true;
  let opener = null, dialog = null;
  function close() {
    if (!dialog) return;
    const d = dialog; dialog = null;
    try { d.close(); } catch (err) { /* already closed */ }
    d.remove();
    if (opener && opener.isConnected) opener.focus({preventScroll: true});
    opener = null;
  }
  document.addEventListener('click', e => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest('a.lp-open[data-loop]');
    if (!a || !window.HTMLDialogElement || a.closest('.lp-dialog')) return;
    e.preventDefault();
    close();
    opener = a;
    dialog = document.createElement('dialog');
    dialog.className = 'ws-inspector lp-dialog';
    // Turbo handles the drawer's own form even on a page that turns Turbo
    // Drive off (the nearest data-turbo wins), so a decision stays inside it.
    dialog.dataset.turbo = 'true';
    dialog.setAttribute('aria-label', a.dataset.loopTitle || 'Follow up');
    const head = document.createElement('div'); head.className = 'ws-inspector-head';
    const title = document.createElement('h2'); title.textContent = 'Follow up';
    const btn = document.createElement('button'); btn.type = 'button'; btn.dataset.close = '';
    btn.textContent = 'Close'; btn.addEventListener('click', close);
    head.append(title, btn);
    const frame = document.createElement('turbo-frame');
    frame.id = 'loop-' + a.dataset.loop;
    const note = document.createElement('p'); note.className = 'lp-meta lp'; note.textContent = 'Loading the follow up…';
    frame.append(note);
    frame.setAttribute('src', a.href);
    dialog.append(head, frame); document.body.append(dialog);
    dialog.addEventListener('cancel', ev => { ev.preventDefault(); close(); });
    dialog.addEventListener('click', ev => { if (ev.target === dialog) close(); });
    dialog.showModal(); btn.focus();
  });
  document.addEventListener('turbo:frame-load', e => {
    if (!dialog || !e.target.id || !e.target.id.startsWith('loop-')) return;
    const chip = e.target.querySelector('.lp-head .lp-chip');
    const mine = opener && opener.querySelector('.lp-chip');
    if (chip && mine) { mine.className = chip.className; mine.textContent = chip.textContent; }
    const msg = e.target.querySelector('.lp-msg');
    if (msg && window.September) window.September.announce(msg.textContent);
  });
  document.addEventListener('turbo:before-render', close);
})();

/* Round 130 (Jefe: "i need to be able to drag and change the position of
   them"). Each client rail item is a block with a grip: drag it (mouse,
   pen or touch) or focus the grip and press the up and down arrows. The
   platforms inside Platforms move among themselves. A signed in person's
   order is saved to their account and used on every client; with nobody
   signed in it is kept in this browser. Nobody else's rail changes. */
(function () {
  if (window.__railOrderBound) return;
  const doc = window.document;
  if (!doc || typeof doc.querySelector !== 'function' || typeof doc.addEventListener !== 'function') return;
  window.__railOrderBound = true;
  const KEY = 'ws-rail-order';
  const say = m => { const s = doc.getElementById('ws-status'); if (s) s.textContent = m; };
  const blocksIn = list => Array.from(list.children).filter(c => c.classList && c.classList.contains('ws-block'));
  const keyOf = b => b.dataset.railKey;
  const labelOf = b => {
    const g = b.querySelector('[data-rail-grip]');
    return g ? g.getAttribute('aria-label').replace(/^Move /, '') : keyOf(b);
  };
  const listOf = b => (b.parentElement && b.parentElement.matches('[data-rail-list]')) ? b.parentElement : null;
  const top = () => doc.querySelector('[data-rail-list="top"]');
  function order() {
    const t = top(), p = doc.querySelector('[data-rail-list="platforms"]');
    return {top: t ? blocksIn(t).map(keyOf) : [], platforms: p ? blocksIn(p).map(keyOf) : []};
  }
  function apply(list, keys) {
    if (!list || !Array.isArray(keys)) return;
    const bs = blocksIn(list), by = {};
    bs.forEach(b => { by[keyOf(b)] = b; });
    const placed = keys.filter(k => by[k]);
    placed.map(k => by[k]).concat(bs.filter(b => placed.indexOf(keyOf(b)) < 0)).forEach(b => list.appendChild(b));
  }
  function applyLocal() {
    const t = top();
    if (!t || t.dataset.orderUrl) return;
    let o = null;
    try { o = JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { o = null; }
    if (!o) return;
    apply(t, o.top);
    apply(doc.querySelector('[data-rail-list="platforms"]'), o.platforms);
  }
  let request = 0;
  async function save(label) {
    const t = top();
    if (!t) return;
    const o = order(), url = t.dataset.orderUrl, mine = ++request;
    if (!url) {
      try { localStorage.setItem(KEY, JSON.stringify(o)); say(label + ' moved. This browser keeps the order.'); }
      catch (e) { say('This browser could not keep the new order; it stays until you leave the page.'); }
      return;
    }
    try {
      const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(o),
                                  credentials: 'same-origin'});
      if (!r.ok || r.redirected) throw new Error('not saved');
      const j = await r.json();
      if (j.saved !== true) throw new Error('not confirmed');
      if (mine === request) say(label + ' moved. Your rail keeps this order on every client.');
    } catch (e) {
      if (mine === request) say('The new order could not be saved; it stays until you leave the page.');
    }
  }
  let drag = null;
  doc.addEventListener('pointerdown', e => {
    const g = e.target.closest && e.target.closest('[data-rail-grip]');
    if (!g || e.button !== 0) return;
    const b = g.closest('.ws-block'), list = b && listOf(b);
    if (!list) return;
    e.preventDefault();
    try { g.setPointerCapture(e.pointerId); } catch (err) { /* synthetic events */ }
    drag = {b, list, id: e.pointerId, before: blocksIn(list).map(keyOf).join()};
    b.classList.add('ws-dragging');
    doc.body.classList.add('ws-rail-dragging');
  });
  doc.addEventListener('pointermove', e => {
    if (!drag || e.pointerId !== drag.id) return;
    let target = null;
    for (const s of blocksIn(drag.list)) {
      if (s === drag.b) continue;
      const r = s.getBoundingClientRect();
      if (e.clientY < r.top + r.height / 2) { target = s; break; }
    }
    if (target) { if (target !== drag.b.nextElementSibling) drag.list.insertBefore(drag.b, target); }
    else if (drag.list.lastElementChild !== drag.b) drag.list.appendChild(drag.b);
  });
  const end = e => {
    if (!drag || e.pointerId !== drag.id) return;
    const d = drag;
    drag = null;
    d.b.classList.remove('ws-dragging');
    doc.body.classList.remove('ws-rail-dragging');
    if (blocksIn(d.list).map(keyOf).join() !== d.before) save(labelOf(d.b));
  };
  doc.addEventListener('pointerup', end);
  doc.addEventListener('pointercancel', end);
  doc.addEventListener('keydown', e => {
    const g = e.target.closest && e.target.closest('[data-rail-grip]');
    if (!g || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
    const b = g.closest('.ws-block'), list = b && listOf(b);
    if (!list) return;
    e.preventDefault();
    // A platform that is not pinned stays in the markup, hidden; the keys
    // step over it so every press moves the item past one the person sees.
    const shown = x => x === b || !Array.from(x.children).some(c => c.classList.contains('ws-item') && c.hidden);
    const bs = blocksIn(list).filter(shown), i = bs.indexOf(b), j = e.key === 'ArrowUp' ? i - 1 : i + 1;
    if (j < 0 || j >= bs.length) { say(labelOf(b) + (j < 0 ? ' is first.' : ' is last.')); return; }
    if (e.key === 'ArrowUp') list.insertBefore(b, bs[j]); else list.insertBefore(b, bs[j].nextElementSibling);
    g.focus();
    save(labelOf(b));
  });
  doc.addEventListener('click', e => { if (e.target.closest && e.target.closest('[data-rail-grip]')) e.preventDefault(); });
  if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', applyLocal); else applyLocal();
  doc.addEventListener('turbo:load', applyLocal);
})();

/* Round 130 (Jefe: "when i hover over these charts nothing appears"). One
   hover layer for every chart that carries data-hover (portal/workspace.py
   chart_hover): the nearest day to the pointer gets a guide line, a marker
   on the line (and on the prior window's line when there is one) and a card
   with the day, the value, the prior window's value and any change logged
   that day. The charts' own titles stay for a browser with no script; here
   they are taken out so two tooltips never show at once. The daily values
   tables under each chart remain the way to read the days by keyboard. */
(function () {
  if (window.__chartHoverBound) return;
  const doc = window.document;
  if (!doc || typeof doc.querySelector !== 'function' || typeof doc.addEventListener !== 'function') return;
  window.__chartHoverBound = true;
  const NS = 'http://www.w3.org/2000/svg';
  let tip = null, on = null;
  function read(svg) {
    if (svg.__hover === undefined) {
      try { svg.__hover = JSON.parse(svg.getAttribute('data-hover') || 'null'); } catch (e) { svg.__hover = null; }
      Array.from(svg.querySelectorAll('title')).forEach(t => t.parentNode && t.parentNode.removeChild(t));
    }
    return svg.__hover;
  }
  function geom(svg) {
    const vb = String(svg.getAttribute('viewBox') || '').trim().split(/[\s,]+/).map(Number);
    const r = svg.getBoundingClientRect();
    if (vb.length !== 4 || !(vb[2] > 0) || !(vb[3] > 0) || !r.width || !r.height) return null;
    const stretch = String(svg.getAttribute('preserveAspectRatio') || '').trim() === 'none';
    const sx = r.width / vb[2], sy = r.height / vb[3], s = Math.min(sx, sy);
    const kx = stretch ? sx : s, ky = stretch ? sy : s;
    const ox = r.left + (stretch ? 0 : (r.width - vb[2] * s) / 2) - vb[0] * kx;
    const oy = r.top + (stretch ? 0 : (r.height - vb[3] * s) / 2) - vb[1] * ky;
    return {toX: cx => (cx - ox) / kx, x: v => ox + v * kx, y: v => oy + v * ky};
  }
  function el(name, attrs) {
    const n = doc.createElementNS(NS, name);
    Object.keys(attrs).forEach(k => n.setAttribute(k, attrs[k]));
    return n;
  }
  function layer(svg, h) {
    if (svg.__layer && svg.__layer.parentNode === svg) return svg.__layer;
    const g = el('g', {'class': 'gx-hover', 'aria-hidden': 'true'});
    g.appendChild(el('line', {'class': 'gx-guide', y1: h.t, y2: h.b}));
    g.appendChild(el('circle', {'class': 'gx-pri', r: 4}));
    const dot = el('circle', {'class': 'gx-dot', r: 5.5});
    dot.style.fill = h.c || 'var(--accent)';
    g.appendChild(dot);
    svg.appendChild(g);
    svg.__layer = g;
    return g;
  }
  function card() {
    if (!tip || !doc.body.contains(tip)) {
      tip = doc.createElement('div');
      tip.className = 'ttip gx-tip';
      tip.setAttribute('aria-hidden', 'true');
      tip.hidden = true;
      doc.body.appendChild(tip);
    }
    return tip;
  }
  function line(text, cls) {
    const s = doc.createElement('span');
    if (cls) s.className = cls;
    s.textContent = text;
    return s;
  }
  function hide() {
    if (on && on.__layer) on.__layer.setAttribute('visibility', 'hidden');
    on = null;
    if (tip) tip.hidden = true;
  }
  function show(svg, clientX) {
    const h = read(svg);
    if (!h || !Array.isArray(h.p) || !h.p.length) return;
    const g = geom(svg);
    if (!g) return;
    if (on && on !== svg) hide();
    const vx = g.toX(clientX);
    let best = 0;
    for (let i = 1; i < h.p.length; i++) if (Math.abs(h.p[i].x - vx) < Math.abs(h.p[best].x - vx)) best = i;
    const p = h.p[best], L = layer(svg, h);
    L.setAttribute('visibility', 'visible');
    const [guide, pri, dot] = L.children;
    guide.setAttribute('x1', p.x); guide.setAttribute('x2', p.x);
    const hasY = typeof p.y === 'number', hasPy = typeof p.py === 'number';
    dot.setAttribute('visibility', hasY ? 'visible' : 'hidden');
    if (hasY) { dot.setAttribute('cx', p.x); dot.setAttribute('cy', p.y); }
    pri.setAttribute('visibility', hasPy ? 'visible' : 'hidden');
    if (hasPy) { pri.setAttribute('cx', p.x); pri.setAttribute('cy', p.py); }
    on = svg;
    const t = card();
    t.textContent = '';
    t.appendChild(line(p.d, 'gx-day'));
    t.appendChild(line((h.l ? h.l + ': ' : '') + p.v, hasY ? 'gx-val' : 'gx-val gx-none'));
    if (p.pv) t.appendChild(line((h.pl || 'Prior window') + (p.pd ? ' (' + p.pd + ')' : '') + ': ' + p.pv, 'gx-prior'));
    (p.n || []).forEach(n => t.appendChild(line('Change logged: ' + n, 'gx-note')));
    t.hidden = false;
    const px = g.x(p.x), py = g.y(hasY ? p.y : (h.t + h.b) / 2);
    const w = t.offsetWidth || 180, ht = t.offsetHeight || 60;
    const vw = window.innerWidth || doc.documentElement.clientWidth || 1024;
    let left = px + 14;
    if (left + w > vw - 8) left = px - 14 - w;
    let top = py - ht - 12;
    if (top < 8) top = py + 16;
    t.style.left = Math.max(8, left) + 'px';
    t.style.top = top + 'px';
  }
  function at(e) {
    const svg = e.target && e.target.closest ? e.target.closest('svg[data-hover]') : null;
    if (svg) show(svg, e.clientX); else if (on) hide();
  }
  doc.addEventListener('pointermove', at, {passive: true});
  doc.addEventListener('pointerdown', at, {passive: true});
  // Leaving the chart (a capture listener sees every element's leave; only
  // the chart's own counts) or the window hides the card.
  doc.addEventListener('pointerleave', e => { if (on && e.target === on) hide(); }, true);
  doc.addEventListener('pointerout', e => { if (on && !e.relatedTarget) hide(); }, true);
  window.addEventListener('scroll', () => { if (on) hide(); }, {passive: true});
  doc.addEventListener('turbo:before-render', hide);
})();

/* Round 142 (Jefe: "an option where i can collapse the main column then hover
   back over there if i want it to show again"). The rail folds to an edge.
   Round 162 (Jefe: "I only know it is there if I hover, but I want the option
   to click to hide it or click to make it appear"). A click is the control:
   the Menu button at the top of the page and the fold button in the rail
   show or hide it, and a click on the edge shows it and keeps it open. The
   choice is kept by this browser (localStorage, and a page still works when
   the browser refuses to keep it) and, signed in, as one preference under a
   version check (never the rail order or pins). Hovering the edge still
   peeks after a short pause; the peek stays while the pointer or focus is
   inside, and Escape or a click outside ends it. Folded contents leave the
   tab order. "[" toggles it, except while typing. A first visit is open.
   On a phone the rail's own Menu opens the menu over the page (a shared
   panel: Close, Escape and a tap outside close it). Every listener is on the
   document and bound once, so Turbo visits never add another. */
(() => {
  if (window.SeptemberRailFold) return;
  const doc = document, KEY = 'sept-rail-folded', PEEK_DELAY = 300;
  // A document without the DOM's query and event methods (a test harness)
  // has no rail to fold.
  if (!doc || typeof doc.querySelector !== 'function' || typeof doc.addEventListener !== 'function') return;
  const wide = () => !window.matchMedia || window.matchMedia('(min-width: 901px)').matches;
  const rail = () => doc.querySelector('.ws-rail');
  const nav = r => r && r.querySelector('nav');
  const WORDS = {true: 'Show the menu', false: 'Hide the menu'};
  // Round 250: folded, the client view's rail is a 64px strip whose items
  // stay usable (the admin sidebar keeps its edge, phones their menu).
  const strip = r => wide() && !r.classList.contains('ws-admin');
  let leaveTimer = null, peekTimer = null, stripTimer = null, saving = 0;
  function say(msg) { const s = doc.getElementById('ws-status'); if (s) s.textContent = msg; }
  function readLocal() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function writeLocal(folded) {
    try { localStorage.setItem(KEY, folded ? '1' : '0'); return true; } catch (e) { return false; }
  }
  function inertness(r) {
    const folded = r.classList.contains('ws-folded') && !r.classList.contains('ws-peek') && wide() && !strip(r);
    Array.from(r.children).forEach(el => {
      if (el.matches('.ws-edge')) return;
      if (folded) el.setAttribute('inert', ''); else el.removeAttribute('inert');
    });
    const edge = r.querySelector('[data-ws-edge]');
    if (edge) edge.setAttribute('aria-expanded', String(r.classList.contains('ws-peek')));
  }
  function label(r) {
    const folded = r.classList.contains('ws-folded'), text = WORDS[folded];
    const b = r.querySelector('[data-ws-fold]');
    if (b) {
      b.setAttribute('aria-expanded', String(!folded));
      b.setAttribute('aria-label', text);
      b.title = text + ' ([)';
      b.firstElementChild && (b.firstElementChild.textContent = folded ? '›' : '‹');
    }
    // The Menu button at the top is drawn again on every visit; the rail is
    // kept (data-turbo-permanent), so the rail says what the button shows.
    const id = nav(r) && nav(r).id;
    doc.querySelectorAll('[data-ws-rail-toggle]').forEach(t => {
      if (id) t.setAttribute('aria-controls', id);
      t.setAttribute('aria-expanded', String(!folded));
      t.title = text;
    });
  }
  function peek(r, on) {
    if (!r || !r.classList.contains('ws-folded')) return;
    r.classList.toggle('ws-peek', !!on);
    // QA-162-1: a peek slides out under the top bar (which stays above it),
    // so Menu at the top is never covered by the rail it controls.
    const head = doc.querySelector('body > header');
    const below = on && !strip(r) && head && head.getBoundingClientRect ? Math.max(0, Math.round(head.getBoundingClientRect().bottom)) : 0;
    r.style.top = below ? below + 'px' : '';
    inertness(r);
  }
  function set(r, folded, why) {
    clearTimeout(peekTimer); clearTimeout(stripTimer); stripTimer = null;
    r.classList.toggle('ws-folded', folded);
    r.classList.remove('ws-peek');
    r.style.top = '';
    label(r); inertness(r);
    if (why) save(r, folded);
  }
  async function save(r, folded) {
    const kept = writeLocal(folded), url = r.dataset.foldUrl;
    if (!url) {
      say(kept ? (folded ? 'Menu hidden. Menu, at the top, shows it again.' : 'Menu shown. This browser keeps it open.')
               : (folded ? 'Menu hidden on this page.' : 'Menu shown on this page.'));
      return;
    }
    const mine = ++saving, seen = parseInt(r.dataset.foldV || '0', 10);
    try {
      const res = await fetch(url, {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({folded: folded, v: seen})});
      const j = await res.json().catch(() => ({}));
      if (mine !== saving) return;
      if (typeof j.v === 'number') r.dataset.foldV = String(j.v);
      if (res.status === 409 && typeof j.folded === 'boolean') {
        // Another tab saved first: its choice stands, and this one says so.
        set(r, j.folded, false); writeLocal(j.folded);
        say('Your menu was changed in another tab; that choice is kept.');
        return;
      }
      if (!res.ok || j.saved !== true) throw new Error('not saved');
      say(folded ? 'Menu hidden. Menu, at the top, shows it again.' : 'Menu shown.');
    } catch (e) {
      if (mine === saving) say(kept ? 'Menu choice kept in this browser.' : 'The menu choice could not be saved; it stays until you leave the page.');
    }
  }
  function closePhone(r) {
    const m = r.querySelector('[data-ws-menu]');
    r.classList.remove('ws-menu-open');
    if (m) m.setAttribute('aria-expanded', 'false');
  }
  function toggle(r, e) {
    if (wide()) { set(r, !r.classList.contains('ws-folded'), true); return; }
    // A phone: the menu opens over the page, as the rail's own Menu opens it
    // (its opener stays the rail's Menu, so Close, Escape and a tap outside
    // close it and focus goes back there). The press that opens it is not
    // a tap outside it, so it goes no further.
    const m = r.querySelector('[data-ws-menu]');
    if (!m) return;
    const open = !r.classList.contains('ws-menu-open');
    r.classList.toggle('ws-menu-open', open);
    m.setAttribute('aria-expanded', String(open));
    if (e) e.stopImmediatePropagation();
  }
  function applyLocal() {
    const r = rail();
    if (!r) return;
    // Each rail the server draws takes this browser's choice once; a rail
    // Turbo keeps across visits already shows it.
    // QA-162-2: a choice the server drew (a signed in person's saved one)
    // is the newest; this browser copies it. Only with none does this
    // browser's own choice apply.
    if (!r.dataset.foldApplied) {
      if (r.dataset.foldStored === '1') writeLocal(r.classList.contains('ws-folded'));
      else {
        const v = readLocal();
        if (v === '1' || v === '0') set(r, v === '1', false);
      }
      r.dataset.foldApplied = '1';
    }
    label(r); inertness(r);
  }
  doc.addEventListener('click', e => {
    const r = rail();
    if (!r) return;
    const t = e.target.closest && e.target.closest('[data-ws-rail-toggle]');
    if (t) { e.preventDefault(); toggle(r, e); return; }
    // QA-162-5: any link in the open phone menu closes it, the page it is
    // on included (the link itself goes on as usual).
    if (r.classList.contains('ws-menu-open') && e.target.closest && e.target.closest('nav a') && r.contains(e.target)) {
      closePhone(r);
    }
    const fold = e.target.closest && e.target.closest('[data-ws-fold]');
    if (fold) { e.preventDefault(); set(r, !r.classList.contains('ws-folded'), true); return; }
    const edge = e.target.closest && e.target.closest('[data-ws-edge]');
    if (edge) {
      e.preventDefault();
      set(r, false, true);
      const n = nav(r); const a = n && n.querySelector('a'); a && a.focus({preventScroll: true});
      return;
    }
    if (r.classList.contains('ws-peek') && !r.contains(e.target)) peek(r, false);
  });
  doc.addEventListener('pointerover', e => {
    const r = rail();
    if (!r || !wide() || e.pointerType === 'touch') return;
    if (e.target.closest && e.target.closest('[data-ws-rail-toggle]')) { clearTimeout(peekTimer); return; }
    if (e.target.closest && e.target.closest('[data-ws-edge]')) {
      clearTimeout(leaveTimer); clearTimeout(peekTimer);
      peekTimer = setTimeout(() => peek(r, true), PEEK_DELAY);
    } else if (r.contains(e.target)) {
      clearTimeout(leaveTimer);
      // Round 250: hovering the folded strip shows the full column (the fold
      // arrow itself is a click, so it never peeks).
      if (e.target.closest && e.target.closest('[data-ws-fold]')) { clearTimeout(stripTimer); stripTimer = null; }
      else if (strip(r) && r.classList.contains('ws-folded') && !r.classList.contains('ws-peek') && !stripTimer) {
        stripTimer = setTimeout(() => { stripTimer = null; peek(r, true); }, PEEK_DELAY);
      }
    }
  });
  doc.addEventListener('pointerout', e => {
    const r = rail();
    if (!r || e.pointerType === 'touch') return;
    if (e.target.closest && e.target.closest('[data-ws-edge]') && !r.classList.contains('ws-peek')
        && !(e.relatedTarget && e.relatedTarget.closest && e.relatedTarget.closest('[data-ws-edge]'))) clearTimeout(peekTimer);
    if (!r.contains(e.relatedTarget)) { clearTimeout(stripTimer); stripTimer = null; }
    if (!r.classList.contains('ws-peek')) return;
    if (r.contains(e.relatedTarget)) return;
    clearTimeout(leaveTimer);
    // Round 250: the fold arrow, just pressed, does not hold the strip open.
    leaveTimer = setTimeout(() => { const a = doc.activeElement;
      if (!r.contains(a) || (strip(r) && a && a.matches && a.matches('[data-ws-fold]'))) peek(r, false); }, 280);
  });
  doc.addEventListener('focusin', e => {
    const r = rail();
    if (!r) return;
    // Pressing Menu focuses it: its click decides, so a peek waits for it.
    if (e.target.closest && e.target.closest('[data-ws-edge], [data-ws-rail-toggle]')) return;
    if (r.classList.contains('ws-peek') && !r.contains(e.target)) peek(r, false);
    // Round 250: a keyboard in the folded strip sees the names too.
    else if (strip(r) && r.classList.contains('ws-folded') && r.contains(e.target)
             && !(e.target.closest && e.target.closest('[data-ws-fold]'))) peek(r, true);
  });
  doc.addEventListener('keydown', e => {
    const r = rail();
    if (!r) return;
    // QA-162-3: while the phone menu is open over the page, Tab and Shift
    // Tab go round its own controls (Menu, then the menu) and never behind it.
    if (e.key === 'Tab' && !wide() && r.classList.contains('ws-menu-open')) {
      const n = nav(r), m = r.querySelector('[data-ws-menu]');
      const list = [m].concat(Array.from(n ? n.querySelectorAll('a[href], button:not([disabled]), summary, input, select') : []))
        .filter(x => x && !x.closest('[hidden]') && !(x.closest('details:not([open])') && !x.matches('summary')));
      const i = list.indexOf(doc.activeElement);
      const next = e.shiftKey ? (i <= 0 ? list[list.length - 1] : list[i - 1]) : (i === -1 || i === list.length - 1 ? list[0] : list[i + 1]);
      e.preventDefault(); next.focus({preventScroll: true});
      return;
    }
    if (!wide()) return;
    if (e.key === 'Escape' && r.classList.contains('ws-peek')) {
      peek(r, false);
      const edge = r.querySelector('[data-ws-edge]'); edge && edge.focus({preventScroll: true});
      return;
    }
    if (e.key !== '[' || e.ctrlKey || e.metaKey || e.altKey) return;
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    if (doc.querySelector('dialog[open]')) return;
    e.preventDefault();
    set(r, !r.classList.contains('ws-folded'), true);
  });
  // Round 250: the switcher opened from the folded strip opens over the full column.
  doc.addEventListener('toggle', e => {
    const r = rail(), d = e.target;
    if (r && d && d.matches && d.matches('details.ws-sw') && d.open && strip(r) && r.contains(d)) peek(r, true);
  }, true);
  // A pending peek never outlives the page it was for.
  doc.addEventListener('turbo:before-render', () => { clearTimeout(peekTimer); clearTimeout(stripTimer); stripTimer = null; clearTimeout(leaveTimer); });
  if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', applyLocal); else applyLocal();
  doc.addEventListener('turbo:load', applyLocal);
  if (typeof window.addEventListener === 'function') {
    window.addEventListener('resize', () => { const r = rail(); r && inertness(r); });
  }
  window.SeptemberRailFold = {set: (folded) => { const r = rail(); r && set(r, !!folded, true); }};
})();
/* Round 247 (Jefe, Option 1, round B): the platform switcher. The server
   draws it as a native disclosure of plain links, so it works without this;
   here it gains a search box, aria-expanded on its button, Escape and a click
   outside to close it (focus back on the button), and the arrow keys between
   rows. Nothing is stored and nothing leaves the page. */
(function () {
  const doc = document;
  const all = () => (doc.querySelectorAll ? Array.from(doc.querySelectorAll('details[data-ws-switch]')) : []);
  const btn = d => d.querySelector(':scope > summary');
  const rows = d => Array.from(d.querySelectorAll('[data-ws-switch-search], a[data-ws-switch-row], a[data-ws-switch-connect]'))
    .filter(x => !x.hidden && !x.closest('[hidden]'));
  function filter(d, text) {
    const q = String(text || '').trim().toLowerCase();
    let shown = 0;
    d.querySelectorAll('[data-ws-switch-group]').forEach(g => {
      let n = 0;
      g.querySelectorAll('a[data-ws-switch-row]').forEach(a => {
        const on = !q || (a.dataset.name || '').includes(q);
        a.parentElement.hidden = !on; if (on) n++;
      });
      g.hidden = n === 0; shown += n;
    });
    const none = d.querySelector('[data-ws-switch-none]'); if (none) none.hidden = shown > 0;
  }
  function shut(d, focus) {
    if (!d.open) return;
    d.open = false; sync(d);
    if (focus) { const b = btn(d); b && b.focus({preventScroll: true}); }
  }
  function sync(d) {
    const b = btn(d); if (b) b.setAttribute('aria-expanded', String(d.open));
    if (!d.open) { const s = d.querySelector('[data-ws-switch-search]'); if (s) s.value = ''; filter(d, ''); }
  }
  function enhance() {
    all().forEach(d => {
      const s = d.querySelector('[data-ws-switch-search]'); if (s) s.hidden = false;
      // The rail stays between a platform's pages: each visit lands closed.
      if (d.open) d.open = false;
      sync(d);
    });
  }
  doc.addEventListener('toggle', e => {
    const d = e.target;
    if (!(d && d.matches && d.matches('details[data-ws-switch]'))) return;
    sync(d);
    if (d.open) { const s = d.querySelector('[data-ws-switch-search]'); (s && !s.hidden ? s : rows(d)[0])?.focus({preventScroll: true}); }
  }, true);
  doc.addEventListener('input', e => {
    const s = e.target.closest && e.target.closest('[data-ws-switch-search]');
    if (s) filter(s.closest('details[data-ws-switch]'), s.value);
  });
  // Capture, so the phone menu (panels.js) keeps open while only the list closes.
  doc.addEventListener('keydown', e => {
    const d = all().find(x => x.open && x.contains(doc.activeElement)) || (e.key === 'Escape' && all().find(x => x.open));
    if (!d) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); shut(d, true); return; }
    const list = rows(d), i = list.indexOf(doc.activeElement);
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const n = e.key === 'ArrowDown' ? (i < 0 || i === list.length - 1 ? 0 : i + 1) : (i <= 0 ? list.length - 1 : i - 1);
      list[n] && list[n].focus({preventScroll: true});
    } else if (e.key === 'Home' || e.key === 'End') {
      if (doc.activeElement && doc.activeElement.matches('[data-ws-switch-search]')) return;
      e.preventDefault(); (e.key === 'Home' ? list[0] : list[list.length - 1])?.focus({preventScroll: true});
    } else if (e.key === 'Enter' && doc.activeElement && doc.activeElement.matches('[data-ws-switch-search]')) {
      const first = list.find(x => x.matches('a[data-ws-switch-row]'));
      if (first) { e.preventDefault(); first.click(); }
    }
  }, true);
  doc.addEventListener('click', e => {
    const t = e.target;
    all().forEach(d => {
      if (!d.open || d.contains(t)) return;
      // Focus goes back to the button unless the click put it somewhere itself.
      shut(d, !(t && t.closest && t.closest('a[href],button,input,select,textarea,summary,[tabindex]')));
    });
  }, true);
  doc.addEventListener('turbo:load', enhance);
  if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', enhance); else enhance();
})();
