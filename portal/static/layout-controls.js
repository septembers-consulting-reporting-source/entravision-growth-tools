/* Shared presentation controls. Keeps original DOM nodes and event listeners. */
(function (global) {
  'use strict';
  const copy = value => JSON.parse(JSON.stringify(value));
  const blank = () => ({schema:1, pages:{}, hidden_topics:[]});
  const idPattern = /^[a-zA-Z0-9_-]{1,120}$/;
  const safeKey = key => idPattern.test(key)&&!['__proto__','constructor','prototype'].includes(key);
  function normalize(raw) {
    const out=blank();
    if (!raw || raw.schema!==1) return out;
    out.hidden_topics=Array.isArray(raw.hidden_topics)&&raw.hidden_topics.includes('products')?['products']:[];
    Object.entries(raw.pages||{}).slice(0,80).forEach(([key,value])=>{
      if (!safeKey(key)||!value) return;
      const clean=field=>[...new Set(Array.isArray(value[field])?value[field].filter(x=>typeof x==='string'&&safeKey(x)):[])].slice(0,200);
      out.pages[key]={order:clean('order'),hidden:clean('hidden')};
    }); return out;
  }
  function ordered(ids, preference) {
    const known=new Set(ids);
    return [...preference.filter(id=>known.has(id)),...ids.filter(id=>!preference.includes(id))];
  }
  function moved(ids, id, delta) {
    const out=[...ids], from=out.indexOf(id), to=from+delta;
    if (from<0||to<0||to>=out.length) return out;
    out.splice(from,1);out.splice(to,0,id);return out;
  }
  function hash(text) { let h=2166136261;for (const c of text) {h^=c.charCodeAt(0);h=Math.imul(h,16777619);}return (h>>>0).toString(36); }
  const Model={blank,normalize,ordered,moved,hash};
  if (typeof module!=='undefined'&&module.exports) module.exports=Model;
  if (!global.document) return;
  if (global.SeptemberLayout) return;
  const doc=global.document;
  const selector='[data-layout-field],[data-layout-item],.bn-main > section,.bn-side > section,.bn-vital,.bn-calc,.ov-card,.card,.crm-list,.crm-panel';
  let current;
  const el=(tag,cls,text)=>{const node=doc.createElement(tag);if(cls)node.className=cls;if(text)node.textContent=text;return node;};
  function button(label, run, cls='sl-button') {const b=el('button',cls,label);b.type='button';b.addEventListener('click',run);return b;}
  function mount() {
    const root=doc.querySelector('[data-layout-config]');
    if(!root){current?.destroy();current=null;return;}
    const context=root.querySelector('[data-layout-context]');if(context)root.dataset.layoutConfig=context.dataset.layoutContext;
    if(current?.root===root&&current.configString===root.dataset.layoutConfig&&current.toolbar.isConnected)return;
    current?.destroy();current=null;
    let cfg;try{cfg=JSON.parse(root.dataset.layoutConfig||'null');}catch{return;}
    if (!cfg?.scope||!safeKey(cfg.page)) return;
    current=new Controller(root,cfg);
  }
  class Controller {
    constructor(root,cfg) {
      this.root=root;this.cfg=cfg;this.configString=root.dataset.layoutConfig;
      this.key='september-layout-v1:'+cfg.scope;this.state=blank();this.revision=0;this.edits=0;this.undo=[];this.items=[];this.defaults=new Map();this.events=new AbortController();
      this.ready=!cfg.actor;this.alive=true;this.dirty=false;this.saving=false;this.conflict=false;
      try {const cached=JSON.parse(localStorage.getItem(this.key)||'null');if(cached){this.state=normalize(cached.layout);this.revision=cached.revision||0;this.dirty=!!cached.dirty;}} catch {}
      this.toolbar=el('div','sl-toolbar');this.toolbar.dataset.slUi='true';
      this.openButton=button('Customize view',()=>this.open(),'sl-button sl-primary');
      this.badge=el('span','sl-status');this.badge.setAttribute('role','status');
      this.arrangeButton=button('Arrange on page',()=>{this.arranging=!this.arranging;this.root.classList.toggle('sl-editing',this.arranging);this.arrangeButton.textContent=this.arranging?'Done arranging':'Arrange on page';});
      this.toolbar.append(this.openButton,this.arrangeButton,this.badge);root.prepend(this.toolbar);
      this.buildDialog();this.scan();this.apply();
      this.observer=new MutationObserver(records=>{
        if (records.some(r=>[...r.addedNodes,...r.removedNodes].some(n=>n.nodeType===1&&!n.closest('[data-sl-ui]')&&(n.dataset.slKey||n.matches(selector)||n.querySelector(selector)||n.querySelector('[data-sl-key]'))))) {
          clearTimeout(this.scanTimer);this.scanTimer=setTimeout(()=>{if(this.alive){this.observer.disconnect();this.scan();this.apply();if(this.dialog.open)this.renderList();this.observe();}},80);
        }
      });this.observe();
      this.status(cfg.actor?'Loading saved layout…':'Saved on this browser');
      this.openButton.disabled=!!cfg.actor;this.arrangeButton.disabled=!!cfg.actor;
      if (cfg.actor) this.load();else this.status('Saved on this browser');
    }
    observe(){this.observer.observe(this.root,{childList:true,subtree:true});}
    status(text){this.badge.textContent=text;this.dialogStatus.textContent=text;}
    cache(){try{localStorage.setItem(this.key,JSON.stringify({layout:this.state,revision:this.revision,dirty:this.dirty}));return true;}catch{return false;}}
    async request(method,body){
      const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),5000);
      try {const response=await fetch(this.cfg.endpoint,{method,credentials:'same-origin',cache:'no-store',signal:controller.signal,
        headers:{'Content-Type':'application/json','X-Layout-Token':this.cfg.token},body:body?JSON.stringify(body):undefined});
        if(response.status===409) throw Object.assign(new Error('conflict'),{conflict:true});
        if(!response.ok)throw new Error('storage');return await response.json();
      }finally{clearTimeout(timer);}
    }
    async load(discard=false){
      try{const data=await this.request('GET');if(!this.alive)return;
        if(this.dirty&&!discard&&data.revision!==this.revision){this.conflict=true;this.status('Changed on another device. Load saved layout to resolve.');}
        else {if(discard||!this.dirty)this.state=normalize(data.layout);this.revision=data.revision;this.ready=true;this.conflict=false;
          if(discard)this.dirty=false;this.cache();this.apply();this.renderList();this.status(this.dirty?'Saving layout…':'Saved to your account');if(this.dirty)this.save();}
      }catch{if(this.alive)this.status('Layout sync unavailable. View preferences stay in this browser.');}
      finally{if(this.alive){this.openButton.disabled=false;this.arrangeButton.disabled=false;}}
    }
    async save(){
      if(!this.cfg.actor){this.dirty=false;this.status(this.cache()?'Saved on this browser':'Storage unavailable. Changes last for this visit.');return;}
      if(!this.ready||this.conflict){this.status(this.conflict?'Changed on another device. Load saved layout to resolve.':'Saved locally. Retry account sync when available.');return;}
      if(this.saving)return;
      this.saving=true;const edit=this.edits, snapshot=copy(this.state);
      this.status('Saving layout…');
      try{const result=await this.request('PUT',{revision:this.revision,layout:snapshot});this.revision=result.revision;
        if(edit===this.edits)this.dirty=false;this.cache();if(this.alive)this.status(this.dirty?'Saving layout…':'Saved to your account');
      }catch(error){this.conflict=!!error.conflict;this.cache();if(this.alive)this.status(this.conflict?'Changed on another device. Load saved layout to resolve.':'Not synced. Your changes remain on this browser; retry sync.');}
      finally{this.saving=false;if(this.alive&&this.dirty&&this.edits!==edit&&!this.conflict)this.save();}
    }
    scan(){
      const old=new Map(this.items.map(x=>[x.node,x]));
      const candidates=[...this.root.querySelectorAll(selector)].filter(n=>!n.closest('[data-sl-ui],dialog,form,[role="dialog"]')&&!n.matches('[role="tabpanel"]'));
      const candidateSet=new Set(candidates);
      const outer=candidates.filter(n=>{if(n.hasAttribute('data-layout-field'))return true;for(let p=n.parentElement;p&&p!==this.root;p=p.parentElement)if(candidateSet.has(p))return false;return true;});
      const found=outer.map(node=>{
        if(old.has(node))return old.get(node);
        const head=node.querySelector('h2,h3,summary,small');
        const title=node.dataset.layoutLabel||head?.textContent.trim()||node.getAttribute('aria-label');
        if(!title)return null;
        const key=node.dataset.layoutField||node.dataset.layoutItem||node.id||'panel-'+hash(title);
        if(!safeKey(key))return null;
        if(!this.defaults.has(key))this.defaults.set(key,this.defaults.size);
        return {node,key,title:title.slice(0,100),field:node.hasAttribute('data-layout-field'),category:node.dataset.layoutCategory||'',description:node.dataset.layoutDescription||'',parent:node.parentElement,topic:node.dataset.layoutTopic||(/\bproducts\b/i.test(title)?'products':''),defaultIndex:this.defaults.get(key)};
      }).filter(Boolean);
      // Ambiguous repeated cards are not personalized under a guessed identifier.
      const counts=new Map();found.forEach(x=>counts.set(x.key,(counts.get(x.key)||0)+1));
      this.items=found.filter(x=>counts.get(x.key)===1);
      this.toolbar.hidden=this.items.length===0;this.arrangeButton.disabled=!!this.cfg.actor&&!this.ready;
      // Round 115: no second Arrange button where nothing here can be dragged
      // (a page that orders its own sections keeps its own Arrange control).
      this.arrangeButton.hidden=!this.items.some(i=>!i.field&&!i.node.matches('details')&&i.parent?.dataset.layoutOrder!=='self');
      this.items.forEach(item=>{
        item.node.dataset.slKey=item.key;
        if(item.field||item.node.matches('details')||item.node.querySelector(':scope > .sl-handle')||item.parent?.dataset.layoutOrder==='self')return;
        const handle=button('⠿ Move '+item.title,()=>this.open(item.key),'sl-handle');handle.dataset.slUi='true';handle.draggable=true;
        handle.addEventListener('dragend',()=>{this.drag=null;});
        handle.addEventListener('dragstart',event=>{this.drag=item.key;event.dataTransfer.setData('text/plain',item.key);event.dataTransfer.effectAllowed='move';});
        item.node.addEventListener('dragover',event=>{if(this.sameGroup(this.drag,item.key)){event.preventDefault();event.dataTransfer.dropEffect='move';}},{signal:this.events.signal});
        item.node.addEventListener('drop',event=>{if(this.sameGroup(this.drag,item.key)){event.preventDefault();this.place(this.drag,item.key);this.drag=null;}},{signal:this.events.signal});
        item.node.prepend(handle);
      });
    }
    prefs(){return this.state.pages[this.cfg.page]||{order:[],hidden:[]};}
    groups(){const groups=new Map();this.items.slice().sort((a,b)=>a.defaultIndex-b.defaultIndex).forEach(x=>{if(!groups.has(x.parent))groups.set(x.parent,[]);groups.get(x.parent).push(x);});return groups;}
    sameGroup(a,b){return a&&a!==b&&this.items.find(x=>x.key===a)?.parent===this.items.find(x=>x.key===b)?.parent;}
    apply(){
      this.items=this.items.filter(item=>this.root.contains(item.node));
      const y=scrollY,p=this.prefs();
      this.groups().forEach((items,parent)=>{
        const byKey=new Map(items.map(x=>[x.key,x])), nodes=new Set(items.map(x=>x.node));
        const ids=ordered([...byKey.keys()],p.order), sorted=ids.map(key=>byKey.get(key));
        const existing=[...parent.children].filter(n=>nodes.has(n));
        // Round 115: a group that orders itself (data-layout-order="self",
        // e.g. Measurement's own arrows) is shown and hidden here, never reordered.
        if(parent.dataset.layoutOrder!=='self'&&existing.some((n,i)=>n!==sorted[i].node)){
          const markers=existing.map(n=>{const m=doc.createComment('layout slot');parent.insertBefore(m,n);return m;});
          existing.forEach(n=>n.remove());markers.forEach((m,i)=>m.replaceWith(sorted[i].node));
        }
        items.forEach(item=>item.node.classList.toggle('sl-hidden',p.hidden.includes(item.key)||this.state.hidden_topics.includes(item.topic)));
        parent.style.setProperty('--sl-visible',Math.max(1,items.filter(i=>!i.node.classList.contains('sl-hidden')).length));parent.classList.add('sl-group');
      });
      const hidden=this.items.filter(i=>i.node.classList.contains('sl-hidden')).length;
      this.openButton.textContent='Customize view'+(hidden?' · '+hidden+' hidden':'');
      scrollTo(0,y);
    }
    change(update){this.undo.push(copy(this.state));if(this.undo.length>20)this.undo.shift();update(this.state);this.edits++;this.dirty=true;this.cache();this.apply();this.renderList();clearTimeout(this.saveTimer);this.saveTimer=setTimeout(()=>this.save(),350);}
    pageChange(update){this.change(state=>{state.pages[this.cfg.page] ||= {order:[],hidden:[]};update(state.pages[this.cfg.page]);});}
    move(key,delta){const item=this.items.find(i=>i.key===key), group=this.groups().get(item.parent), ids=ordered(group.map(i=>i.key),this.prefs().order);
      this.pageChange(p=>{const other=p.order.filter(id=>!ids.includes(id));p.order=[...other,...moved(ids,key,delta)];});this.focusRow(key);}
    place(key,target){const item=this.items.find(i=>i.key===key), ids=ordered(this.groups().get(item.parent).map(i=>i.key),this.prefs().order), old=ids.indexOf(key), next=ids.indexOf(target);this.move(key,next-old);}
    focusRow(key){this.list.querySelector('[data-row="'+key+'"] button')?.focus({preventScroll:true});}
    buildDialog(){
      this.dialog=el('dialog','sl-dialog');this.dialog.dataset.slUi='true';this.dialog.setAttribute('aria-label','Customize view');
      const head=el('div','sl-dialog-head');head.append(el('h2','','Make this view yours'),button('Done',()=>this.close()));
      const info=el('p','sl-help','Choose the sections and metrics that matter to you. Read what each item measures, then arrange your view. These choices change presentation, not tracking, calculations or access.');
      const preset=el('div','sl-preset');preset.append(el('strong','','Business view'),button('Local / service business',()=>this.change(s=>{s.hidden_topics=['products'];})),button('Show product sections',()=>this.change(s=>{s.hidden_topics=[];Object.values(s.pages).forEach(p=>{p.hidden=p.hidden.filter(k=>!this.items.some(i=>i.key===k&&i.topic==='products'));});})));
      this.topic=el('p','sl-help');this.list=el('div','sl-list');
      this.mode='fields';
      const tabs=el('div','sl-tabs');
      this.fieldTab=button('Select sections & metrics',()=>{this.mode='fields';this.renderList();});
      this.orderTab=button('Arrange layout',()=>{this.mode='arrange';this.renderList();});tabs.append(this.fieldTab,this.orderTab);
      this.search=el('input','sl-search');this.search.type='search';this.search.placeholder='Search metrics, sections or definitions';this.search.setAttribute('aria-label','Search selectable items');this.search.addEventListener('input',()=>this.renderList());
      const footer=el('div','sl-footer');
      this.undoButton=button('Undo',()=>{if(!this.undo.length)return;this.state=this.undo.pop();this.edits++;this.dirty=true;this.cache();this.apply();this.renderList();this.save();});
      footer.append(this.undoButton,button('Restore this page',()=>this.change(s=>{delete s.pages[this.cfg.page];})));
      if(this.cfg.actor)footer.append(button('Retry sync',()=>this.ready?this.save():this.load()),button('Load saved layout',()=>{if(confirm('Replace your current layout changes with the layout saved to your account?'))this.load(true);}));
      this.dialogStatus=el('p','sl-dialog-status');this.dialogStatus.setAttribute('role','status');
      this.dialog.append(head,info,preset,this.topic,tabs,this.search,this.list,footer,this.dialogStatus);this.root.append(this.dialog);
      this.dialog.addEventListener('close',()=>{this.root.classList.toggle('sl-editing',!!this.arranging);this.openButton.focus({preventScroll:true});});
    }
    renderList(){
      this.items=this.items.filter(item=>this.root.contains(item.node));
      this.list.replaceChildren();this.undoButton.disabled=!this.undo.length;
      this.fieldTab.setAttribute('aria-pressed',String(this.mode==='fields'));this.orderTab.setAttribute('aria-pressed',String(this.mode==='arrange'));this.search.hidden=this.mode!=='fields';
      this.topic.textContent=this.state.hidden_topics.includes('products')?'Product sections are hidden across this client. Other pages keep their own arrangement.':'Product sections are allowed. Each page keeps its own arrangement.';
      if(this.mode==='fields'){this.renderFields();return;}
      let selfOrdered=false;
      this.groups().forEach(items=>{
        if(items[0].parent.dataset.layoutOrder==='self'){selfOrdered=true;return;}
        const order=ordered(items.map(i=>i.key),this.prefs().order),group=el('div','sl-area');
        const title=items[0].parent.closest('aside')?'Sidebar':items[0].parent.classList.contains('bn-main')?'Main content':'Section group';group.append(el('h3','',title));
        order.forEach((key,index)=>{
          const item=items.find(i=>i.key===key),row=el('div','sl-row');row.dataset.row=key;
          const drag=button('⠿',()=>{}, 'sl-drag'); // Listener below; pointer click is intentionally inert.
          drag.setAttribute('aria-label','Drag '+item.title);drag.draggable=true;
          drag.addEventListener('dragend',()=>{this.drag=null;});
          drag.addEventListener('dragstart',event=>{this.drag=key;event.dataTransfer.setData('text/plain',key);});
          row.addEventListener('dragover',event=>{if(this.sameGroup(this.drag,key))event.preventDefault();});
          row.addEventListener('drop',event=>{if(this.sameGroup(this.drag,key)){event.preventDefault();this.place(this.drag,key);this.drag=null;}});
          const label=el('label','sl-label'),input=el('input');input.type='checkbox';input.checked=!item.node.classList.contains('sl-hidden');
          input.addEventListener('change',()=>{this.pageChange(p=>{p.hidden=p.hidden.filter(x=>x!==key);if(!input.checked)p.hidden.push(key);if(input.checked&&item.topic==='products')this.state.hidden_topics=[];});this.focusRow(key);});
          label.append(input,el('span','',item.title));
          const up=button('↑',()=>this.move(key,-1)),down=button('↓',()=>this.move(key,1));up.setAttribute('aria-label','Move '+item.title+' up');down.setAttribute('aria-label','Move '+item.title+' down');up.disabled=index===0;down.disabled=index===order.length-1;
          row.append(drag,label,up,down);group.append(row);
        });this.list.append(group);
      });
      if(selfOrdered)this.list.append(el('p','sl-help','Some sections on this page keep their own order: use the arrows on each section to move them. You can still show or hide them under Select sections & metrics.'));
    }

    metadata(item){
      const entries={
        'Users':['Traffic','People reported by GA4 in this window. The approximation badge remains visible when users were summed across daily rows.'],
        'Sessions':['Traffic','Visits recorded by GA4. One person can start more than one session.'],
        'Engagement rate':['Traffic','Engaged sessions divided by sessions, shown as a percentage. Use this to compare the share of engaged visits.'],
        'Avg engagement time':['Traffic','Recorded engagement seconds divided by sessions. Measures average engagement time per visit.'],
        'Engaged sessions':['Traffic','Sessions GA4 marks as engaged. This is a visit count, not a count of people.'],
        'New users':['Traffic','People GA4 identifies as first-time visitors. This is not the same as new paying customers.'],
        'Key events':['Conversions','Occurrences of events marked as key events in GA4. One person can trigger several; this does not certify a sale.'],
        'Key event rate':['Conversions','Sessions with at least one key event divided by all sessions, shown as a percentage. Each session counts once.'],
        'Key events per session':['Conversions','Key-event occurrences divided by sessions. This is an average count and can exceed one; it is not a conversion percentage.'],
        'Transactions':['Conversions','Recorded purchase transactions. Repeat purchases can belong to the same customer.'],
        'Purchases per session':['Conversions','Transactions divided by sessions, shown as a percentage. Multiple transactions per session are possible.'],
        'Revenue':['Revenue','Purchase revenue reported by GA4, in the property currency. This is not verified profit or CRM cash received.'],
        'Average order value':['Revenue','Recorded purchase revenue divided by transactions. An unavailable denominator stays unavailable.'],
        'Traffic':['Traffic','The traffic metric group. Hiding the group also hides its selected metrics until you show the group again.'],
        'Outcomes':['Conversions','The outcome metric group. Its contents follow this client’s existing reporting configuration.'],
        'Spend':['Spend','Advertising spend reported for the current filters and date window. It does not include other business expenses.'],
        'Link CTR':['Traffic','Link clicks divided by impressions, shown as a percentage. Reactions and profile taps are excluded.'],
        'CPM':['Spend','Spend divided by impressions, multiplied by 1,000. Measures cost per thousand impressions.'],
        'Reach':['Audience','Unique people reported by Meta for the full window. Reach cannot be summed across campaigns or days.'],
        'Frequency':['Audience','Average impressions per reached person, from Meta’s account-level window report.'],
        'Products':['Products','Product-level performance and recommendations. Hide this if product reporting is not relevant to your business.'],
        'Tracking':['Data quality','Tracking status and available evidence. Hiding it does not turn off monitoring.'],
        'Business context':['Business context','Client facts used to interpret recommendations. Hiding this section does not remove those facts.'],
        'Business profile':['Business context','Known and confirmed business facts used by the Brain.'],
        'Change log':['Data quality','How recently a change was recorded. It does not certify that every platform change was captured.'],
        'Decisions':['Recommendations','Recommendations requiring attention, with supporting evidence and available actions.'],
        'Trend chart':['Trends & breakdowns','How the selected metric changes over the selected date window.'],
        'Funnel':['Conversions','Configured steps and their recorded counts. Use this to inspect where progress drops between steps.'],
        'Landing pages':['Trends & breakdowns','Performance grouped by entry page. Useful for comparing where visits start.']
      };
      const matched=entries[item.title];
      const receipt=item.node.querySelector('.rcpt-pop')?.textContent.trim();
      return {category:item.category||matched?.[0]||(item.field?'Metrics':'Sections'),description:item.description||matched?.[1]||receipt||('Shows the '+item.title.toLowerCase()+' section for the current filters. Hiding this panel keeps its underlying data and actions intact.')};
    }
    renderFields(){
      const query=this.search.value.trim().toLowerCase(), categories=new Map();
      this.items.forEach(item=>{const meta=this.metadata(item);if(query&&!(item.title+' '+meta.category+' '+meta.description).toLowerCase().includes(query))return;
        if(!categories.has(meta.category))categories.set(meta.category,[]);categories.get(meta.category).push({item,meta});});
      categories.forEach((entries,name)=>{
        const category=el('details','sl-category');category.open=true;
        const summary=el('summary','',name+' · '+entries.length);category.append(summary);
        entries.forEach(({item,meta})=>{
          const row=el('div','sl-field');row.dataset.row=item.key;
          const label=el('label','sl-label'),input=el('input');input.type='checkbox';input.checked=!item.node.classList.contains('sl-hidden');
          const text=el('span','sl-field-title',item.title),kind=el('small','sl-kind',item.field?'Metric':'Section');text.append(kind);label.append(input,text);
          const description=el('p','sl-definition',meta.description);description.id='sl-definition-'+item.key;input.setAttribute('aria-describedby',description.id);
          input.addEventListener('change',()=>{const checked=input.checked;this.pageChange(p=>{p.hidden=p.hidden.filter(k=>k!==item.key);if(!checked)p.hidden.push(item.key);if(checked&&item.topic==='products')this.state.hidden_topics=[];});this.list.querySelector('[data-row="'+item.key+'"] input')?.focus({preventScroll:true});});
          row.append(label,description);
          const hiddenParent=item.node.parentElement?.closest('.sl-hidden');
          if(hiddenParent)row.append(el('p','sl-parent-note','Its containing section is hidden. Show that section to see this metric.'));
          category.append(row);
        });this.list.append(category);
      });
      if(!categories.size)this.list.append(el('p','sl-help','No matching items on this page. Try a different search.'));
    }
    open(key){if(key)this.mode='arrange';this.renderList();this.dialog.showModal();if(key)this.focusRow(key);}
    close(){this.dialog.close();}
    destroy(){this.alive=false;clearTimeout(this.scanTimer);clearTimeout(this.saveTimer);if(this.dirty&&!this.saving)this.save();this.observer?.disconnect();this.events.abort();this.root.querySelectorAll('.sl-handle').forEach(n=>n.remove());this.root.classList.remove('sl-editing');this.dialog?.remove();this.toolbar?.remove();}
  }
  global.SeptemberLayout={Model,mount};
  ['DOMContentLoaded','turbo:load','turbo:frame-load'].forEach(name=>doc.addEventListener(name,mount));
  if(doc.readyState!=='loading')mount();
})(typeof window==='undefined'?globalThis:window);
