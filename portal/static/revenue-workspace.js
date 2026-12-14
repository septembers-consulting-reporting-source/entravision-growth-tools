/* Client-controlled pipeline + evidence-preserving measurement composition. */
(() => {
  if(window.SeptemberRevenue)return;window.SeptemberRevenue=true;
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const json=id=>JSON.parse(document.getElementById(id)?.textContent||'{}');
  const rid=()=>crypto.randomUUID();
  async function api(url,body,csrf){
    const r=await fetch(url,{method:body?'POST':'GET',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf||''},...(body?{body:JSON.stringify(body)}:{})});
    /* Round 922: an answer that is not JSON shows a plain sentence, never the browser's parse error. */
    const v=await r.json().catch(()=>undefined);if(v===undefined)throw Error(body?'The answer could not be read. Reload the page to check before you try again.':'This could not be read just now. Try again in a minute.');if(!r.ok)throw Error(v.error||'This request could not complete.');return v;
  }
  const options=(xs,key,label,value)=>xs.map(x=>`<option value="${esc(x[key])}" ${x[key]===value?'selected':''}>${esc(x[label])}</option>`).join('');
  function live(root,text,bad=false){const out=root.querySelector('[data-rw-live]');if(out){out.textContent=text;out.classList.toggle('rw-error',bad)}}
  function setupPeople(){
    const root=document.querySelector('[data-rw-people]');if(!root||root.dataset.ready)return;root.dataset.ready='1';
    const data=json('rw-people-data'),base='/c/'+encodeURIComponent(data.slug)+'/crm/workflow/';let cfg=null,selected=null,inspect=null,epoch=0,busy=false,dragId=null,editor=null,pending=null;let acquisitionModel=({first_touch:'first',signup_touch:'signup',last_touch:'last'})[data.touchKey]||'first';
    const personName=p=>p.name||[p.first_name,p.last_name].filter(Boolean).join(' ')||'Unnamed person';
    const stageName=k=>cfg.stages.find(s=>s.key===k)?.label||'Needs mapping';
    const sourceTouch=p=>p[data.touchKey||'first_touch'];
    const touch=p=>{const t=sourceTouch(p);return t?`${t.source||'Unknown'}${t.medium?' / '+t.medium:''}`:'Source not recorded'};
    root.innerHTML=`<header class="rw-heading"><div><span class="rw-kicker">PEOPLE / RELATIONSHIP WORKSPACE</span><h2>Every person. A clear next step.</h2><p>Your stages, your decisions. Automation works by your rules.</p></div><div class="rw-actions"><button data-rw-config>Stage & rule studio</button><button data-rw-list>Hide record list</button></div></header><div class="rw-meta"><span data-rw-mode>Reading configuration…</span><span>Board uses the current filtered page of records</span></div><div data-rw-editor hidden></div><div class="rw-people-layout"><div data-rw-board></div><aside data-rw-inspector><div class="rw-inspector-empty"><span>↗</span><h3>Start with a person</h3><p>See stage evidence, the next matching rule and the decision history. Drag a card to prepare a stage change.</p></div></aside></div><p role="status" data-rw-live></p>`;
    // Round 110c (found auditing live People, 2026-09-23): this hid the record
    // list on mount while the board it replaces sits inside a collapsed
    // Stage board section, so People opened on 3,943 people and showed none.
    // The server's own promise is "The list above stays where it is": the list
    // stays visible, the board is the optional second view, and the button
    // hides the list only when someone asks.
    const original=root.closest('.crm')?.querySelector('.crm-cols');
    const pager=original?.querySelector('.crm-pager');if(pager)root.append(pager.cloneNode(true));
    function board(){
      const groups=[...cfg.stages,{key:'__unmapped',label:'Needs mapping',kind:'unmapped'}];
      root.querySelector('[data-rw-mode]').textContent={manual:'○ Manual stages',suggest:'✦ Suggested transitions',automatic:'✦ Automatic transitions'}[cfg.mode]+(cfg.mode==='automatic'&&!cfg.automationEnabled?' · scheduled worker is off':'');
      root.querySelector('[data-rw-board]').innerHTML=`<div class="rw-board">${groups.map(s=>{
        const ps=data.people.filter(p=>s.key==='__unmapped'?!cfg.stages.some(x=>x.key===p.status):p.status===s.key);
        if(!ps.length&&s.key==='__unmapped')return '';
        return `<section class="rw-lane rw-${s.kind}" data-rw-lane="${esc(s.key)}"><header><span><i></i>${esc(s.label)}</span><b>${ps.length}</b></header><small>${esc(s.guidance||({open:'A relationship in progress',won:'A recorded client-defined win',lost:'An outcome to learn from',unmapped:'Resolve the stage definition'}[s.kind]))}</small>${ps.map(p=>`<button class="rw-person ${selected===p.lead_id?'active':''}" draggable="true" data-rw-person="${esc(p.lead_id)}"><span class="rw-avatar">${esc(personName(p).slice(0,1))}</span><strong>${esc(personName(p))}</strong><small>${esc(touch(p))}</small><span class="rw-person-footer">${esc(sourceTouch(p)?.campaign||'Campaign not recorded')} <b>↗</b></span></button>`).join('')}<div class="rw-drop-note">${s.key==='__unmapped'?'Map the source stage in the studio':'Drop a person to review a move'}</div></section>`;
      }).join('')}</div>`;
    }
    async function choose(id,proposed){
      if(busy)return;selected=id;inspect=null;const token=++epoch;pending=null;board();
      const panel=root.querySelector('[data-rw-inspector]');panel.innerHTML='<p class="rw-wait">Reading this person’s evidence…</p>';
      try{const v=await api(base+'person/'+encodeURIComponent(id)+'?model='+acquisitionModel);if(token!==epoch||!root.isConnected)return;inspect=v;renderInspector(proposed)}catch(e){if(token===epoch){panel.innerHTML=`<p class="rw-error">${esc(e.message)}</p>`;live(root,e.message,true)}}
    }
    function evidenceHTML(){
      const models=inspect.acquisition?.models||{},a=models[acquisitionModel]||{},m=a.metadata||{},c=inspect.commerce||{};
      const row=(label,value,note='')=>`<div><dt>${esc(label)}</dt><dd>${esc(value||'Not recorded')}${note?`<small>${esc(note)}</small>`:''}</dd></div>`;
      const named=(key,id)=>m.state==='complete'?m[key]:id?'ID '+id:'Not recorded';
      const identity=a.state==='observed'?`${row('Campaign',named('campaign',a.campaignId),a.campaignId?'ID '+a.campaignId:'')}${row(a.platform==='meta'?'Ad set':'Ad group',named('group',a.groupId),'ID '+a.groupId)}${row('Ad',named('ad',a.adId),'ID '+a.adId)}${a.platform==='gads'?row('Matched keyword',a.keyword,a.keywordId?'Keyword ID '+a.keywordId:'Captured keyword, not the person’s query')+row('Exact search term','Not available for this person',a.searchTermDetail):row('Configured audience',m.audience,m.targetingDetail)+row('Target age range',m.targetAgeRange,'Current ad-set setting. This person’s actual age is not known.')}`:'';
      const card=`<details data-rw-section="acquisition" class="rw-detail rw-evidence" open><summary>Acquisition evidence <span>${a.platform==='gads'?'Google Ads':a.platform==='meta'?'Meta Ads':'Source details'}</span></summary><label>Inspect touch<select data-rw-acquisition-model>${options([{id:'first',name:'First touch'},{id:'signup',name:'Signup touch'},{id:'last',name:'Last touch'}],'id','name',acquisitionModel)}</select></label><dl>${identity}</dl><p>${esc(a.detail||'Acquisition evidence is unavailable.')}</p>${a.state==='observed'?`<small>${esc(m.detail||'Account metadata is unavailable.')}${m.fetchedAt?' Read '+esc(m.fetchedAt):''}</small>`:''}${inspect.acquisition?.truncated?'<p class="rw-error">Touch history is partial. These are available observations, not a complete journey.</p>':''}</details>`;
      return card+`<details data-rw-section="commerce" class="rw-detail rw-evidence" open><summary>Commercial evidence <span>${c.state==='recorded'?'Recorded payments':'Revenue unconfirmed'}</span></summary>${(c.currencies||[]).map(x=>`<div class="rw-money"><strong>${esc(x.currency)} ${esc(x.net)}<small>Net revenue to date</small></strong><dl>${row('Recorded orders',String(x.orders))}${row('Net AOV',x.currency+' '+x.aov)}${row('Refunds',x.currency+' '+x.refunds)}</dl></div>`).join('')}<p>${esc(c.detail||'Payment evidence is unavailable. Stage and win rate remain separate.')}</p><small>A win is a pipeline outcome. A payment is ledger evidence. CAC requires defined acquisition spend and customers; nCAC also requires verified new customer history.</small></details>`;
    }
    function renderInspector(proposed){
      const {person:p,evaluation:ev}=inspect,s=ev.current,st=cfg.stages.find(x=>x.key===s.status);const match=ev.matches?.[0];
      root.querySelector('[data-rw-inspector]').innerHTML=`<div class="rw-person-title"><span class="rw-kicker">DECISION INSPECTOR</span><h3>${esc(personName(p))}</h3><p>${esc(touch(p))}</p></div><nav class="rw-evidence-nav" aria-label="Person inspector sections"><button data-rw-jump="acquisition">Source ↗</button><button data-rw-jump="commerce">Revenue ↗</button><button data-rw-jump="decision">Stage ↗</button></nav><div class="rw-stage-path">${cfg.stages.map(x=>`<span class="${s.status===x.key?'current':''}">${esc(x.label)}</span>`).join('')}</div><div class="rw-guidance"><span>${ev.attention?'⚑ Needs attention':'✦ Decision guidance'}</span><h4>${esc(match?'Ready for '+stageName(match.to):st?.guidance||'Review the relationship')}</h4><p>${esc(ev.reason)}</p><small>${ev.stageAgeDays===null?'Stage age unavailable':ev.stageAgeDays+' days since last stage transition'}${s.hold?' · Manual hold':''}</small>${match?`<p class="rw-proof">Rule ${esc(match.id)} · ${match.evidence.length} supported condition(s)</p>`:''}</div>${evidenceHTML()}<label data-rw-section="decision">Move to stage<select data-rw-target>${options(cfg.stages,'key','label',proposed||match?.to||s.status)}</select></label><label>Decision note<textarea data-rw-reason placeholder="What supports this change?"></textarea></label><button class="rw-primary" data-rw-command="move">Review stage change →</button><div data-rw-confirm hidden></div><button class="rw-quiet" data-rw-command="${s.hold?'resume':'hold'}">${s.hold?'Resume automation for this person':'Pause automation for this person'}</button><details class="rw-detail"><summary>Owner & next action</summary><label>Workspace member email<input type="email" data-rw-owner value="${esc(s.owner)}"></label><label>Next action<textarea data-rw-next>${esc(s.nextAction)}</textarea></label><button data-rw-command="assign">Save responsibility</button></details><details class="rw-detail" open><summary>Decision history</summary><ol class="rw-history">${[...(p.events||[])].reverse().filter(e=>e.kind==='status_change'||e.kind==='workflow_control').slice(0,50).map(e=>`<li><b>${esc(e.to_status?stageName(e.to_status):'Workflow updated')}</b><p>${esc(e.detail?.reason||e.source||'Source record')}</p><small>${esc(e.at)}${e.detail?.actor?' · '+esc(e.detail.actor):''}</small></li>`).join('')||'<li>No stage transitions recorded.</li>'}</ol></details>`;
    }
    async function commit(body){
      busy=true;root.querySelectorAll('button').forEach(b=>b.disabled=true);live(root,'Saving decision…');
      try{await api(base+'person/'+encodeURIComponent(selected),body,data.csrf);const p=data.people.find(x=>x.lead_id===selected);if(body.action==='move')p.status=body.stage;busy=false;await choose(selected);live(root,'Decision saved. The person, stage history and Measurement ledger use the same record.')}
      catch(e){busy=false;live(root,e.message,true)}finally{root.querySelectorAll('button').forEach(b=>b.disabled=false)}
    }
    function editorHTML(){
      const box=root.querySelector('[data-rw-editor]');box.hidden=false;
      box.innerHTML=`<section class="rw-studio"><div class="rw-section-head"><div><span class="rw-kicker">CLIENT CONTROL</span><h3>Define what progress means.</h3></div><button data-rw-close-editor>Close</button></div><div class="rw-editor-grid"><div><label>Pipeline name<input data-rw-config-name value="${esc(editor.label)}"></label><label>How stages change<select data-rw-config-mode>${options([{id:'manual',name:'Manual · your team makes every move'},{id:'suggest',name:'Suggest · rules explain, your team decides'},{id:'automatic',name:'Automatic · matching rules move people'}],'id','name',editor.mode)}</select></label><p>Rules cannot reopen a closed record or move backwards. Manual moves pause automation until resumed.</p><div class="rw-stage-edit">${editor.stages.map((s,i)=>`<div draggable="true" data-rw-stage-index="${i}"><span aria-hidden="true">⠿</span><label>Stage<input data-rw-stage-label="${i}" value="${esc(s.label)}"></label><label>Outcome<select data-rw-stage-kind="${i}" ${cfg.stages.some(x=>x.key===s.key)?'disabled title="Existing outcome classifications stay fixed for historical reporting"':''}>${options(['open','won','lost'].map(k=>({id:k,name:k})),'id','name',s.kind)}</select></label><label>Attention after<input type="number" min="1" max="365" data-rw-stage-sla="${i}" value="${s.slaDays||7}"> days</label><label class="rw-guidance-field">Guidance<input data-rw-stage-guide="${i}" value="${esc(s.guidance||'')}" placeholder="What should the owner do at this stage?"></label><button data-rw-stage-up="${i}" aria-label="Move ${esc(s.label)} earlier">↑</button><button data-rw-stage-down="${i}" aria-label="Move ${esc(s.label)} later">↓</button></div>`).join('')}</div><button data-rw-add-stage>+ Add a stage</button></div><div><h4>Evidence-based rules</h4><p>Every condition must match. Conflicting destinations are held for review. Field names match the client’s recorded form fields. Confirmed purchase requires a positive-net payment recorded since the current stage began. A booked deal amount does not qualify.</p><div data-rw-rules>${editor.rules.map((r,i)=>`<div class="rw-rule"><div class="rw-rule-line"><label>From<select data-rw-rule-from="${i}">${options(editor.stages,'key','label',r.from)}</select></label><span>→</span><label>Move to<select data-rw-rule-to="${i}">${options(editor.stages,'key','label',r.to)}</select></label><button data-rw-remove-rule="${i}" aria-label="Remove rule">×</button></div>${r.all.map((a,j)=>`<div class="rw-clause" data-rw-clause="${i}:${j}"><select aria-label="Evidence type" data-rw-clause-type>${options([{id:'field',name:'Recorded field'},{id:'event',name:'Recorded event'},{id:'ledger',name:'Confirmed purchase'}],'id','name',a.type)}</select><input aria-label="Field or event name" data-rw-clause-key value="${esc(a.key)}" placeholder="e.g. account_type"><select aria-label="Operator" data-rw-clause-op>${options(['equals','contains','exists'].map(k=>({id:k,name:k})),'id','name',a.op)}</select><input aria-label="Expected value" data-rw-clause-value value="${esc(a.value||'')}" placeholder="Expected value"><button data-rw-remove-clause="${i}:${j}" aria-label="Remove condition">×</button></div>`).join('')}<button data-rw-add-clause="${i}">+ AND condition</button></div>`).join('')}</div><button data-rw-add-rule>+ Add a rule</button><div class="rw-simulation"><b>Test before turning on</b><button data-rw-simulate>Test rules on selected person</button><output data-rw-simulation-result></output><p>Saving settings does not rewrite historical records. Inspect a person to see the matching evidence; automatic processing uses the same server evaluator.</p></div></div></div><div class="rw-studio-footer"><span>Existing stage keys stay stable for historical reports.</span><button class="rw-primary" data-rw-save-config>Save pipeline & rules</button></div></section>`;
    }
    function collectEditor(){
      const q=s=>root.querySelector(s);editor.label=q('[data-rw-config-name]').value;editor.mode=q('[data-rw-config-mode]').value;
      editor.stages.forEach((s,i)=>{s.label=q(`[data-rw-stage-label="${i}"]`).value;s.kind=q(`[data-rw-stage-kind="${i}"]`).value;s.slaDays=Number(q(`[data-rw-stage-sla="${i}"]`).value);s.guidance=q(`[data-rw-stage-guide="${i}"]`).value});
      editor.rules.forEach((r,i)=>{r.from=q(`[data-rw-rule-from="${i}"]`).value;r.to=q(`[data-rw-rule-to="${i}"]`).value;r.all.forEach((a,j)=>{const n=q(`[data-rw-clause="${i}:${j}"]`);a.type=n.querySelector('[data-rw-clause-type]').value;a.key=n.querySelector('[data-rw-clause-key]').value;a.op=n.querySelector('[data-rw-clause-op]').value;a.value=n.querySelector('[data-rw-clause-value]').value})});
    }
    root.addEventListener('change',e=>{
      if(e.target.matches('[data-rw-acquisition-model]')){acquisitionModel=e.target.value;choose(selected);return}
      if(e.target.matches('[data-rw-clause-type]')){
        const n=e.target.closest('[data-rw-clause]'),type=e.target.value;
        if(type==='ledger'){n.querySelector('[data-rw-clause-key]').value='paid_order';n.querySelector('[data-rw-clause-op]').value='exists';n.querySelector('[data-rw-clause-value]').value=''}
        if(type==='event')n.querySelector('[data-rw-clause-op]').value='exists';
      }
    });
    root.addEventListener('click',async e=>{
      const b=e.target.closest('button');if(!b||busy)return;
      if(b.dataset.rwJump){const section=root.querySelector('[data-rw-section="'+b.dataset.rwJump+'"]');if(section){if(section.tagName==='DETAILS')section.open=true;section.scrollIntoView({block:'nearest',behavior: (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth')})}return}
      if(b.hasAttribute('data-rw-list')){original.hidden=!original.hidden;b.textContent=original.hidden?'Show record list':'Hide record list';return}
      if(b.dataset.rwPerson){choose(b.dataset.rwPerson);return}
      if(b.hasAttribute('data-rw-config')){if(!cfg)return;editor=structuredClone(cfg);editorHTML();return}
      if(b.hasAttribute('data-rw-close-editor')){root.querySelector('[data-rw-editor]').hidden=true;return}
      if(b.hasAttribute('data-rw-confirm')){if(pending)commit(pending);return}
      if(b.dataset.rwCommand&&inspect){
        const action=b.dataset.rwCommand,reason=root.querySelector('[data-rw-reason]').value.trim();
        if(!reason){live(root,'Add a decision note so the next person understands the change.',true);return}
        const body={action,requestId:rid(),reason,ifVersion:inspect.evaluation.current.version,configVersion:cfg.version};
        if(action==='move'){
          body.stage=root.querySelector('[data-rw-target]').value;pending=body;
          const panel=root.querySelector('[data-rw-confirm]');panel.hidden=false;panel.innerHTML=`<p><b>${esc(stageName(inspect.evaluation.current.status))} → ${esc(stageName(body.stage))}</b></p><p>${esc(reason)}</p><small>Recorded now. Automation will pause for this person. This changes their recorded pipeline outcome, not a Google conversion or an order’s revenue.</small><button class="rw-primary" data-rw-confirm>Confirm this change</button>`;return;
        }
        if(action==='assign'){body.owner=root.querySelector('[data-rw-owner]').value;body.nextAction=root.querySelector('[data-rw-next]').value}
        commit(body);return;
      }
      const editing=b.closest('[data-rw-editor]');if(!editing)return;collectEditor();
      if(b.hasAttribute('data-rw-simulate')){
        if(!selected){live(root,'Select a person on the board, then test your draft rules.',true);return}
        try{const v=await api(base+'simulate/'+encodeURIComponent(selected),{pipeline:editor},data.csrf);root.querySelector('[data-rw-simulation-result]').textContent=v.reason+(v.matches.length?' Destination: '+stageName(v.matches[0].to):'')+' · Test only. No record changed.'}catch(err){live(root,err.message,true)}return;
      }
      if(b.hasAttribute('data-rw-add-stage'))editor.stages.splice(Math.max(0,editor.stages.findIndex(x=>x.kind==='won')),0,{key:'stage_'+rid().replaceAll('-','').slice(0,10),label:'New stage',kind:'open',slaDays:7,guidance:''});
      else if(b.hasAttribute('data-rw-add-rule'))editor.rules.push({id:'rule_'+rid().replaceAll('-','').slice(0,10),from:editor.stages[0].key,to:editor.stages[1].key,all:[{type:'field',key:'',op:'equals',value:''}]});
      else if(b.hasAttribute('data-rw-remove-rule'))editor.rules.splice(Number(b.dataset.rwRemoveRule),1);
      else if(b.hasAttribute('data-rw-add-clause'))editor.rules[Number(b.dataset.rwAddClause)].all.push({type:'field',key:'',op:'equals',value:''});
      else if(b.hasAttribute('data-rw-remove-clause')){const [i,j]=b.dataset.rwRemoveClause.split(':').map(Number);editor.rules[i].all.splice(j,1)}
      else if(b.hasAttribute('data-rw-stage-up')||b.hasAttribute('data-rw-stage-down')){const up=b.hasAttribute('data-rw-stage-up'),i=Number(up?b.dataset.rwStageUp:b.dataset.rwStageDown),n=i+(up?-1:1);if(n>=0&&n<editor.stages.length)[editor.stages[i],editor.stages[n]]=[editor.stages[n],editor.stages[i]]}
      else if(b.hasAttribute('data-rw-save-config')){
        b.disabled=true;
        try{cfg=await api(base+'config',{pipeline:editor,ifVersion:cfg.version},data.csrf);board();root.querySelector('[data-rw-editor]').hidden=true;if(selected)await choose(selected);live(root,'Client stage definitions and rules saved.')}
        catch(err){live(root,err.message,true)}finally{b.disabled=false}return;
      }else return;editorHTML();
    });
    root.addEventListener('dragstart',e=>{const person=e.target.closest('[data-rw-person]'),stage=e.target.closest('[data-rw-stage-index]');dragId=person?{person:person.dataset.rwPerson}:stage?{stage:Number(stage.dataset.rwStageIndex)}:null;if(dragId)e.dataTransfer.setData('text/plain','september-workflow')});
    root.addEventListener('dragover',e=>{if(dragId&&e.target.closest('[data-rw-lane],[data-rw-stage-index]'))e.preventDefault()});
    root.addEventListener('drop',e=>{const target=e.target.closest('[data-rw-lane],[data-rw-stage-index]');if(!target||!dragId)return;e.preventDefault();if(dragId.person&&target.dataset.rwLane&&target.dataset.rwLane!=='__unmapped')choose(dragId.person,target.dataset.rwLane);else if(dragId.stage!==undefined&&target.dataset.rwStageIndex!==undefined){collectEditor();const [s]=editor.stages.splice(dragId.stage,1);editor.stages.splice(Number(target.dataset.rwStageIndex),0,s);editorHTML()}dragId=null});
    api(base+'config').then(c=>{cfg=c;board()}).catch(e=>live(root,e.message,true));
  }
  function setupMeasurement(){
    const root=document.querySelector('[data-ex-workspace]');if(!root||root.dataset.rwReady)return;root.dataset.rwReady='1';root.classList.add('rw-measure-active');
    const slug=document.getElementById('rw-measurement-data')?json('rw-measurement-data').slug:location.pathname.match(/^\/c\/([^/]+)/)?.[1];
    const sectionHolder=root.querySelector('.ex-sections');if(!sectionHolder)return;
    let saved={version:0,views:[]},csrf='',drag=null,busy=false;
    const channels=[...root.querySelectorAll('.ex-channel')].map(node=>({name:node.querySelector('h3').textContent,detail:node.querySelector('.ex-channel-coverage p')?.textContent||'',href:node.querySelector('a')?.getAttribute('href'),values:Object.fromEntries([...node.querySelectorAll('dl>div')].map(d=>[d.querySelector('dt')?.textContent,d.querySelector('dd')?.textContent]))}));
    const allCols=[...new Set(channels.flatMap(c=>Object.keys(c.values)))];
    let columns=['Recorded people','Won','Lost','Open','Win rate · closed','Won / all records','Share of all wins','Net revenue','Spend'].filter(c=>allCols.includes(c));if(!columns.length)columns=allCols.slice(0,8);
    const toolbar=document.createElement('section');toolbar.className='rw-measure-tools';toolbar.innerHTML=`<div><span class="rw-kicker">YOUR MEASUREMENT WORKSPACE</span><h2>Follow the outcome. Find the opportunity.</h2><p>Channel context, client-defined stages and the evidence behind both.</p></div><div class="rw-actions"><button data-rw-build>Build your view ⠿</button><button data-rw-export>Export channel table ↓</button></div><div data-rw-saved></div><div data-rw-builder hidden></div><p data-rw-live role="status"></p>`;root.prepend(toolbar);
    const sourceRows=root.querySelectorAll('.ex-channel');sourceRows.forEach(n=>n.hidden=true);
    const channelSection=root.querySelector('[data-ex-section="channels"]');const table=document.createElement('div');table.className='rw-channel-table';channelSection?.append(table);
    let filter='';
    const cleanCSV=s=>{s=String(s??'');if(/^[=+@\-]/.test(s))s="'"+s;return '"'+s.replaceAll('"','""')+'"'};
    function currentView(){return {name:'',order:[...sectionHolder.children].map(s=>s.dataset.exSection),hidden:[...sectionHolder.children].filter(s=>s.hidden).map(s=>s.dataset.exSection),columns:[...columns]}}
    function tableHTML(){
      const shown=channels.filter(c=>c.name.toLocaleLowerCase().includes(filter));
      table.innerHTML=`<p class="rw-table-hint">Drag column headers to reorder. Percentages retain their named denominators.</p><div class="rw-table-scroll"><table><thead><tr><th>Channel</th>${columns.map((c,i)=>`<th draggable="true" data-rw-col="${i}" scope="col">⠿ ${esc(c)}</th>`).join('')}</tr></thead><tbody>${shown.map(c=>`<tr><th scope="row"><strong>${esc(c.name)}</strong><details><summary>Definition & evidence</summary><p>${esc(c.detail)}</p>${c.href?`<a href="${esc(c.href)}">Open associated people ↗</a>`:''}</details></th>${columns.map(k=>`<td class="${k==='Won'?'rw-won-value':''}">${esc(c.values[k]??'Unavailable')}</td>`).join('')}</tr>`).join('')||`<tr><td colspan="${columns.length+1}">No channels match this view.</td></tr>`}</tbody></table></div>`;
    }
    function build(){
      const box=toolbar.querySelector('[data-rw-builder]');box.innerHTML=`<div class="rw-builder-grid"><div><h3>Compose the page</h3><p>Drag sections, or use the arrow controls. Hide sections you do not need.</p>${[...sectionHolder.children].map(s=>`<label class="rw-section-choice" draggable="true" data-rw-section-choice="${s.dataset.exSection}"><span>⠿</span><input type="checkbox" data-rw-section-visible="${s.dataset.exSection}" ${s.hidden?'':'checked'}>${esc(s.querySelector('h2')?.textContent)}</label>`).join('')}</div><div><h3>Choose your channel columns</h3><div class="rw-column-choices">${allCols.map(k=>`<label><input type="checkbox" data-rw-column="${esc(k)}" ${columns.includes(k)?'checked':''}>${esc(k)}</label>`).join('')}</div></div><div><h3>Save for your next decision</h3><label>View name<input data-rw-view-name placeholder="e.g. Weekly channel review" maxlength="80"></label><button class="rw-primary" data-rw-save-view>Save personal view</button><p>Saved per client and signed-in person. Values are always read fresh.</p></div></div>`;
    }
    function presets(){toolbar.querySelector('[data-rw-saved]').innerHTML=saved.views.map((v,i)=>`<span class="rw-preset"><button data-rw-apply-view="${i}">${esc(v.name)}</button><button aria-label="Delete ${esc(v.name)}" data-rw-delete-view="${i}">×</button></span>`).join('')}
    function apply(v){columns=[...new Set(v.columns.map(k=>k.startsWith('CAC · ')?k.replace('CAC · ','Cost per goal · '):k))].filter(k=>allCols.includes(k));v.order.forEach(id=>{const s=[...sectionHolder.children].find(s=>s.dataset.exSection===id);if(s){sectionHolder.append(s);s.hidden=v.hidden.includes(id)}});tableHTML();build()}
    root.addEventListener('input',e=>{if(e.target.matches('[data-ex-channel-search]')){filter=e.target.value.trim().toLocaleLowerCase();tableHTML();sourceRows.forEach(n=>n.hidden=true)}});
    toolbar.addEventListener('change',e=>{
      if(e.target.dataset.rwColumn){const k=e.target.dataset.rwColumn;columns=e.target.checked?[...columns,k]:columns.filter(c=>c!==k);tableHTML()}
      if(e.target.dataset.rwSectionVisible){const id=e.target.dataset.rwSectionVisible;const sections=[...sectionHolder.children];if(!e.target.checked&&sections.filter(s=>!s.hidden).length===1){e.target.checked=true;live(toolbar,'Keep at least one section visible.',true);return}sections.find(s=>s.dataset.exSection===id).hidden=!e.target.checked}
    });
    toolbar.addEventListener('click',async e=>{
      const b=e.target.closest('button');if(!b||busy)return;
      if(b.hasAttribute('data-rw-build')){const box=toolbar.querySelector('[data-rw-builder]');build();box.hidden=!box.hidden;return}
      if(b.dataset.rwApplyView!==undefined){apply(saved.views[Number(b.dataset.rwApplyView)]);live(toolbar,'Saved view applied. Reporting values and account totals are unchanged.');return}
      if(b.hasAttribute('data-rw-save-view')||b.hasAttribute('data-rw-delete-view')){
        const del=b.dataset.rwDeleteView,body=del!==undefined?{action:'delete',name:saved.views[Number(del)].name}:{view:{...currentView(),name:toolbar.querySelector('[data-rw-view-name]').value}};
        busy=true;b.disabled=true;
        try{saved=await api('/c/'+slug+'/measurement/views',{...body,ifVersion:saved.version},csrf);presets();live(toolbar,'Personal view saved across devices.')}
        catch(err){live(toolbar,err.message,true)}finally{busy=false;b.disabled=false}return;
      }
      if(b.hasAttribute('data-rw-export')){const rows=[['Channel',...columns],...channels.filter(c=>c.name.toLocaleLowerCase().includes(filter)).map(c=>[c.name,...columns.map(k=>c.values[k]??'Unavailable')])];const blob=new Blob([rows.map(r=>r.map(cleanCSV).join(',')).join('\n')],{type:'text/csv'}),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='september-channel-evidence.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}
    });
    root.addEventListener('dragstart',e=>{const col=e.target.closest('[data-rw-col]'),s=e.target.closest('[data-rw-section-choice]');drag=col?{col:Number(col.dataset.rwCol)}:s?{section:s.dataset.rwSectionChoice}:null;if(drag)e.dataTransfer.setData('text/plain','september-measurement')});
    root.addEventListener('dragover',e=>{if(drag&&e.target.closest('[data-rw-col],[data-rw-section-choice]'))e.preventDefault()});
    root.addEventListener('drop',e=>{if(!drag)return;const col=e.target.closest('[data-rw-col]'),s=e.target.closest('[data-rw-section-choice]');e.preventDefault();if(col&&drag.col!==undefined){const [c]=columns.splice(drag.col,1);columns.splice(Number(col.dataset.rwCol),0,c);tableHTML()}else if(s&&drag.section){const nodes=[...sectionHolder.children],a=nodes.find(n=>n.dataset.exSection===drag.section),b=nodes.find(n=>n.dataset.exSection===s.dataset.rwSectionChoice);if(a&&b&&a!==b)sectionHolder.insertBefore(a,nodes.indexOf(a)<nodes.indexOf(b)?b.nextSibling:b);build()}drag=null;live(toolbar,'Layout changed. Save a personal view to keep this arrangement across devices.')});
    tableHTML();if(slug)api('/c/'+slug+'/measurement/views').then(v=>{saved=v;csrf=v.csrf;presets()}).catch(e=>live(toolbar,'Saved views unavailable: '+e.message,true));
  }
  function boot(){setupPeople();setupMeasurement()}
  document.addEventListener('DOMContentLoaded',boot);document.addEventListener('turbo:load',boot);document.addEventListener('turbo:frame-load',boot);if(document.readyState!=='loading')boot();
})();
