(function(global){
  'use strict';
  const C=global.SeptemberStudioCore;
  const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const uid=()=>crypto.randomUUID();
  const button=(label,action,primary=false,extra='')=>`<button type="button" class="gs-btn ${primary?'gs-primary':''}" data-gs="${action}" ${extra}>${label}</button>`;
  const download=(name,object)=>{const u=URL.createObjectURL(new Blob([JSON.stringify(object,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=u;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(u),1000);};
  function localAdapter(scope){
    const key='september-studio:v1:'+scope;
    let dbPromise;
    function db(){return dbPromise||(dbPromise=new Promise((resolve,reject)=>{const r=indexedDB.open('september-studio-media-v1',1);r.onupgradeneeded=()=>r.result.createObjectStore('media',{keyPath:'key'});r.onsuccess=()=>resolve(r.result);r.onerror=()=>reject(r.error);}));}
    async function mediaOp(mode,fn){const database=await db();return new Promise((resolve,reject)=>{const t=database.transaction('media',mode),r=fn(t.objectStore('media'));let value;r.onsuccess=()=>{value=r.result;};t.oncomplete=()=>resolve(value);t.onerror=()=>reject(t.error);t.onabort=()=>reject(t.error||new Error('Media save cancelled'));});}
    return {mode:'local',
      async load(){return JSON.parse(localStorage.getItem(key)||'null');},
      async save(state){localStorage.setItem(key,JSON.stringify(state));},
      async media(){return (await mediaOp('readonly',s=>s.getAll())).filter(x=>x.scope===scope).map(x=>({...x.asset,blob:x.blob}));},
      async putMedia(asset,blob){await mediaOp('readwrite',s=>s.put({key:scope+':'+asset.id,scope,asset,blob}));return asset;},
      async removeMedia(id){await mediaOp('readwrite',s=>s.delete(scope+':'+id));}
    };
  }
  const STUDIO_UNREAD_READ='This could not be read just now. Try again in a minute.',STUDIO_UNREAD_WRITE='The answer could not be read. Reload the page to check before you try again.';
  function httpAdapter({baseUrl,csrf}){
    const base=new URL(baseUrl,location.href);if(base.origin!==location.origin)throw new Error('Studio API must be same origin.');
    /* Round 925: an answer that is not JSON (a server error page, or the sign in page after a session ends) says a plain sentence, never the browser's parse error. A write never claims it did not land. */
    async function request(path,options={}){const write=String(options.method||'GET').toUpperCase()!=='GET';const r=await fetch(base.href.replace(/\/$/,'')+path,{credentials:'same-origin',...options,headers:{'X-CSRF-Token':csrf,...options.headers}});if(r.status===204)return null;const data=await r.json().catch(e=>{if(e&&e.name==='AbortError')throw e;return undefined;});if(data===undefined)throw Object.assign(new Error(write?STUDIO_UNREAD_WRITE:STUDIO_UNREAD_READ),{unread:true});if(!r.ok)throw new Error(data?.message||'Request failed ('+r.status+').');return data;}
    const json=(path,value)=>request(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(value)});
    return {mode:'connected',load:()=>request('/draft'),save:state=>json('/draft',state),media:()=>request('/media'),
      putMedia(asset,blob){const form=new FormData();form.append('file',blob,asset.name);form.append('role',asset.role);form.append('localId',asset.id);return request('/media',{method:'POST',body:form});},
      removeMedia:id=>request('/media/'+encodeURIComponent(id),{method:'DELETE'}),
      validate:plan=>json('/validate',plan),
      publish:approval=>json('/publish',approval),
      createConversionAction:payload=>json('/conversion-action',payload),
      manageView:(view,payload)=>json('/manage/'+encodeURIComponent(view),payload),
      manageMeta:()=>request('/manage-meta'),
      saveManageColumns:(view,columns)=>json('/manage-columns',{view:view,columns:columns})
    };
  }
  async function mount(root,{client,adapter,snapshot}){
    if(!root||!client||!adapter)throw new Error('Root, scoped client context and adapter are required.');
    const dialog=document.createElement('dialog');dialog.className='gs-modal';dialog.setAttribute('aria-labelledby','gs-title');document.body.append(dialog);
    // Round 45: the Search builder matches Performance Max. Three steps with
    // "N to fix" badges, one combined Campaign step, an Ad groups step with a
    // tab per ad group (many ad groups now, each its own keywords and RSA
    // copy in per line rows with character counters), and Review.
    const SEARCH_STEPS=['Campaign','Ad groups','Review'];
    const LAST_STEP=SEARCH_STEPS.length-1;
    const TEXT_MAX={headlines:30,descriptions:90};
    const STEP_OF={name:0,dailyBudget:0,budgetType:0,currency:0,goalMode:0,bidding:0,startDate:0,endDate:0,geoTargetType:0,locations:0,languageId:0,finalUrl:0,negativeKeywords:0,negativeMatch:0,groups:1};
    const newGroup=i=>({name:'Ad group '+(i+1),headlines:['','',''],descriptions:['',''],keywords:'',matchType:'PHRASE'});
    let groupTab=0;
    let mode='builder',step=0,category='All checks',filter='all',inspected=null,media=[],opener=null,busy=false,validation=null,saveTimer,saveTail=Promise.resolve(),draft,queue=[],pmaxEl=null,pmaxReady=false,pmaxError='',stdEl=null,stdType='',stdReady=false,stdError='';
    const GEO=global.SeptemberGeoPicker;
    // Location panel transient state (chosen ids live in the draft).
    let geoQuery='',geoResults=[],geoLoading=false,geoError='',geoOptionsOpen=false,geoMode='location',geoModalOpen=false,geoSeq=0,geoTimer=null;
    // Round 154b: "Enter another location" snapped back to United States, because the
    // preset is derived from the draft and the draft still held the country; the
    // Add locations button never showed. Same fix as Performance Max (Sep 16): this
    // interface flag is the way in, and choosing it opens the picker.
    let geoCustom=false;
    let convOpen=false,convMsg='',convOk=false,convForm={name:'',type:'WEBPAGE',category:'DEFAULT',countingType:'ONE_PER_CLICK',defaultValue:'',alwaysUseDefault:false,viewThroughDays:'30'};
    // Round 57 (Jefe): audit and queue are Create campaign dialog modes, not
    // Manage views. Round 52 listed them here, so clicking Account audit or
    // Review queue in the studio navigated to /manage?open=audit, and the
    // Manage picker's own audit tile points back at /studio?open=audit, which
    // made the pair a redirect loop. Only real Manage views belong in this list.
    const MANAGE_MODES=['manage','campaigns','adgroups','ads','assetgroups','keywords','searchterms','assets','assetperformance','audience','neglists'];
    const CONV_TYPES=[['WEBPAGE','Website (tag on the site)'],['WEBSITE_CALL','Calls from a website number'],['CLICK_TO_CALL','Calls from a call ad or asset'],['UPLOAD_CLICKS','Offline / CRM import (by click)'],['UPLOAD_CALLS','Offline import (by call)']];
    const CONV_CATEGORIES=['DEFAULT','PURCHASE','LEAD','SUBMIT_LEAD_FORM','QUALIFIED_LEAD','CONVERTED_LEAD','BOOK_APPOINTMENT','REQUEST_QUOTE','SIGNUP','CONTACT','PHONE_CALL_LEAD','ADD_TO_CART','BEGIN_CHECKOUT','SUBSCRIBE_PAID','PAGE_VIEW','DOWNLOAD','GET_DIRECTIONS','OUTBOUND_CLICK','ENGAGEMENT','OTHER'];
    const objectUrls=new Set();
    const fresh=()=>({id:uid(),revision:1,type:'SEARCH',name:'',customerId:client.customerId,currency:client.currency,goalMode:'ACCOUNT_DEFAULT',conversionActionIds:[],dailyBudget:'',bidding:'MAXIMIZE_CONVERSIONS',targetCpa:'',targetRoasPercent:'',cpcCeiling:'',impressionSharePercent:'',impressionLocation:'TOP_OF_PAGE',startDate:client.accountToday||new Date().toLocaleDateString('en-CA'),endDate:'',locations:[GEO.US.id],excludedLocations:[],geoTargetType:'PRESENCE_OR_INTEREST',proximities:[],allCountries:false,geoDisplay:{[GEO.US.id]:{id:GEO.US.id,name:GEO.US.name,canonicalName:GEO.US.name,reach:null,targetType:'Country'}},languageId:client.languages[0]?.id||'',finalUrl:'',budgetType:'DAILY',groups:[newGroup(0)],negativeKeywords:'',negativeMatch:'PHRASE',groupName:'',headlines:'',descriptions:'',keywords:'',matchType:'PHRASE',businessName:'',longHeadlines:'',searchThemes:'',assetIds:[],urlExpansion:false});
    // A draft saved before round 45 carried one flat ad group; it becomes the
    // first entry of groups so nothing anyone typed is lost.
    function normalizeDraft(){
      // 2026-09-14: a draft saved before the new strategies exist has none of
      // their target keys, so the inputs would render undefined and the
      // strategy would look broken on a restored draft. Fill them in as empty.
      for(const k of ['targetCpa','targetRoasPercent','cpcCeiling','impressionSharePercent'])
        if(typeof draft[k]!=='string')draft[k]='';
      if(!draft.impressionLocation)draft.impressionLocation='TOP_OF_PAGE';
      // Saved Search drafts predate the shared geo picker. Preserve their
      // selected location instead of silently converting them to worldwide.
      if(!Array.isArray(draft.locations))draft.locations=draft.locationId?[String(draft.locationId)]:[];
      draft.locations=[...new Set(draft.locations.map(String))];
      if(!Array.isArray(draft.excludedLocations))draft.excludedLocations=[];
      draft.excludedLocations=draft.excludedLocations.map(String).filter(id=>!draft.locations.includes(id));
      if(!Array.isArray(draft.proximities))draft.proximities=[];
      if(!draft.geoDisplay||typeof draft.geoDisplay!=='object'||Array.isArray(draft.geoDisplay))draft.geoDisplay={};
      if(!draft.geoTargetType)draft.geoTargetType='PRESENCE';
      if(typeof draft.allCountries!=='boolean')draft.allCountries=false;
      if(draft.type!=='SEARCH')return;
      if(!Array.isArray(draft.groups)||!draft.groups.length){
        const toRows=(v,min)=>{const r=String(v||'').split('\n').map(s=>s.trim()).filter(Boolean);while(r.length<min)r.push('');return r;};
        draft.groups=[{name:draft.groupName||'Ad group 1',headlines:toRows(draft.headlines,3),descriptions:toRows(draft.descriptions,2),keywords:String(draft.keywords||''),matchType:draft.matchType||'PHRASE'}];
      }
      draft.groups.forEach((g,i)=>{if(!Array.isArray(g.headlines))g.headlines=['','',''];if(!Array.isArray(g.descriptions))g.descriptions=['',''];if(typeof g.keywords!=='string')g.keywords='';if(!g.matchType)g.matchType='PHRASE';if(!String(g.name||'').trim())g.name='Ad group '+(i+1);});
      if(typeof draft.negativeKeywords!=='string')draft.negativeKeywords='';
      if(!draft.negativeMatch)draft.negativeMatch='PHRASE';
    }
    draft=fresh();
    // ---- shared location panel (same picker as every other builder) ----
    function geoItem(id){return draft.geoDisplay[String(id)]||{id:String(id),name:String(id),canonicalName:String(id),reach:null,targetType:''};}
    function geoPreset(){if(geoCustom)return'CUSTOM';if(draft.allCountries)return'ALL';const L=(draft.locations||[]).map(String);if(L.length===1&&L[0]===GEO.US.id)return'US';if(L.length===2&&L.indexOf(GEO.US.id)>=0&&L.indexOf(GEO.CA.id)>=0)return'US_CA';return'CUSTOM';}
    function geoState(){return{preset:geoPreset(),presence:draft.geoTargetType,optionsOpen:geoOptionsOpen,mode:geoMode,modalOpen:geoModalOpen,query:geoQuery,results:geoResults,loading:geoLoading,error:geoError,chosen:(draft.locations||[]).map(geoItem),excluded:(draft.excludedLocations||[]).map(geoItem),proximities:draft.proximities||[]};}
    function repaintGeoResults(){const box=dialog.querySelector('[data-geo-results]');if(box)box.innerHTML=GEO.resultsHtml(geoState());}
    function runGeoSearch(){clearTimeout(geoTimer);const q=geoQuery.trim();if(q.length<2){geoResults=[];geoLoading=false;geoError='';repaintGeoResults();return;}geoLoading=true;geoError='';repaintGeoResults();const seq=++geoSeq;geoTimer=setTimeout(async()=>{try{const r=await fetch('/c/'+encodeURIComponent(client.slug)+'/geo/suggest?q='+encodeURIComponent(q),{credentials:'same-origin',headers:{Accept:'application/json'}});let out=null;try{out=await r.json();}catch(e){out=null;}if(seq!==geoSeq)return;geoLoading=false;if(!r.ok){geoResults=[];geoError=(out&&(out.error||out.message))||STUDIO_UNREAD_READ;}else if(out&&out.state==='complete'){geoResults=out.items||[];geoError='';}else{geoResults=[];geoError=(out&&out.error)||(out?'The location search is unavailable right now.':STUDIO_UNREAD_READ);}}catch(e){if(seq!==geoSeq)return;geoLoading=false;geoResults=[];geoError='The location search could not run: '+e.message;}repaintGeoResults();},300);}
    function geoRemember(item){draft.geoDisplay[String(item.id)]={id:String(item.id),name:item.name,canonicalName:item.canonicalName||item.name,reach:(item.reach===undefined?null:item.reach),targetType:item.targetType||'',parents:Array.isArray(item.parents)?item.parents.slice():[]};}
    function applyGeoPreset(v){if(v==='ALL'){draft.allCountries=true;draft.locations=[];draft.excludedLocations=[];}else if(v==='US'){draft.allCountries=false;draft.locations=[GEO.US.id];geoRemember({id:GEO.US.id,name:GEO.US.name,targetType:'Country'});}else if(v==='US_CA'){draft.allCountries=false;draft.locations=[GEO.US.id,GEO.CA.id];geoRemember({id:GEO.US.id,name:GEO.US.name,targetType:'Country'});geoRemember({id:GEO.CA.id,name:GEO.CA.name,targetType:'Country'});}else{draft.allCountries=false;geoCustom=true;geoModalOpen=true;geoMode='location';}if(v!=='CUSTOM')geoCustom=false;changed();render();}
    function addRadius(){const get=k=>{const el=dialog.querySelector('[data-geo-radius="'+k+'"]');return el?String(el.value).trim():'';};const radius=get('radius'),unit=get('unit')||'MILES',place=get('place'),country=get('country')||'US';if(!radius||isNaN(Number(radius))||!place){status('A radius needs a distance and a zip code or city.',true);return;}draft.proximities.push({radius:radius,unit:unit,place:place,countryCode:country});changed();render();}
    function handleGeoClick(e){const opt=e.target.closest('[data-geo-options-toggle]');if(opt){geoOptionsOpen=!geoOptionsOpen;render();return true;}const open=e.target.closest('[data-geo-open]');if(open){geoModalOpen=true;geoMode='location';render();return true;}const done=e.target.closest('[data-geo-done]');if(done){closeGeo();return true;}const tab=e.target.closest('[data-geo-tab]');if(tab){geoMode=tab.getAttribute('value');render();return true;}const inc=e.target.closest('[data-geo-inc]');if(inc){const id=String(inc.dataset.id);const r=geoResults.find(x=>String(x.id)===id);if(r){geoRemember(r);if(draft.locations.indexOf(id)<0)draft.locations.push(id);draft.excludedLocations=draft.excludedLocations.filter(x=>x!==id);changed();render();}return true;}const exc=e.target.closest('[data-geo-exc]');if(exc){const id=String(exc.dataset.id);const r=geoResults.find(x=>String(x.id)===id);if(r){geoRemember(r);if(draft.excludedLocations.indexOf(id)<0)draft.excludedLocations.push(id);draft.locations=draft.locations.filter(x=>x!==id);changed();render();}return true;}const rem=e.target.closest('[data-geo-remove]');if(rem){draft.locations=draft.locations.filter(x=>x!==String(rem.dataset.id));changed();render();return true;}const unx=e.target.closest('[data-geo-unexclude]');if(unx){draft.excludedLocations=draft.excludedLocations.filter(x=>x!==String(unx.dataset.id));changed();render();return true;}const radd=e.target.closest('[data-geo-radius-add]');if(radd){addRadius();return true;}const prem=e.target.closest('[data-geo-prox-remove]');if(prem){draft.proximities.splice(Number(prem.dataset.i),1);changed();render();return true;}return false;}
    // 2026-09-14 (Jefe): this rendered after the footer, so a refusal from
    // Google sat below the action bar, in small text, past the end of the
    // dialog. I only found the campaign date refusal by scrolling past the
    // buttons. It now sits directly under the title, carries an error tint
    // rather than a colour swap on muted help text, and pulls the dialog and
    // focus to itself when it is an error, so a refusal cannot be missed.
    function status(message,error=false){const el=dialog.querySelector('[data-status]');if(!el)return;
      el.textContent=message;el.classList.toggle('gs-status-bad',!!error&&!!message);
      el.setAttribute('role',error?'alert':'status');
      if(error&&message){try{dialog.scrollTop=0;}catch(e){}try{el.focus({preventScroll:true});}catch(e){}}}
    function save(){clearTimeout(saveTimer);if(startupError){status(startupError,true);return Promise.reject(new Error(startupError));}const state=structuredClone({draft,queue});saveTail=saveTail.catch(()=>{}).then(()=>adapter.save(state));return saveTail.catch(e=>{status(e.unread?e.message:'Draft not saved: '+e.message,true);throw e;});}
    function changed(){draft.revision++;validation=null;saveTimer=setTimeout(()=>save().catch(()=>{}),350);}
    function hydrate(a){if(a.blob){a.url=URL.createObjectURL(a.blob);objectUrls.add(a.url);}return a;}
    let startupError='';
    try{const [saved,assets]=await Promise.all([adapter.load(),adapter.media()]);if(saved?.draft?.customerId===client.customerId&&saved.draft.currency===client.currency){draft=saved.draft;queue=saved.queue||[];}media=assets.map(hydrate);}catch(e){startupError='Saved workspace could not be loaded: '+e.message;}
    normalizeDraft();
    function field(name,label,{type='text',options,area=false,hint='',full=false}={}){
      const attrs=`name="${name}" id="gs-${name}"`;
      return `<label class="gs-field ${full?'gs-full':''}" for="gs-${name}">${label}${options?`<select ${attrs}>${options.map(o=>`<option value="${esc(o.id)}" ${draft[name]===o.id?'selected':''}>${esc(o.label)}</option>`).join('')}</select>`:area?`<textarea ${attrs}>${esc(draft[name])}</textarea>`:`<input ${attrs} type="${type}" value="${esc(draft[name])}" ${type==='date'?'': 'autocomplete="off"'}>`}${hint?`<small>${hint}</small>`:''}</label>`;
    }
    function assetsHtml(){return `<div class="gs-drop" data-drop><p><strong>Add creative to September</strong></p><p class="gs-muted">JPEG or PNG · up to 5,120 KB each · originals stay in your library</p><input aria-label="Choose creative images" type="file" accept="image/jpeg,image/png" multiple data-files><p class="gs-muted">${adapter.mode==='local'?'Saved in this browser. Nothing is uploaded to Google.':'Saved to your September account. Google asset creation happens through the publishing service.'}</p></div><div class="gs-media">${media.map(a=>`<article class="gs-asset"><img loading="lazy" src="${esc(a.url||'')}" alt="${esc(a.name)}"><p>${esc(a.name)}</p><small>${a.width} × ${a.height} · ${Math.ceil(a.bytes/1024)} KB</small><select aria-label="Role for ${esc(a.name)}" data-role="${esc(a.id)}">${Object.entries(C.IMAGE_RULES).map(([r,v])=>`<option value="${r}" ${a.role===r?'selected':''}>${v.label}</option>`).join('')}</select><label><input type="checkbox" data-asset="${esc(a.id)}" ${draft.assetIds.includes(a.id)?'checked':''}>Use in this campaign</label><small>${esc(C.imageProblems(a).join(' ')||'Ready for platform validation')}</small><div class="gs-row">${button('Create crop','crop',false,`data-id="${esc(a.id)}"`)}${button('Remove','remove',false,`data-id="${esc(a.id)}"`)}</div></article>`).join('')||'<p class="gs-empty">Your creative library is empty.</p>'}</div><div class="gs-banner">Video needs a separate upload and processing flow. This package supports image assets; it does not silently turn a local video into a Google asset. PMax video policy and asset requirements must be checked before publish.</div>`;}
    // ---- Round 45: the Search builder, shaped like Performance Max ----
    function stepErrors(){const errs=C.validateDraft(draft,client,media);const by=[0,0,0];errs.forEach(e=>{const s=STEP_OF[e.field];by[s===undefined?0:s]++;});return {errs,by};}
    function rail(){
      const {errs,by}=stepErrors();
      return `<nav class="gs-rail" aria-label="Campaign builder steps">${SEARCH_STEPS.map((label,i)=>{
        const total=i===LAST_STEP?errs.length:by[i];
        const done=total===0;
        const note=i===LAST_STEP?(done?'Nothing outstanding':errs.length+' to fix'):(done?'Complete':total+' to fix');
        return `<button type="button" class="gs-step${i===step?' is-current':''}${done?' is-done':''}" data-gs="step" data-step="${i}" ${i===step?'aria-current="step"':''}><span class="gs-stepno">${done?'\u2713':i+1}</span><span class="gs-steptext"><span class="gs-steplabel">${esc(label)}</span><span class="gs-stepnote">${esc(note)}</span></span></button>`;
      }).join('')}</nav>`;
    }
    function copyRow(role,gi,ci,value,chars,removable){
      const n=[...String(value||'')].length;
      return `<div class="gs-line"><input type="text" data-copy="${role}" data-gi="${gi}" data-ci="${ci}" value="${esc(value||'')}" autocomplete="off" aria-label="${role==='headlines'?'Headline':'Description'} ${ci+1}"><span class="gs-count${n>chars?' is-over':''}" data-count data-max="${chars}">${n}/${chars}</span>${button('Remove','copy-remove',false,`data-role="${role}" data-gi="${gi}" data-ci="${ci}" ${removable?'':'disabled'}`)}</div>`;
    }
    // Round 46: the account's saved text assets, offered as reuse. A text
    // asset carries no role in Google's model, so the field decides what
    // fits by length; a failed read is not an empty menu, it is simply no
    // menu, and the operator types as before.
    function savedTextFits(chars){
      const ta=client.textAssets;
      if(!ta||ta.state!=='complete')return [];
      const seen=new Set(),out=[];
      for(const a of ta.items||[]){const t=String(a.text||'').trim();if(!t||[...t].length>chars||seen.has(t))continue;seen.add(t);out.push(t);if(out.length>=100)break;}
      return out;
    }
    function savedSelect(role,gi,chars){
      const opts=savedTextFits(chars);
      if(!opts.length)return '';
      return `<select class="gs-saved" data-saved-copy data-role="${role}" data-gi="${gi}" aria-label="Insert a saved ${role==='headlines'?'headline':'description'}"><option value="">Insert a saved asset\u2026</option>${opts.map(t=>`<option value="${esc(t)}">${esc(t.length>60?t.slice(0,57)+'\u2026':t)}</option>`).join('')}</select>`;
    }
    function copyBlock(g,gi,role,label,min,max){
      const arr=Array.isArray(g[role])?g[role]:[];
      const used=arr.filter(x=>String(x||'').trim()).length;
      const chars=TEXT_MAX[role];
      const chip=`<span class="gs-chip ${used>=min&&used<=max?'gs-chip-ok':'gs-chip-warn'}">${used} of ${min}\u2013${max}</span>`;
      return `<div class="gs-copy"><header><h5>${label}</h5><small>${min}\u2013${max} entries \u00b7 ${chars} characters each</small>${chip}${savedSelect(role,gi,chars)}</header>${arr.map((v,ci)=>copyRow(role,gi,ci,v,chars,arr.length>min)).join('')}${button('Add '+label.toLowerCase().replace(/s$/,''),'copy-add',false,`data-role="${role}" data-gi="${gi}" ${arr.length>=max?'disabled':''}`)}</div>`;
    }
    function budgetTypeCards(){
      const total=draft.budgetType==='TOTAL';
      const card=(val,title,desc)=>`<button type="button" class="gs-choice" data-gs="budgettype" data-val="${val}" aria-pressed="${(val==='TOTAL')===total}"><strong>${title}</strong><span>${desc}</span></button>`;
      return `<div class="gs-choices">${card('DAILY','Average daily budget','An average amount Google spends per day. No start or end date required.')}${card('TOTAL','Total campaign budget','A fixed amount spent across the campaign. Needs a start and an end date.')}</div>`;
    }
    function budgetField(){
      const total=draft.budgetType==='TOTAL';
      return `<label class="gs-field" for="gs-dailyBudget">${total?'Total budget':'Daily budget'} (${esc(client.currency)})<input name="dailyBudget" id="gs-dailyBudget" type="text" inputmode="decimal" value="${esc(draft.dailyBudget)}" autocomplete="off"><small>A decimal amount in the account currency.${total?' Spent over the campaign’s start to end window.':''}</small></label>`;
    }
    function conversionSection(){
      const mode=draft.goalMode||'ACCOUNT_DEFAULT';
      const card=(val,title,desc)=>`<button type="button" class="gs-choice" data-gs="goalmode" data-val="${val}" aria-pressed="${mode===val}"><strong>${title}</strong><span>${desc}</span></button>`;
      const modes=`<div class="gs-choices">${card('ACCOUNT_DEFAULT','Account default goals','Optimize toward the account’s primary conversion goals, whatever they are at serve time.')}${card('SELECTED_ACTIONS','Specific conversion actions','Pin one or more conversion actions this campaign optimizes toward.')}</div>`;
      if(mode!=='SELECTED_ACTIONS')return modes;
      const goals=client.goals||[];
      const chosen=draft.conversionActionIds||[];
      const rows=goals.map(g=>`<label class="gs-convrow"><input type="checkbox" data-conv data-id="${esc(g.id)}" ${chosen.includes(g.id)?'checked':''}> <span>${esc(g.label)}</span>${g.primary?' <span class="gs-chip gs-chip-ok">account primary</span>':''}${g.hasValue?' <span class="gs-chip">has value</span>':''}</label>`).join('');
      const list=goals.length?`<div class="gs-convlist">${rows}</div>`:`<p class="gs-muted">No conversion actions were read for this account. Create one below, or use account default goals.</p>`;
      return modes+list+conversionCreateForm();
    }
    function conversionCreateForm(){
      if(!convOpen)return `<div class="gs-row">${button('New conversion action','conv-open')}</div>`;
      const f=convForm;
      const sel=(name,opts,val)=>`<select data-conv-field="${name}">${opts.map(o=>{const [v,l]=Array.isArray(o)?o:[o,o.charAt(0)+o.slice(1).toLowerCase().replaceAll('_',' ')];return `<option value="${esc(v)}"${val===v?' selected':''}>${esc(l)}</option>`;}).join('')}</select>`;
      const msg=convMsg?`<div class="gs-banner${convOk?'':' gs-error'}">${esc(convMsg)}</div>`:'';
      return `<div class="gs-convcreate"><h4 class="gs-section">New conversion action</h4>
        <p class="gs-muted">Created in the account so it can start recording. It is not a paused campaign; a conversion action must be enabled to collect any data. Validate with Google first, then create.</p>
        <div class="gs-fields">
          <label class="gs-field">Name<input type="text" data-conv-field="name" maxlength="100" value="${esc(f.name)}" autocomplete="off"><small>Up to 100 characters.</small></label>
          <label class="gs-field">Type${sel('type',CONV_TYPES,f.type)}<small>How the conversion is recorded.</small></label>
          <label class="gs-field">Category${sel('category',CONV_CATEGORIES,f.category)}<small>What the conversion means for reporting.</small></label>
          <label class="gs-field">Counting${sel('countingType',[['ONE_PER_CLICK','One per click (leads)'],['MANY_PER_CLICK','Many per click (sales)']],f.countingType)}<small>One per click for a lead, many for repeatable sales.</small></label>
          <label class="gs-field">Default value (optional)<input type="text" data-conv-field="defaultValue" value="${esc(f.defaultValue)}" inputmode="decimal" autocomplete="off"><small>Leave empty to let each conversion carry its own value.</small></label>
          <label class="gs-field">View-through window (days)<input type="text" data-conv-field="viewThroughDays" value="${esc(f.viewThroughDays)}" inputmode="numeric" autocomplete="off"><small>1 to 90. Default 30.</small></label>
        </div>
        <label class="gs-checkrow"><input type="checkbox" data-conv-field="alwaysUseDefault" ${f.alwaysUseDefault?'checked':''}> Always use the default value for every conversion (only applies when a default value is set)</label>
        ${msg}
        <div class="gs-row">${button('Validate with Google','conv-validate',false,!adapter.publish?'disabled':'')}${button('Create conversion action','conv-create',true,convOk?'':'disabled')}${button('Cancel','conv-cancel')}</div>
        ${adapter.publish?'':'<p class="gs-muted">Creating conversion actions needs the publishing service connected.</p>'}</div>`;
    }
    // 2026-09-14 (Jefe): "in the campaign create you need to add maximize
    // clicks, target impression share, cpc, and mcpc". Nine strategies now.
    // The shape of each one, and what it needs typed, mirrors
    // studio_host.BIDDING_STRATEGIES exactly; the server compiles from its own
    // copy and refuses anything it does not recognise, so a drift here shows
    // up as a refusal rather than as a campaign bidding on the wrong thing.
    const BID_STRATEGIES=[
      {id:'MAXIMIZE_CONVERSIONS',label:'Maximize conversions',desc:'Spend the budget on as many conversions as it can get. No target.',value:false},
      {id:'TARGET_CPA',label:'Target CPA',desc:'Maximize conversions at an average cost you name.',value:false,
       fields:[{key:'targetCpa',label:'Target CPA',hint:'What you are willing to pay for one conversion, in the account currency.',required:true}]},
      {id:'MAXIMIZE_CONVERSION_VALUE',label:'Maximize conversion value',desc:'Spend the budget on as much conversion value as it can get.',value:true},
      {id:'TARGET_ROAS',label:'Target ROAS',desc:'Maximize conversion value at a return you name.',value:true,
       fields:[{key:'targetRoasPercent',label:'Target ROAS (%)',hint:'400 means four dollars back for every one spent.',required:true}]},
      {id:'MAXIMIZE_CLICKS',label:'Maximize clicks',desc:'Spend the budget on as many clicks as it can get.',value:false,
       fields:[{key:'cpcCeiling',label:'Maximum CPC (optional)',hint:'Caps any single click. Leave empty to let Google set it.'}]},
      {id:'TARGET_IMPRESSION_SHARE',label:'Target impression share',desc:'Bid to appear in a share of auctions at a position you name.',value:false,
       fields:[{key:'impressionSharePercent',label:'Impression share (%)',hint:'The share of eligible auctions to appear in. 1 to 100.',required:true},
               {key:'impressionLocation',label:'Where on the page',options:[['ANYWHERE_ON_PAGE','Anywhere on the results page'],['TOP_OF_PAGE','Top of the results page'],['ABSOLUTE_TOP_OF_PAGE','The very first result']]},
               {key:'cpcCeiling',label:'Maximum CPC (optional)',hint:'A ceiling stops a position target from bidding without limit.'}]},
      // Enhanced CPC was sunset by Google for Search and Display in March
      // 2025 and is refused by the account, so it is not offered.
      {id:'MANUAL_CPC',label:'Manual CPC',desc:'You set the bid on each ad group and keyword. Google does not adjust it.',value:false},
    ];
    function bidSpec(id){return BID_STRATEGIES.find(s=>s.id===id)||BID_STRATEGIES[0];}
    function biddingCards(){
      const chosen=(draft.goalMode==='SELECTED_ACTIONS')
        ? (draft.conversionActionIds||[]).map(id=>(client.goals||[]).find(g=>g.id===id)).filter(Boolean)
        : (client.goals||[]).filter(g=>g.primary);
      // hasValue is true when the action has RECORDED value or carries a
      // default. An action whose revenue arrives with each conversion has no
      // default and used to read as valueless, which is what blocked value
      // bidding on a perfectly healthy purchase action.
      const valueOk=chosen.some(g=>g&&g.hasValue);
      const why=valueOk?'':'No selected conversion action has recorded any value or carries a default value, so Google cannot bid on value yet.';
      const card=(s)=>{const off=s.value&&!valueOk;
        return `<button type="button" class="gs-choice" data-gs="bidding" data-val="${s.id}" aria-pressed="${draft.bidding===s.id}" ${off?'disabled':''}><strong>${s.label}</strong><span>${off?why:s.desc}</span></button>`;};
      const spec=bidSpec(draft.bidding);
      const inputs=(spec.fields||[]).map(f=>f.options
        ? `<label class="gs-field">${f.label}<select data-bid-field="${f.key}">${f.options.map(([v,l])=>`<option value="${esc(v)}"${(draft[f.key]||'TOP_OF_PAGE')===v?' selected':''}>${esc(l)}</option>`).join('')}</select></label>`
        : `<label class="gs-field">${f.label}<input type="text" data-bid-field="${f.key}" value="${esc(draft[f.key]||'')}" inputmode="decimal" autocomplete="off">${f.hint?`<small>${f.hint}</small>`:''}</label>`).join('');
      return `<div class="gs-choices">${BID_STRATEGIES.map(card).join('')}</div>${inputs?`<div class="gs-fields">${inputs}</div>`:''}`;
    }
    function campaignStep(){
      return `<h3>Campaign</h3><p class="gs-muted">${esc(client.label)} \u00b7 ${esc(client.accountLabel)} \u00b7 ${esc(client.currency)}. The campaign is created paused.</p>
        <h4 class="gs-section">Budget</h4>${budgetTypeCards()}
        <div class="gs-fields">${field('name','Campaign name',{hint:'Up to 128 characters.'})}${budgetField()}${field('startDate','Start date'+(draft.budgetType==='TOTAL'?'':' (optional for daily)'),{type:'date',hint:'Today in the account time zone is '+(client.accountToday||'')+'. This is the account\u2019s date, not your computer\u2019s.'})}${field('endDate','End date'+(draft.budgetType==='TOTAL'?'':' (optional)'),{type:'date',hint:draft.budgetType==='TOTAL'?'Required for a total budget.':'Leave empty to run until paused.'})}${field('languageId','Language',{options:client.languages})}</div>
        <h4 class="gs-section">Conversion actions</h4>${conversionSection()}
        <h4 class="gs-section">Locations</h4>${GEO.panel(geoState())}
        <h4 class="gs-section">Bidding</h4>${biddingCards()}
        <h4 class="gs-section">Landing page</h4><div class="gs-fields">${field('finalUrl','Final URL',{type:'url',full:true,hint:'HTTPS only, with no username or password in the URL. Every ad group\u2019s ad sends people here.'})}</div>
        <h4 class="gs-section">Exclusions</h4><p class="gs-muted">The words this campaign must never answer. They cost nothing and they are the cheapest protection a new campaign has.</p><div class="gs-fields"><label class="gs-field" for="gs-negativeKeywords">Negative keywords (optional)<textarea name="negativeKeywords" id="gs-negativeKeywords">${esc(draft.negativeKeywords||'')}</textarea><small>One per line, up to 500 here. Google allows 10,000 per campaign; a list that size belongs in a shared negative keyword list in Google Ads.</small></label><label class="gs-field" for="gs-negativeMatch">Negative match type<select name="negativeMatch" id="gs-negativeMatch">${['PHRASE','EXACT','BROAD'].map(m=>`<option value="${m}"${(draft.negativeMatch||'PHRASE')===m?' selected':''}>${m.charAt(0)+m.slice(1).toLowerCase()}</option>`).join('')}</select><small>Applied to every negative keyword above.</small></label></div>
        <h4 class="gs-section">Declarations</h4><p class="gs-muted">EU political advertising: September does not sell or place political advertising, so every campaign it creates is declared as not containing it. That declaration is fixed in the writer, not a setting.</p>`;
    }
    function adGroupsStep(){
      const gs=draft.groups||[];
      groupTab=Math.max(0,Math.min(groupTab,gs.length-1));
      const groupErrs=stepErrors().errs.filter(e=>e.field==='groups');
      const tabs=gs.map((g,i)=>{
        const probs=groupErrs.filter(e=>e.message.indexOf('Ad group '+(i+1)+':')===0).length;
        return `<button type="button" class="gs-tab${i===groupTab?' is-current':''}" data-gs="group-tab" data-gi="${i}"><span class="gs-dot${probs?'':' is-ok'}"></span><span class="gs-tabname">${esc(String(g.name||'Ad group '+(i+1)))}</span></button>`;
      }).join('');
      const g=gs[groupTab];
      const panel=g?`
        <div class="gs-grouphead"><label class="gs-field">Ad group name<input type="text" data-groupfield="name" data-gi="${groupTab}" value="${esc(g.name||'')}" autocomplete="off"><small>Unique across the campaign.</small></label>${gs.length>1?button('Remove this ad group','group-remove',false,`data-gi="${groupTab}"`):''}</div>
        <div class="gs-fields"><label class="gs-field" for="gs-kw-${groupTab}">Keywords<textarea data-groupfield="keywords" data-gi="${groupTab}" id="gs-kw-${groupTab}">${esc(g.keywords||'')}</textarea><small>One per line \u00b7 up to 1,000 \u00b7 each up to 80 characters.</small></label><label class="gs-field" for="gs-mt-${groupTab}">Keyword match type<select data-groupfield="matchType" data-gi="${groupTab}" id="gs-mt-${groupTab}">${['EXACT','PHRASE','BROAD'].map(m=>`<option value="${m}"${g.matchType===m?' selected':''}>${m.charAt(0)+m.slice(1).toLowerCase()}</option>`).join('')}</select><small>Applied to every keyword in this ad group.</small></label></div>
        <h4 class="gs-section">Text assets</h4>
        ${copyBlock(g,groupTab,'headlines','Headlines',3,15)}
        ${copyBlock(g,groupTab,'descriptions','Descriptions',2,4)}`:'';
      return `<h3>Ad groups</h3><p class="gs-muted">Each ad group is its own keywords and one responsive search ad. Add as many as the campaign needs; every ad group is created paused inside the paused campaign.</p>
        <div class="gs-grouptools"><div class="gs-tabs">${tabs}</div>${button('Add ad group','group-add')}</div>
        <div class="gs-grouppanel">${panel}</div>`;
    }
    function reviewStep(){
      const errs=C.validateDraft(draft,client,media);
      const kwCount=(draft.groups||[]).reduce((n,g)=>n+String(g.keywords||'').split('\n').filter(x=>x.trim()).length,0);
      const convChosen=(draft.goalMode==='SELECTED_ACTIONS')?(draft.conversionActionIds||[]).map(id=>(client.goals||[]).find(g=>g.id===id)).filter(Boolean):[];
      const convLabel=(draft.goalMode==='SELECTED_ACTIONS')?(convChosen.length?convChosen.map(g=>g.label).join(', '):'None selected'):'Account default goals';
      const budgetLabel=(draft.budgetType==='TOTAL'?'Total ':'Daily ')+(draft.dailyBudget||'Not set')+' '+client.currency;
      const rows=[['Client / account',client.label+' / '+client.accountLabel],['Campaign',draft.name||'Not set'],['Type','Search'],['Ad groups',String((draft.groups||[]).length)+' \u00b7 '+kwCount+' keywords'],['Conversion actions',convLabel],['Budget',budgetLabel],['Landing page',draft.finalUrl||'Not set'],['Initial status','Paused'],['Write readiness',adapter.publish?'Requires server validation and explicit approval':'Local draft only \u00b7 publisher not connected']];
      return `<h3>Review before publishing</h3><div class="gs-errors" role="alert">${errs.length?errs.map(e=>`<div>${esc(e.message)}</div>`).join(''):''}</div>${rows.map(([l,v])=>`<div class="gs-detailrow"><span>${l}</span><strong>${esc(v)}</strong></div>`).join('')}<div class="gs-banner">The exported file is a September draft, not a Google Ads mutate payload. Google validation, goal mapping and permission checks happen on the server.</div><div class="gs-row">${button('Download campaign draft','export',true,errs.length?'disabled':'')}${button('Validate with Google','validate',false,!adapter.validate||errs.length?'disabled':'')}</div>${validation?`<div class="gs-banner">${esc(validation.message||'Validation returned.')} ${validation.ready?'Review this exact revision before approval.':''}</div><label class="gs-checkrow"><input type="checkbox" data-approve> I approve creating this exact campaign as paused.</label>${button('Publish paused campaign','publish',true,!validation.ready?'disabled':'')}`:''}`;
    }
    function builder(){
      const body=step===0?campaignStep():step===1?adGroupsStep():reviewStep();
      return `<div class="gs-railshell">${rail()}<div class="gs-body">${body}</div></div><footer class="gs-foot"><div class="gs-row">${button('Save & close','close')}${button('Campaign type','type-back')}</div><div class="gs-row">${step>0?button('Back','back'):button('Start another draft','new')}${step<LAST_STEP?button('Continue','next',true):''}</div></footer>`;
    }
    function auditHtml(){
      const findings=C.audit(snapshot), visible=findings.filter(f=>(category==='All checks'||category===f.category)&&(filter==='all'||f.status===filter)),selected=findings.find(f=>f.id===inspected);
      const counts=findings.reduce((n,f)=>(n[f.status]=(n[f.status]||0)+1,n),{});
      return `<div class="gs-audit"><nav class="gs-categories" aria-label="Audit categories">${['All checks',...C.CATEGORIES].map(c=>`<button data-gs="category" data-category="${esc(c)}" aria-pressed="${category===c}">${esc(c)}</button>`).join('')}</nav><div class="gs-findings"><div class="gs-row gs-between"><div><h3>Account audit</h3><p class="gs-muted">14 explicit checks · ${counts.review||0} to review · ${counts.data_needed||0} need data</p></div><label class="gs-field">Show<select data-filter>${['all','review','data_needed','pass','not_applicable'].map(s=>`<option value="${s}" ${s===filter?'selected':''}>${s.replaceAll('_',' ')}</option>`).join('')}</select></label></div><div class="gs-banner">${esc(snapshot.source)} · ${esc(snapshot.scope)} · ${esc(snapshot.observedAt)}<br>Checks produce evidence and review tasks. They do not automatically change budgets or declare a whole account healthy.</div>${visible.map(f=>`<article class="gs-finding"><div><span class="gs-chip">${f.status.replaceAll('_',' ')}</span><h3>${esc(f.title)}</h3><p>${esc(f.category)}</p></div>${button('Inspect','inspect',false,`data-id="${f.id}"`)}</article>`).join('')||'<p class="gs-empty">No checks in this view.</p>'}${selected?`<section class="gs-inspect" tabindex="-1"><h3>${esc(selected.title)}</h3><div class="gs-detailrow"><span>Observed</span><strong>${esc(selected.observed===null?'Data needed':JSON.stringify(selected.observed))}</strong></div><div class="gs-detailrow"><span>Expected by this check</span><strong>${esc(JSON.stringify(selected.expected))}</strong></div><p>Source: ${esc(selected.source)}<br>Scope: ${esc(selected.scope)}<br>Observed: ${esc(selected.observedAt)}</p><p>${esc(selected.action)}. Review eligibility, conversion lag and business context before preparing any platform change.</p>${button(queue.some(q=>q.finding.id===selected.id)?'Added to review':'Add investigation to review','queue-finding',true,selected.status==='pass'||selected.status==='not_applicable'||queue.some(q=>q.finding.id===selected.id)?'disabled':'')}</section>`:''}</div></div><footer class="gs-foot">${button('Close','close')}${button('Review queue ('+queue.length+')','queue',true)}</footer>`;
    }
    function queueHtml(){return `<div class="gs-body"><h3>Evidence stays attached to every review</h3><p class="gs-muted">These are investigations. They are not approved platform mutations.</p>${queue.map(q=>`<article class="gs-inspect"><span class="gs-chip">Needs review</span><h3>${esc(q.finding.action)}</h3><p>${esc(q.finding.title)} · ${esc(q.finding.source)} · ${esc(q.finding.observedAt)}</p><div class="gs-detailrow"><span>Observed → expected</span><strong>${esc(JSON.stringify(q.finding.observed))} → ${esc(JSON.stringify(q.finding.expected))}</strong></div>${button('Remove from queue','unqueue',false,`data-id="${q.id}"`)}</article>`).join('')||'<p class="gs-empty">Inspect an audit finding to add an investigation.</p>'}</div><footer class="gs-foot">${button('Back to audit','audit')}${button('Export review queue','export-queue',true,queue.length?'':'disabled')}</footer>`;}
    // Round 35 (Jefe): "it should go select campaign type, search, pmax,
    // youtube, demand gen, etc then when i select one it should look like
    // the last image". So the popup opens on the type, and the type picks
    // the builder that fills the rest of the popup.
    //
    // The two builders September actually has are offered. The rest are
    // NAMED and marked as not built, because a tile that opens a form
    // September cannot compile, validate or publish is a tile that wastes
    // an hour of somebody's afternoon and then fails at the last step.
    // Listing them and saying so is the honest version of a roadmap.
    const TYPES=[
      ['SEARCH','Search','Keywords, ad groups and responsive search ads.',true],
      ['PERFORMANCE_MAX','Performance Max','Many asset groups, conversion goals, target CPA and ROAS, audience signals, search themes, Merchant Center products and asset automation.',true],
      ['DEMAND_GEN','Demand Gen','Discover, Gmail and YouTube feeds from one creative set, image or video ads.',true],
      ['VIDEO','Video','YouTube in stream, in feed and Shorts.',false],
      ['DISPLAY','Display','An HTML5 upload ad on the Google Display Network.',true],
      ['SHOPPING','Shopping','Standard Shopping against a Merchant Center feed.',true]];
    let typePick='';
    function typeHtml(){
      const chosen=TYPES.find(t=>t[0]===typePick);
      const tiles=TYPES.map(([t,l,p,live])=>`<button type="button" class="gs-type${live?'':' gs-type-off'}" data-gs="pick" data-type="${t}" aria-pressed="${typePick===t}"><strong>${l}</strong><span>${p}</span>${live?'':(t==='VIDEO'?'<em>Not available in the Google Ads API</em>':'<em>Builder not built yet</em>')}</button>`).join('');
      // Video is not a September gap. The Google Ads API video overview says
      // verbatim: "You cannot create new Video campaigns or update existing
      // ones using the Google Ads API." Demand Gen is Google's recommended
      // path for video and its builder here takes YouTube video assets.
      const foot=chosen&&chosen[3]
        ? button('Continue','pick-go',true)
        : chosen&&chosen[0]==='VIDEO'
          ? `<p class="gs-muted">Google's own restriction, not September's: "You cannot create new Video campaigns or update existing ones using the Google Ads API." Video campaigns are built in the Google Ads interface, and September reports on them like every other campaign. To buy YouTube video placements from here, build a Demand Gen video ad.</p>${button('Build a Demand Gen video ad instead','pick-demand-gen-video',true)}`
          : chosen
            ? `<p class="gs-muted">September has no builder for ${esc(chosen[1])} yet. It is not hidden behind a setting and there is nothing to switch on: the compiler, the validation and the publish path for this type do not exist. Build it in Google Ads for now, and September will report on it like every other campaign in the account.</p>`
            : '';
      return `<div class="gs-body"><h3>Select a campaign type</h3><p class="gs-muted">${esc(client.label)} \u00b7 ${esc(client.accountLabel)} \u00b7 ${esc(client.currency)}. The type decides the whole builder, so it is the first thing chosen and the only thing that cannot be changed later without starting again.</p><div class="gs-types">${tiles}</div>${foot}</div><footer class="gs-foot">${button('Close','close')}</footer>`;
    }
    function pickGo(){
      const chosen=TYPES.find(t=>t[0]===typePick);
      if(!chosen||!chosen[3])return;
      if(typePick==='PERFORMANCE_MAX')return openPmax();
      if(['DEMAND_GEN','SHOPPING','DISPLAY'].includes(typePick))return openStd(typePick);
      if(draft.type!==typePick){draft.type=typePick;changed();}
      mode='builder';step=0;render();
    }
    // Round 35 (Jefe): Create campaign is ONE popup. Performance Max is a
    // choice inside it, not a second page and not a sub tab. The v2 builder
    // mounts into this dialog and its element is kept across re-renders, so
    // the popup's own chrome can repaint without throwing away a plan
    // somebody is halfway through typing.
    function pmaxHtml(){
      const note=pmaxError?`<p class="gs-empty">${esc(pmaxError)}</p>`:pmaxReady?'':'<p class="gs-empty">Loading the Performance Max builder\u2026</p>';
      return `<div class="gs-body gs-pmaxhost" data-pmax-host>${note}</div><footer class="gs-foot">${button('Close','close')}<div class="gs-row">${button('Campaign type','type-back')}</div></footer>`;
    }
    async function openPmax(){
      mode='pmax';
      if(!pmaxEl){pmaxEl=document.createElement('div');pmaxEl.className='gs-pmax';}
      render();
      if(pmaxReady||pmaxError)return;
      try{
        if(!global.SeptemberPmaxV2)throw new Error('the builder script did not load on this page');
        const slot=(new URLSearchParams(global.location.search).get('draft')||'').replace(/[^a-z0-9_-]/g,'');
        const r=await fetch('/c/'+encodeURIComponent(client.slug)+'/pmax/mount'+(slot?'?draft='+encodeURIComponent(slot):''),{headers:{Accept:'application/json'},credentials:'same-origin'});
        let payload=null;try{payload=await r.json();}catch(e){payload=null;}
        if(!r.ok)throw new Error((payload&&(payload.error||payload.message))||(payload?'The builder did not open just now. Try again in a minute.':STUDIO_UNREAD_READ));
        if(!payload)throw new Error(STUDIO_UNREAD_READ);
        global.SeptemberPmaxV2.mount(pmaxEl,payload);
        pmaxReady=true;render();
      }catch(e){
        // A named cause. "The builder is blank" and "the context read failed"
        // are different facts and the operator has to be able to tell them
        // apart before deciding whether to trust anything on the screen.
        pmaxError='The Performance Max builder could not start: '+e.message;
        render();status(pmaxError,true);
      }
    }
    // Round 39: Demand Gen, Shopping and Display mount into the same one
    // popup, exactly like Performance Max: the element is kept across the
    // dialog's own re-renders so a half typed draft survives them, and
    // switching type resets it because a Shopping draft inside a Display
    // builder would be two campaigns pretending to be one.
    const STD_LABEL={DEMAND_GEN:'Demand Gen',SHOPPING:'Shopping',DISPLAY:'Display'};
    const STD_PATH={DEMAND_GEN:'demand-gen',SHOPPING:'shopping',DISPLAY:'display'};
    // 2026-09-14 (Jefe): this sat on "Loading the Display builder…" for about
    // five seconds with nothing else on screen, which is indistinguishable
    // from broken. Nothing is wrong: the mount is reading this account's
    // locations, languages, conversion actions and assets from Google Ads,
    // and a large account takes longer. Saying what is happening costs
    // nothing and is true, so it is said. No progress bar, because there is
    // no progress to report and a moving bar that measures nothing is a lie.
    let stdWaitTimer=null, stdSlow=false;
    function stdWaitNote(){
      return '<p class="gs-empty">Reading this account from Google Ads: '
        + 'locations, languages, conversion actions and assets.'
        + (stdSlow ? ' Still reading. Large accounts take longer than small ones.'
                   : ' This usually takes a few seconds.') + '</p>';
    }
    function stdHtml(){
      const note=stdError?`<p class="gs-empty">${esc(stdError)}</p>`:stdReady?'':stdWaitNote();
      return `<div class="gs-body gs-pmaxhost" data-std-host>${note}</div><footer class="gs-foot">${button('Close','close')}<div class="gs-row">${button('Campaign type','type-back')}</div></footer>`;
    }
    async function openStd(type){
      if(stdType!==type){stdEl=null;stdReady=false;stdError='';stdType=type;}
      mode='std';
      if(!stdEl){stdEl=document.createElement('div');stdEl.className='gs-pmax';}
      render();
      if(stdReady||stdError)return;
      stdSlow=false;
      clearTimeout(stdWaitTimer);
      stdWaitTimer=setTimeout(()=>{if(!stdReady&&!stdError){stdSlow=true;render(true);}},6000);
      try{
        if(!global.SeptemberStandardCampaigns)throw new Error('the builder script did not load on this page');
        const r=await fetch('/c/'+encodeURIComponent(client.slug)+'/std/'+STD_PATH[type]+'/mount',{headers:{Accept:'application/json'},credentials:'same-origin'});
        let payload=null;try{payload=await r.json();}catch(e){payload=null;}
        if(!r.ok)throw new Error((payload&&(payload.error||payload.message))||(payload?'The builder did not open just now. Try again in a minute.':STUDIO_UNREAD_READ));
        if(!payload)throw new Error(STUDIO_UNREAD_READ);
        global.SeptemberStandardCampaigns.mount(stdEl,payload);
        stdReady=true;clearTimeout(stdWaitTimer);render();
      }catch(e){
        clearTimeout(stdWaitTimer);
        stdError='The '+(STD_LABEL[type]||type)+' builder could not start: '+e.message;
        render();status(stdError,true);
      }
    }
    function render(preserveScroll=false){
      const scroll=dialog.scrollTop;
      const titles={type:'Create campaign',builder:'Create campaign',pmax:'Create campaign',std:'Create campaign',library:'Creative library',audit:'Optimization audit',queue:'Change review',manage:'Manage campaign',campaigns:'Manage campaign',adgroups:'Manage campaign',keywords:'Manage campaign',searchterms:'Manage campaign',assets:'Manage campaign',audience:'Manage campaign',neglists:'Manage campaign'};
      const bodyHtml=mode==='type'?typeHtml():mode==='builder'?builder():mode==='pmax'?pmaxHtml():mode==='std'?stdHtml():mode==='library'?'<div class="gs-body">'+assetsHtml()+'</div><footer class="gs-foot">'+button('Close','close')+button('Continue campaign','builder',true)+'</footer>':mode==='audit'?auditHtml():queueHtml();
      dialog.innerHTML=`<header class="gs-top"><div><small>SEPTEMBER / GOOGLE ADS · ${adapter.mode==='local'?'LOCAL PREVIEW':'CONNECTED WORKSPACE'}</small><h2 id="gs-title">${titles[mode]}</h2><small>${esc(client.label)} · ${esc(client.currency)}${mode==='pmax'?' · Performance Max':mode==='std'?' · '+(STD_LABEL[stdType]||''):mode==='builder'?(draft.type==='SEARCH'?' · Search':' · Performance Max'):''}</small></div><button class="gs-close" type="button" data-gs="close" aria-label="Save and close dialog">✕</button></header><div class="gs-status" role="status" aria-live="polite" tabindex="-1" data-status>${esc(startupError)}</div>${bodyHtml}`;
      if(mode==='pmax'&&pmaxEl)dialog.querySelector('[data-pmax-host]')?.append(pmaxEl);
      if(mode==='std'&&stdEl)dialog.querySelector('[data-std-host]')?.append(stdEl);
      dialog.scrollTop=preserveScroll?scroll:0;
    }
    function open(next='builder'){
      // Round 52 (Jefe): the studio dialog is Create campaign only. Manage
      // campaign has its own inline page at /c/<slug>/manage and must not
      // ever open as a modal here, whatever mode name a caller passes.
      if(next==='manage'||MANAGE_MODES.includes(next)){
        var url=(next==='manage'||next===undefined)
          ?('/c/'+encodeURIComponent(client.slug)+'/manage')
          :('/c/'+encodeURIComponent(client.slug)+'/manage?open='+encodeURIComponent(next));
        window.location.assign(url);return;
      }
      opener=document.activeElement;
      // Create campaign lands on the type, every time. Resuming straight
      // into a half typed draft of a type somebody no longer wants is how
      // the wrong campaign gets built.
      if(next==='builder'){typePick=draft.type||'';mode='type';}
      else mode=next;
      render();if(!dialog.open)dialog.showModal();
      if(next==='pmax')openPmax();
    }
    async function close(){if(busy)return;if(startupError){dialog.close();opener?.focus();return;}try{await save();dialog.close();opener?.focus();}catch{}}
    async function addFiles(files){
      if(busy||startupError)return;busy=true;status('Saving images…');
      try{for(const file of files){if(!['image/jpeg','image/png'].includes(file.type)||file.size>5120*1024)throw new Error('Choose JPEG or PNG images up to 5,120 KB.');const bitmap=await createImageBitmap(file);const a={id:uid(),name:file.name,mime:file.type,bytes:file.size,width:bitmap.width,height:bitmap.height,role:bitmap.width/bitmap.height>1.5?'MARKETING_IMAGE':'SQUARE_MARKETING_IMAGE'};bitmap.close();const saved=await adapter.putMedia(a,file);media.push(hydrate({...a,...saved,blob:file}));draft.assetIds.push(saved.id||a.id);}changed();await save();render();status('Images saved. Assign roles and crop if needed.');}catch(e){render();status(e.message,true);}finally{busy=false;}
    }
    async function crop(id){
      const a=media.find(x=>x.id===id);if(!a)return;const rule=C.IMAGE_RULES[a.role];
      if(!a.blob)throw new Error('Crop the original file locally, or provide an authenticated original download through the media adapter.');
      const bitmap=await createImageBitmap(a.blob);const ratio=rule.ratio;let w=bitmap.width,h=Math.round(w/ratio);if(h>bitmap.height){h=bitmap.height;w=Math.round(h*ratio);}
      const canvas=document.createElement('canvas');canvas.width=w;canvas.height=h;canvas.getContext('2d').drawImage(bitmap,(bitmap.width-w)/2,(bitmap.height-h)/2,w,h,0,0,w,h);bitmap.close();
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));if(!blob)throw new Error('Crop could not be created.');
      const asset={id:uid(),name:a.name.replace(/\.[^.]+$/,'')+'-crop.png',mime:'image/png',bytes:blob.size,width:w,height:h,role:a.role};const problems=C.imageProblems(asset);if(problems.length)throw new Error(problems.join(' ')+' Choose a larger source image.');
      const result=await adapter.putMedia(asset,blob);media.push(hydrate({...asset,...result,blob}));draft.assetIds=draft.assetIds.filter(x=>x!==id).concat(result.id||asset.id);changed();await save();render();status('Centered crop saved as a new image. Original kept; review the crop before publish.');
    }
    // Round 154: the location modal is a shared panel (panels.js). Done,
    // Close, Escape and a tap on the shade close only it, focus goes back to
    // its opener, and the Escape that closed it does not also close the studio.
    function closeGeo(){geoModalOpen=false;render();dialog.querySelector('[data-geo-open]')?.focus({preventScroll:true});}
    dialog.addEventListener('sept:panel-close',e=>{if(e.target.closest('[data-pmax-host],[data-std-host]'))return;if(e.target.closest('.geo-modal')&&geoModalOpen)closeGeo();});
    // Round 154b (QA-154-1, found in Chromium): when a picker redraw leaves focus on
    // the page body, the Escape key goes to the body, not into this dialog, yet
    // Chromium still sends this modal dialog its cancel. So the key is watched on
    // the document, and the press that closes a picker is marked as handled
    // (preventDefault stops the dialog's cancel; the flag covers a cancel sent for
    // that same press anyway). Every Escape starts unmarked, so a quick second
    // Escape after a picker closed still closes the studio.
    let panelEscape=false;
    const panelOpenIn=()=>{const P=global.SeptPanels;return P?[...dialog.querySelectorAll(P.selector)].some(P.isOpen):!!dialog.querySelector('.ap-panel,.geo-modal');};
    const escDoc=e=>{if(e.key!=='Escape')return;panelEscape=false;if(!dialog.isConnected||!dialog.open||!panelOpenIn())return;e.preventDefault();panelEscape=true;setTimeout(()=>{panelEscape=false;},0);};
    global.document.addEventListener('keydown',escDoc,true);   // removed in destroy() (Turbo mounts again on each visit)
    dialog.addEventListener('cancel',e=>{e.preventDefault();if(panelEscape){panelEscape=false;return;}close();});
    dialog.addEventListener('input',e=>{const el=e.target;if(el.closest('[data-pmax-host],[data-std-host]'))return;if(el.hasAttribute('data-geo-q')){geoQuery=el.value;runGeoSearch();return;}if(el.hasAttribute('data-copy')){const role=el.getAttribute('data-copy'),gi=+el.dataset.gi,ci=+el.dataset.ci;const g=(draft.groups||[])[gi];if(g&&Array.isArray(g[role])){g[role][ci]=el.value;changed();const c=el.parentElement&&el.parentElement.querySelector('[data-count]');if(c){const max=+c.dataset.max;const n=[...el.value].length;c.textContent=n+'/'+max;c.classList.toggle('is-over',n>max);}}return;}if(el.hasAttribute('data-groupfield')){const f=el.getAttribute('data-groupfield'),gi=+el.dataset.gi;const g=(draft.groups||[])[gi];if(g){g[f]=el.value;changed();}return;}if(el.hasAttribute('data-bid-field')){draft[el.getAttribute('data-bid-field')]=el.value;changed();return;}if(el.hasAttribute('data-conv-field')){const k=el.getAttribute('data-conv-field');convForm[k]=el.type==='checkbox'?el.checked:el.value;convOk=false;return;}if(el.name&&Object.hasOwn(draft,el.name)){draft[el.name]=el.type==='checkbox'?el.checked:el.value;changed();}});
    dialog.addEventListener('change',async e=>{const el=e.target;if(el.closest('[data-pmax-host],[data-std-host]'))return;try{
      if(el.hasAttribute('data-geo-preset'))return applyGeoPreset(el.value);
      if(el.hasAttribute('data-geo-presence')){draft.geoTargetType=el.value;changed();return;}
      if(el.matches('[data-files]'))return await addFiles([...el.files]);
      if(el.hasAttribute('data-bid-field')){draft[el.getAttribute('data-bid-field')]=el.value;changed();render();return;}
      if(el.hasAttribute('data-conv-field')){const k=el.getAttribute('data-conv-field');convForm[k]=el.type==='checkbox'?el.checked:el.value;convOk=false;return;}
      if(el.hasAttribute('data-conv')){const id=el.dataset.id;const cur=draft.conversionActionIds||[];draft.conversionActionIds=el.checked?[...new Set([...cur,id])]:cur.filter(x=>x!==id);changed();render();return;}if(el.hasAttribute('data-saved-copy')){const role=el.getAttribute('data-role'),gi=+el.dataset.gi,val=el.value;const g=(draft.groups||[])[gi];if(val&&g&&Array.isArray(g[role])){const empty=g[role].findIndex(x=>!String(x||'').trim());if(empty>=0)g[role][empty]=val;else g[role].push(val);changed();render();}return;}if(el.name==='goalId'&&mode==='builder'){render();return;}if(el.matches('[data-filter]')){filter=el.value;render();}
      if(el.dataset.asset){draft.assetIds=el.checked?[...new Set([...draft.assetIds,el.dataset.asset])]:draft.assetIds.filter(x=>x!==el.dataset.asset);changed();}
      if(el.dataset.role){const a=media.find(x=>x.id===el.dataset.role);if(!a.blob){el.value=a.role;throw new Error('Reload the original image to create a new role attachment.');}const oldId=a.id;const saved=await adapter.putMedia({...a,role:el.value},a.blob);Object.assign(a,saved,{role:el.value});draft.assetIds=draft.assetIds.map(id=>id===oldId?a.id:id);changed();render(true);}
    }catch(err){status(err.message,true);}});
    dialog.addEventListener('dragover',e=>{if(e.target.closest('[data-pmax-host],[data-std-host]'))return;if(e.target.closest('[data-drop]')){e.preventDefault();e.target.closest('[data-drop]').dataset.over='true';}});
    dialog.addEventListener('dragleave',e=>{if(e.target.closest('[data-pmax-host],[data-std-host]'))return;const area=e.target.closest('[data-drop]');if(area)delete area.dataset.over;});
    dialog.addEventListener('drop',e=>{if(e.target.closest('[data-pmax-host],[data-std-host]'))return;if(e.target.closest('[data-drop]')){e.preventDefault();addFiles([...e.dataTransfer.files]);}});
    dialog.addEventListener('click',async e=>{if(e.target.closest('[data-pmax-host],[data-std-host]'))return;if(handleGeoClick(e))return;const b=e.target.closest('[data-gs]');if(!b||busy)return;const action=b.dataset.gs;try{
      if(action==='close')return await close();
      if(action==='pick'){typePick=b.dataset.type;}
      if(action==='pick-go')return pickGo();
      if(action==='pick-demand-gen-video'){typePick='DEMAND_GEN';return await openStd('DEMAND_GEN');}
      if(action==='type'){draft.type=b.dataset.type;changed();if(draft.type==='PERFORMANCE_MAX')return await openPmax();}
      if(action==='type-back'){typePick=draft.type||'';mode='type';}
      if(action==='step')step=Number(b.dataset.step);
      if(action==='next')step=Math.min(LAST_STEP,step+1);if(action==='group-tab')groupTab=Number(b.dataset.gi);if(action==='group-add'){draft.groups.push(newGroup(draft.groups.length));groupTab=draft.groups.length-1;changed();}if(action==='group-remove'){const gi=Number(b.dataset.gi);if(draft.groups.length>1){draft.groups.splice(gi,1);groupTab=Math.max(0,Math.min(groupTab,draft.groups.length-1));changed();}}if(action==='copy-add'){const g=(draft.groups||[])[Number(b.dataset.gi)];if(g&&Array.isArray(g[b.dataset.role])){g[b.dataset.role].push('');changed();}}if(action==='copy-remove'){const g=(draft.groups||[])[Number(b.dataset.gi)];if(g&&Array.isArray(g[b.dataset.role])){g[b.dataset.role].splice(Number(b.dataset.ci),1);changed();}}if(action==='bidding'){draft.bidding=b.dataset.val;changed();}if(action==='budgettype'){draft.budgetType=b.dataset.val;changed();}if(action==='goalmode'){draft.goalMode=b.dataset.val;changed();}
      if(action==='back')step=Math.max(0,step-1);
      if(action==='new'){await save();download('september-campaign-backup.json',draft);draft=fresh();geoCustom=false;step=0;groupTab=0;changed();}
      if(action==='pmax')return await openPmax();
      if(['builder','library','audit','queue'].includes(action))mode=action;
      if(action==='category')category=b.dataset.category;
      if(action==='inspect')inspected=b.dataset.id;
      if(action==='queue-finding'){const finding=C.audit(snapshot).find(f=>f.id===inspected);if(finding&&!queue.some(q=>q.finding.id===finding.id))queue.push({id:uid(),status:'needs_review',finding});await save();}
      if(action==='unqueue'){queue=queue.filter(q=>q.id!==b.dataset.id);await save();}
      if(action==='export-queue')return download('september-audit-review.json',{schemaVersion:1,clientSlug:client.slug,customerId:client.customerId,queue});
      if(action==='export')return download('september-campaign-draft.json',C.plan(draft,client,media));
      if(action==='remove'){await adapter.removeMedia(b.dataset.id);media=media.filter(a=>a.id!==b.dataset.id);draft.assetIds=draft.assetIds.filter(id=>id!==b.dataset.id);changed();await save();}
      if(action==='crop')return await crop(b.dataset.id);
      if(action==='validate'){const revision=draft.revision;busy=true;status('Validating on the server…');const result=await adapter.validate(C.plan(draft,client,media));validation=revision===draft.revision?{...result,revision}:null;busy=false;}
      if(action==='publish'){
        if(!validation?.ready||validation.revision!==draft.revision||!dialog.querySelector('[data-approve]')?.checked)throw new Error('Validate this revision and approve the paused campaign first.');
        busy=true;status('Submitting approved revision…');const result=await adapter.publish({token:validation.token,draftId:draft.id,revision:draft.revision,idempotencyKey:validation.idempotencyKey});validation=null;busy=false;render();status(result.message||'Request accepted. Check platform status in the activity log.');return;
      }
      if(action==='conv-open'){convOpen=true;convMsg='';convOk=false;}
      if(action==='conv-cancel'){convOpen=false;convMsg='';convOk=false;convForm={name:'',type:'WEBPAGE',category:'DEFAULT',countingType:'ONE_PER_CLICK',defaultValue:'',alwaysUseDefault:false,viewThroughDays:'30'};}
      if(action==='conv-validate'||action==='conv-create'){
        if(!adapter.createConversionAction)throw new Error('Creating conversion actions needs the publishing service connected.');
        busy=true;status(action==='conv-create'?'Creating on the server…':'Validating with Google…');
        try{
          const result=await adapter.createConversionAction({...convForm,confirm:action==='conv-create'});
          convMsg=result.message||'';convOk=!!result.ok&&result.stage!=='blocked';
          if(result.stage==='created'){if(Array.isArray(result.goals))client.goals=result.goals;convOpen=false;convForm={name:'',type:'WEBPAGE',category:'DEFAULT',countingType:'ONE_PER_CLICK',defaultValue:'',alwaysUseDefault:false,viewThroughDays:'30'};convOk=false;}
        }catch(err){convMsg=err.message;convOk=false;}
        busy=false;render();status(convMsg||'Done.',!convOk);return;
      }
      render();if(action==='inspect')dialog.querySelector('.gs-inspect')?.focus();else if(['next','back','step'].includes(action)){const body=dialog.querySelector('.gs-body');body.tabIndex=-1;body.focus({preventScroll:true});}
    }catch(err){busy=false;status(err.message,true);}});
    // Round 52 (Jefe): Manage campaign is an inline page under Google Ads on
    // the rail, never a studio dialog. The routes map here MUST NOT include
    // any manage entry, or a stray data-action on the page will re-open the
    // popup Jefe explicitly rejected. If the future needs a manage shortcut,
    // link it to /c/<slug>/manage or /c/<slug>/manage?open=<view>, not here.
    const capture=e=>{const b=e.target.closest('[data-action],[data-tool],[data-studio]');if(!b)return;const a=b.dataset.studio||b.dataset.action||b.dataset.tool;const routes={campaign:'builder','search-draft':'builder','pmax-draft':'pmax','audit-detail':'audit',audit:'audit','creative-library':'library','studio-queue':'queue'};if(routes[a]){e.preventDefault();e.stopImmediatePropagation();if(a==='search-draft'){draft.type='SEARCH';changed();typePick='SEARCH';open('builder');pickGo();return;}open(routes[a]);}};
    root.addEventListener('click',capture,true);
    return {open,getState:()=>structuredClone({draft,queue}),destroy(){clearTimeout(saveTimer);root.removeEventListener('click',capture,true);global.document.removeEventListener('keydown',escDoc,true);dialog.remove();objectUrls.forEach(u=>URL.revokeObjectURL(u));}};
  }
  global.SeptemberStudio={mount,localAdapter,httpAdapter};
})(window);
