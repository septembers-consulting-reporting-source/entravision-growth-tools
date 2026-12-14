/* One small, disposable enhancement over server-rendered evidence. No report cache. */
(() => {
  if (window.SeptemberExperience) return;
  window.SeptemberExperience = true;
  const ORDER = ['metrics', 'map', 'channels', 'sources'];
  let current = null;
  const reduceMotion = () => matchMedia('(prefers-reduced-motion:reduce)').matches;
  const preferenceKey = () => 'september:measurement-layout:v1:' + (document.body.dataset.wsScope || 'anonymous');
  function say(root, message) {
    const live=root.querySelector('.ex-live'); if(live) live.textContent=message;
  }
  function dispose() {
    current?.observer?.disconnect();
    if(current?.frame) cancelAnimationFrame(current.frame);
    current=null;
  }
  function updateOrderButtons(root) {
    const sections=Array.from(root.querySelector('.ex-sections').children);
    sections.forEach((section,index)=>{
      section.querySelector('[data-ex-move=up]').disabled=index===0;
      section.querySelector('[data-ex-move=down]').disabled=index===sections.length-1;
    });
  }
  function applyOrder(root, order) {
    const holder=root.querySelector('.ex-sections');
    const sections=new Map(Array.from(holder.children).map(s=>[s.dataset.exSection,s]));
    [...new Set([...order,...ORDER])].forEach(id=>{ if(sections.has(id)) holder.append(sections.get(id)); });
    updateOrderButtons(root);
  }
  function saveOrder(root) {
    const order=Array.from(root.querySelector('.ex-sections').children).map(s=>s.dataset.exSection);
    try { localStorage.setItem(preferenceKey(),JSON.stringify(order)); return true; }
    catch(error) { say(root,'The section moved for this visit. Browser storage is unavailable, so the order could not be saved.'); return false; }
  }
  function drawEdges(state) {
    if(!state?.root.isConnected || state.root.dataset.exView==='list') return;
    const scene=state.root.querySelector('.ex-scene');
    scene.querySelectorAll('[data-ex-edge-from]').forEach(path=>{
      const from=scene.querySelector(`[data-ex-stage="${path.dataset.exEdgeFrom}"]`);
      const to=scene.querySelector(`[data-ex-stage="${path.dataset.exEdgeTo}"]`);
      if(!from || !to) return;
      const forward=to.offsetLeft>=from.offsetLeft;
      const x1=from.offsetLeft+(forward?from.offsetWidth:0), y1=from.offsetTop+from.offsetHeight/2;
      const x2=to.offsetLeft+(forward?0:to.offsetWidth), y2=to.offsetTop+to.offsetHeight/2;
      const bend=Math.max(25,Math.abs(x2-x1)/2);
      path.setAttribute('d',`M ${x1} ${y1} C ${x1+(forward?bend:-bend)} ${y1}, ${x2-(forward?bend:-bend)} ${y2}, ${x2} ${y2}`);
    });
  }
  function setZoom(state, zoom) {
    const scene=state.root.querySelector('.ex-scene'), shell=state.root.querySelector('.ex-scene-shell');
    const width=Number(scene.dataset.exSceneWidth);
    state.zoom=Math.max(.2,Math.min(1.5,zoom));
    scene.style.transform=`scale(${state.zoom})`;
    shell.style.width=`${width*state.zoom}px`; shell.style.height=`${360*state.zoom}px`;
    state.root.querySelector('[data-ex-zoom=out]').disabled=state.zoom<=.2;
    state.root.querySelector('[data-ex-zoom=in]').disabled=state.zoom>=1.5;
    drawEdges(state);
  }
  function setScope(state, scope) {
    const root=state.root, all=Array.from(root.querySelectorAll('[data-ex-stage]'));
    const shown=all.filter(stage=>scope==='all' || stage.dataset.exGoalFocus!=='false');
    all.forEach(stage=>stage.hidden=!shown.includes(stage));
    shown.forEach((stage,index)=>{
      stage.style.setProperty('--ex-x',`${28+index*212}px`);
      stage.style.setProperty('--ex-y',`${66+(index%2)*72}px`);
    });
    const scene=root.querySelector('.ex-scene'), width=Math.max(760,shown.length*212+42);
    scene.dataset.exSceneWidth=width; scene.style.width=`${width}px`;
    root.querySelectorAll('[data-ex-edge-from]').forEach(path=>{
      const from=root.querySelector(`[data-ex-stage="${path.dataset.exEdgeFrom}"]`);
      const to=root.querySelector(`[data-ex-stage="${path.dataset.exEdgeTo}"]`);
      path.style.display=from?.hidden || to?.hidden ? 'none' : '';
    });
    root.querySelectorAll('[data-ex-stage-jump] option').forEach(option=>{
      option.disabled=!!root.querySelector(`[data-ex-stage="${option.value}"]`)?.hidden;
      option.hidden=option.disabled;
    });
    root.querySelectorAll('[data-ex-scope]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.exScope===scope)));
    root.querySelector('[data-ex-stage-count]').textContent=`${shown.length} of ${all.length} stages · ${scope==='goal'?'selected goal focus':'all stages'}. Counts and coverage are unchanged.`;
    if((!state.selected || state.selected.hidden) && shown.length) selectStage(state,shown[0],false);
    setZoom(state,1);
    root.querySelector('.ex-map-viewport').scrollLeft=0;
  }
  function setView(state, view) {
    state.root.dataset.exView=view;
    state.root.querySelectorAll('[data-ex-view]').forEach(b=>{ if(b.tagName==='BUTTON') b.setAttribute('aria-pressed',String(b.dataset.exView===view)); });
    if(view==='spatial') requestAnimationFrame(()=>drawEdges(state));
  }
  function closeProof(state, focus=true) {
    const panel=state.root.querySelector('.ex-evidence');
    const wasOpen=panel.classList.contains('ex-proof-open');
    panel.classList.remove('ex-proof-open');
    if(wasOpen && focus && state.selected) state.selected.focus({preventScroll:true});
  }
  function selectStage(state, button, focusProof=true) {
    const key=button.dataset.exStage;
    state.selected=button;
    const jump=state.root.querySelector('[data-ex-stage-jump]'); if(jump) jump.value=key;
    state.root.querySelectorAll('[data-ex-stage]').forEach(b=>b.setAttribute('aria-expanded',String(b===button)));
    state.root.querySelectorAll('[data-ex-proof]').forEach(proof=>proof.hidden=proof.dataset.exProof!==key);
    const panel=state.root.querySelector('.ex-evidence');
    if(focusProof && matchMedia('(max-width:600px)').matches){
      panel.classList.add('ex-proof-open');
      panel.querySelector(`[data-ex-proof="${key}"] h3`)?.focus({preventScroll:true});
    }
    if(focusProof) say(state.root,button.querySelector('strong').textContent+' evidence selected.');
  }
  function initialize() {
    dispose();
    const root=document.querySelector('[data-ex-workspace]'); if(!root) return;
    const state={root,zoom:1,selected:null,observer:null,frame:null}; current=state;
    root.classList.add('ex-ready');
    try {
      const order=JSON.parse(localStorage.getItem(preferenceKey())||'null');
      if(Array.isArray(order) && order.length<=ORDER.length && order.every(id=>ORDER.includes(id))) applyOrder(root,order);
    } catch(error) { /* Optional UI preference. Never replace page data. */ }
    updateOrderButtons(root);
    setView(state,matchMedia('(max-width:600px)').matches?'list':'spatial');
    setZoom(state,1);
    setScope(state,'goal');
    if(window.ResizeObserver){
      state.observer=new ResizeObserver(()=>{
        if(state.frame) cancelAnimationFrame(state.frame);
        state.frame=requestAnimationFrame(()=>drawEdges(state));
      });
      state.observer.observe(root.querySelector('.ex-scene'));
      state.observer.observe(root.querySelector('.ex-map-viewport'));
    }
  }
  document.addEventListener('click',e=>{
    const state=current, root=e.target.closest('[data-ex-workspace]');
    if(!state || root!==state.root) return;
    const stage=e.target.closest('[data-ex-stage]'); if(stage){
      if(e.button!==0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)return;
      e.preventDefault();selectStage(state,stage);return;
    }
    const scope=e.target.closest('[data-ex-scope]'); if(scope){ setScope(state,scope.dataset.exScope); say(root,root.querySelector('[data-ex-stage-count]').textContent); return; }
    const close=e.target.closest('[data-ex-close-proof]'); if(close){ closeProof(state); return; }
    const view=e.target.closest('button[data-ex-view]'); if(view){ setView(state,view.dataset.exView); return; }
    const zoom=e.target.closest('[data-ex-zoom]');
    if(zoom){
      const width=Number(root.querySelector('.ex-scene').dataset.exSceneWidth);
      const next=zoom.dataset.exZoom==='fit'?(root.querySelector('.ex-map-viewport').clientWidth-8)/width:state.zoom+(zoom.dataset.exZoom==='in'?.15:-.15);
      setZoom(state,next); say(root,`Map zoom ${Math.round(state.zoom*100)} percent.`); return;
    }
    const customize=e.target.closest('[data-ex-customize]');
    if(customize){
      const on=!root.classList.contains('ex-customizing'); root.classList.toggle('ex-customizing',on);
      customize.setAttribute('aria-pressed',String(on)); customize.textContent=on?'Done arranging':'Arrange view';
      root.querySelector('.ex-layout-note').hidden=!on; return;
    }
    const reset=e.target.closest('[data-ex-reset]');
    if(reset){ applyOrder(root,ORDER); if(saveOrder(root)) say(root,'Default section order restored in this browser.'); return; }
    const move=e.target.closest('[data-ex-move]');
    if(move){
      const section=move.closest('[data-ex-section]'), holder=section.parentElement;
      const sibling=move.dataset.exMove==='up'?section.previousElementSibling:section.nextElementSibling;
      if(!sibling) return;
      move.dataset.exMove==='up'?holder.insertBefore(section,sibling):holder.insertBefore(sibling,section);
      updateOrderButtons(root);
      const focusTarget=move.disabled?section.querySelector(`[data-ex-move="${move.dataset.exMove==='up'?'down':'up'}"]`):move;
      focusTarget.focus({preventScroll:true});
      if(saveOrder(root)) say(root,section.querySelector('h2').textContent+' moved. Section order saved in this browser.');
    }
  });
  document.addEventListener('keydown',e=>{
    if(!current) return;
    if(e.key==='Escape') closeProof(current);
    const stage=e.target.closest('[data-ex-stage]');
    if(!stage || !['ArrowRight','ArrowLeft','ArrowDown','ArrowUp','Home','End'].includes(e.key)) return;
    const stages=Array.from(current.root.querySelectorAll('[data-ex-stage]')).filter(stage=>!stage.hidden);
    let index=stages.indexOf(stage);
    index=e.key==='Home'?0:e.key==='End'?stages.length-1:index+(['ArrowRight','ArrowDown'].includes(e.key)?1:-1);
    const next=stages[Math.max(0,Math.min(stages.length-1,index))];
    e.preventDefault(); next.focus({preventScroll:true}); next.scrollIntoView({block:'nearest',inline:'nearest',behavior:reduceMotion()?'instant':'smooth'});
    selectStage(current,next,false);
  });
  document.addEventListener('input',e=>{
    if(!current || !e.target.matches('[data-ex-channel-search]') || !current.root.contains(e.target))return;
    const search=e.target.value.trim().toLocaleLowerCase(),rows=Array.from(current.root.querySelectorAll('[data-ex-channel]'));
    let shown=0;
    rows.forEach(row=>{const match=row.dataset.exChannel.toLocaleLowerCase().includes(search);row.hidden=!match;if(match)shown++;});
    current.root.querySelector('[data-ex-channel-count]').textContent=`${shown} of ${rows.length} channels`;
    current.root.querySelector('[data-ex-channel-empty]').hidden=shown!==0;
    say(current.root,`${shown} of ${rows.length} channels shown. Business totals are unchanged.`);
  });
  document.addEventListener('change',e=>{
    if(!current || !e.target.matches('[data-ex-stage-jump]') || !current.root.contains(e.target))return;
    const stage=current.root.querySelector(`[data-ex-stage="${e.target.value}"]`);
    if(!stage)return;
    stage.scrollIntoView({block:'nearest',inline:'nearest',behavior:reduceMotion()?'instant':'smooth'});
    selectStage(current,stage);
  });
  // Dragging the empty map surface pans it. Cards keep normal click/keyboard behavior.
  let drag=null;
  document.addEventListener('pointerdown',e=>{
    const viewport=e.target.closest('.ex-map-viewport');
    if(!current || !viewport || current.root.dataset.exView==='list' || e.pointerType==='touch' || e.button!==0 || e.target.closest('button,a')) return;
    drag={viewport,id:e.pointerId,x:e.clientX,y:e.clientY,left:viewport.scrollLeft,top:viewport.scrollTop}; viewport.setPointerCapture(e.pointerId);
  });
  document.addEventListener('pointermove',e=>{ if(drag && drag.id===e.pointerId){ drag.viewport.scrollLeft=drag.left-(e.clientX-drag.x); drag.viewport.scrollTop=drag.top-(e.clientY-drag.y); } });
  document.addEventListener('pointerup',()=>drag=null);
  document.addEventListener('pointercancel',()=>drag=null);
  document.addEventListener('turbo:before-render',()=>{ drag=null; dispose(); });
  document.addEventListener('turbo:load',initialize);
  document.addEventListener('turbo:frame-load',e=>{ if(e.target.id==='ws-content') initialize(); });
  document.addEventListener('DOMContentLoaded',initialize);
  if(document.readyState!=='loading') initialize();
})();
