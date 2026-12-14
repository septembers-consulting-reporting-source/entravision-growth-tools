/* Opt-in September workspace. Existing endpoints only; no Google write methods. */
(function(g){'use strict';
const C=g.SeptemberWorkspaceCore,E=C.escape;
const labels={campaigns:'Campaigns',adgroups:'Ad groups',ads:'Ads',assetgroups:'Asset groups',keywords:'Keywords',searchterms:'Search terms',assets:'Assets',accountassets:'Account level assets',campaignassets:'Campaign level assets',adgroupassets:'Ad group level assets',assetperformance:'Asset performance',audience:'Audiences',neglists:'Negative lists',history:'Change history',accountsettings:'Account settings'};
// Round 146: the dates are the one date control (static/date-control.js),
// the presets every page offers plus Today, because a live account has one.
// The server resolves them (manage_campaign.resolve_range): Google's own name
// where it has one, an explicit window on the account's date where not.
const DC=()=>g.SeptDateControl;
const RANGE_IDS=['today','yesterday','7','14','28','30','90','this_month','last_month'];
const rangePresets=()=>RANGE_IDS.map(id=>[id,(DC()&&DC().LABELS[id])||id]);
// The range in words for a footer: its name and, once a read answered, its dates.
const rangeLabel=(range,win)=>{const D=DC(),name=range==='custom'?'Custom range':((D&&D.LABELS[range])||range);
 return win&&win.start&&win.end?name+' ('+(win.start===win.end?win.start:win.start+' to '+win.end)+')':name;};
const ENUM={RESPONSIVE_SEARCH_AD:'Responsive search ad',EXPANDED_TEXT_AD:'Expanded text ad',RESPONSIVE_DISPLAY_AD:'Responsive display ad',APP_AD:'App ad',VIDEO_AD:'Video ad',DISCOVERY_AD:'Discovery ad',CALL_AD:'Call ad',SMART_CAMPAIGN_AD:'Smart campaign ad',LOCAL_AD:'Local ad',SHOPPING_PRODUCT_AD:'Shopping product ad',ENABLED:'Enabled',PAUSED:'Paused',REMOVED:'Removed',SEARCH:'Search',DISPLAY:'Display',SHOPPING:'Shopping',VIDEO:'Video',PERFORMANCE_MAX:'Performance Max',DEMAND_GEN:'Demand Gen',MULTI_CHANNEL:'Multi channel',LOCAL_SERVICES:'Local Services',EXACT:'Exact match',PHRASE:'Phrase match',BROAD:'Broad match',UNKNOWN:'Not returned',UNSPECIFIED:'Not returned'};
const pinLabel=(v)=>({HEADLINE_1:'position 1',HEADLINE_2:'position 2',HEADLINE_3:'position 3',DESCRIPTION_1:'position 1',DESCRIPTION_2:'position 2'})[v]||String(v||'').toLowerCase().replace(/_/g,' ');
const sentence=(v)=>ENUM[v]||(typeof v==='string'&&/^[A-Z][A-Z0-9_]+$/.test(v)?v.charAt(0)+v.slice(1).toLowerCase().replace(/_/g,' '):v);
const icon=(name)=>({search:'⌕',arrow:'↗',close:'×',check:'✓',plus:'+',back:'←'})[name]||name;
const button=(text,action,cls='')=>`<button type="button" class="sw-btn ${cls}" data-action="${E(action)}">${text}</button>`;
function api(ctx){const base='/c/'+encodeURIComponent(ctx.slug)+'/studio';async function req(path,body){const r=await fetch(base+path,{method:body?'POST':'GET',credentials:'same-origin',headers:{Accept:'application/json','Content-Type':'application/json','X-CSRF-Token':ctx.csrf},...(body?{body:JSON.stringify(body)}:{})});let d,unread=false;try{d=await r.json();}catch(e){d=null;unread=true;}
 // Round 928: an answer that is not JSON (the sign in page after a session ends, a refusal page) says a plain sentence and is never said as not saved (view and reach reads are sent as POST and take the read sentence). A 502, 504 or other 5xx keeps its own words below.
 const lost=()=>Object.assign(Error(body&&!/^\/(manage\/|reach-evidence)/.test(path)?'The answer could not be read. Reload the page to check before you try again.':'This could not be read just now. Try again in a minute.'),{unread:true});
 if(!r.ok){const m=d&&(d.error||d.message),o=d&&d.outcome;
 // Round 148 (review SR-148O-2): a send whose answer was lost (outcome
 // unknown) or that was refused carries the server's own sentence, said as
 // is. A 502 or 504 never claims nothing was sent: the answer may be lost.
 if(o==='unknown'||o==='refused'||o==='failed'){const e=Error(m||'Google did not answer.');e.outcome=o;e.refusedBy=d.refused_by||'';e.fix=typeof d.fix==='string'?d.fix:'';throw e;}
 if(r.status===502||r.status===504)throw Error('September did not get a readable answer (server error '+r.status+'), so it cannot tell whether anything reached Google Ads. Check the account before sending it again.'+(m?' Detail: '+m:''));
 if(unread&&r.status<500)throw lost();
 throw Error(r.status>=500?'September could not complete that request (server error '+r.status+'). Nothing was sent to Google Ads.'+(m?' Detail: '+m:''):(m||'Request failed ('+r.status+').'));}if(unread)throw lost();if(!d)throw Error('September returned an unreadable response ('+r.status+').');return d;}return {meta:()=>req('/manage-meta'),view:(v,p)=>req('/manage/'+v,p),change:p=>req('/manage-change',p),columns:p=>req('/manage-columns',p),reach:p=>req('/reach-evidence',p)};}
// Round 220 (every write must land): a change that did not land after one
// resend is Failed, said with its one fix, never as "not confirmed".
function outcomeNotice(err){return err.outcome==='refused'?(err.refusedBy==='september'?'September could not sign in to Google Ads, so nothing was sent.':'Google refused this change, so nothing was applied.'):err.outcome==='failed'?('Failed: the change is not in the account. '+(err.fix||'Open the account in Google Ads, then prepare it again.')).trim():err.outcome==='unknown'?'Google did not answer. Do not send it again; what September found in the account is below.':'Change was not confirmed. Check the account before retrying.';}
function mount(root,ctx,provider){if(!root||root.dataset.swMounted)return;root.dataset.swMounted='1';root.classList.add('sw');const oldHeading=root.parentElement?.querySelector('.mc-heading');if(oldHeading)oldHeading.hidden=true;
 const demo=provider?.demo===true, service=provider||api(ctx), initial=new URLSearchParams(location.search).get('open');
 // Round 77: render() rebuilds root.innerHTML, which would destroy an open
 // negative editor and the approvals inside it on any keystroke elsewhere.
 // This element is never inside that markup: it is kept alive in JS and put
 // back into its slot after each render, so its contents survive.
 const negativeHost=document.createElement('div');negativeHost.className='sw-negative-host';
 let negativeBusy=false;
 const asked=DC()?DC().fromUrl(location.search,RANGE_IDS,'30'):{preset:'30',from:'',to:''};
 const state={view:labels[initial]?initial:'campaigns',range:asked.preset,from:asked.from,to:asked.to,meta:null,data:null,busy:true,error:'',panel:'',detail:null,query:'',rules:[],ruleMode:'all',selected:new Set(),sort:'cost',dir:-1,cols:null,scope:{},status:'ACTIVE',trail:[],segment:'none',chips:[],notice:'',delta:10,efficiency:0,brief:'',request:0};
 const link=(path)=>'/c/'+encodeURIComponent(ctx.slug)+path;
 const format=(key,v)=>{if(v==null||v==='')return '—';if(typeof v==='string'&&v.trim()!==''&&isNaN(Number(v))&&['money','rate'].includes(state.meta?.formats?.[key]))return `<small class="sw-why">${E(v)}</small>`;if(key==='why'||state.meta?.formats?.[key]==='text')return `<small class="sw-why">${E(String(v))}</small>`;const f=state.meta?.formats?.[key];if(f==='money'||key==='cpa')return new Intl.NumberFormat(undefined,/^[A-Z]{3}$/.test(ctx.currency||'')?{style:'currency',currency:ctx.currency,maximumFractionDigits:2}:{maximumFractionDigits:2}).format(v);if(f==='rate'&&['search_is','top_is','abs_top_is','exact_is','click_share'].includes(key)&&Number(v)===.0999)return '&lt;10%';if(f==='rate'&&key.startsWith('lost_')&&Number(v)===.9001)return '&gt;90%';if(f==='rate')return (Number(v)*100).toFixed(1)+'%';if(typeof v==='number')return v.toLocaleString(undefined,{maximumFractionDigits:2});return E(sentence(v));};
 const vm=()=>state.meta?.views[state.view];
 const std=()=>vm()?.standard||[];const cols=()=>{const b=state.cols||state.meta?.saved?.[state.view]||vm()?.default||[];const hide=state.meta?.hidden||[];/* Round 426: a Leads client's hidden columns (roas) are left out; the saved order is kept. */return [...b,...std().filter(k=>!b.includes(k))].filter(k=>!hide.includes(k));};
 function visible(){return C.sort(C.filter(state.data?.rows||[],state.rules,state.query,state.ruleMode),state.sort,state.dir);}
 function available(){return vm()?.available||[];}
 function headers(){const held=state.data?.columns||[];return [...new Set([vm()?.leadKey,...cols()])].map(k=>held.find(c=>c.key===k)).filter(Boolean).concat(held.filter(c=>c.key==='segment'));}
 function download(name,text,type){const u=URL.createObjectURL(new Blob([text],{type}));const a=document.createElement('a');a.href=u;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(u),1000);}
 async function load(){const n=++state.request;state.busy=true;state.data=null;state.error='';state.selected.clear();state.detail=null;render();try{const out=await service.view(state.view,{dateRange:state.range,startDate:state.range==='custom'?state.from:'',endDate:state.range==='custom'?state.to:'',status:state.status,columns:[...new Set([...cols(),...state.rules.map(r=>r.field)])],scope:state.scope,segment:state.segment,chips:state.chips});if(n!==state.request)return;if(!out||!['complete','partial','unavailable'].includes(out.state))throw Error('Invalid account response.');if(out.state==='unavailable')throw Error(out.error||'Account read unavailable.');state.data=out;state.readAt=new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});}catch(e){if(n!==state.request)return;state.data=null;state.error=e.message;}state.busy=false;render();}
 function navigate(view,scope={},trail=[]){const keepChips=ASSET_VIEWS.includes(view)&&ASSET_VIEWS.includes(state.view)&&view!=='assets';
  state.view=view;state.scope=scope;state.trail=trail;state.cols=null;state.rules=[];state.query='';state.segment='none';state.panel='';state.sort='cost';state.dir=-1;
  // Changing level keeps the filter: "show me the sitelinks" is the question,
  // and the level is which answer you are looking at.
  if(!keepChips)state.chips=[];
  load();}
 function drillRow(r){const next=state.view==='campaigns'?(r.channel==='PERFORMANCE_MAX'?'assetgroups':'adgroups'):state.view==='adgroups'?'keywords':'searchterms';const scope=state.view==='campaigns'?{campaignId:String(r.id)}:state.view==='adgroups'?{campaignId:String(r.campaignId),adGroupId:String(r.id)}:{campaignId:String(r.campaignId),adGroupId:String(r.adGroupId),keywordRef:String(r.adGroupId)+'~'+String(r.id)};return navigate(next,scope,[...state.trail,r[vm().leadKey]]);}
 function metric(label,key,value,note){return `<div><span>${label}</span><strong>${format(key,value)}</strong><small>${note}</small></div>`;}
 function headline(){const t=state.segment!=='none'?{}:C.totals(visible());return `<div class="sw-heading"><div><p class="sw-eyebrow">GOOGLE ADS / MANAGE CAMPAIGN</p><h1>Make the next move count.</h1><p class="sw-muted">${E(ctx.accountLabel||'Account workspace')} <span>·</span> ${E(ctx.currency||'currency not recorded')} <span>·</span> ${demo?'Illustrative account':'Connected account'}</p></div><div class="sw-head-actions">${button('Scenario planner','scenario')}${button('Review selected <span aria-hidden="true">↗</span>','review','sw-primary')}</div></div>
 <div class="sw-summary">${state.segment!=='none'?'<p>Segmented rows shown below. Summary is withheld to avoid double counting.</p>':''}${metric('Spend','cost',t.cost,'Returned rows · selected period')}${metric('Conversions','conversions',t.conversions,'Google Ads attribution')}${metric('Cost / conversion','cpa',t.cpa,'Spend ÷ conversions')}${metric('Conversion value','conv_value',t.conv_value,'Platform value · not profit')}</div>`;}
 function focus(){const rows=visible(), candidates=rows.filter(r=>r.cost>0&&r.conversions===0), spend=candidates.reduce((a,r)=>a+r.cost,0);return `<section class="sw-focus"><div class="sw-focus-label"><span class="sw-ring">↗</span><span>YOUR NEXT<br><b>INVESTIGATION</b></span></div><div><h2>${candidates.length?`${candidates.length} ${labels[state.view].toLowerCase()} with spend and no conversions`:'Start with the evidence behind a result'}</h2><p>${candidates.length?`${format('cost',spend)} in the returned rows. Check conversion lag and tracking before changing delivery.`:'Select a row to inspect its source, scope and next steps. A metric alone is not a verdict.'}</p></div>${button(candidates.length?'Investigate →':'Open evidence →','investigate','sw-text')}</section>`;}
 // 2026-09-14 (Jefe): "it doesn't look good ... it has to have account level
 // asset, a campaign level asset ... the navigational look and operations".
 // Four asset views as four tabs would be four places to lose your way. They
 // are one destination with a level chosen inside it, and the tab shows which
 // level you are on rather than making you hunt for it.
 const ASSET_LEVELS=[['assets','Library','Everything the account owns, whether or not it serves anywhere.'],
  ['accountassets','Account level','Serves across every campaign that does not override it.'],
  ['campaignassets','Campaign level','Attached to one campaign.'],
  ['adgroupassets','Adgroup level','Attached to one ad group.'],
  ['assetperformance','Performance','Cost and clicks by the role an asset serves in.']];
 const ASSET_VIEWS=ASSET_LEVELS.map(l=>l[0]);
 const onAssets=()=>ASSET_VIEWS.includes(state.view);
 function assetLevels(){if(!onAssets())return '';
  const here=ASSET_LEVELS.find(l=>l[0]===state.view);
  return `<div class="sw-levels" role="group" aria-label="Asset level">${ASSET_LEVELS.map(([k,l])=>`<button class="sw-level${state.view===k?' on':''}" data-view="${k}" aria-pressed="${state.view===k}">${E(l)}</button>`).join('')}<small>${E(here?here[2]:'')}</small></div>`;}
 function assetFilters(){if(!onAssets())return '';
  const all=state.meta?.chips||[];if(!all.length)return '';
  const picked=state.chips||[];
  // The library owns no roles, so only kinds are offered there. Offering a
  // role filter that cannot be answered is worse than offering none.
  const usable=state.view==='assets'?all.filter(c=>c.kind!=='field_type'):all;
  return `<div class="sw-chips" role="group" aria-label="Filter by asset"><span>SHOW ONLY</span>${usable.map(c=>`<button class="sw-chip${picked.includes(c.key)?' on':''}" data-chip="${E(c.key)}" aria-pressed="${picked.includes(c.key)}">${E(c.label)}</button>`).join('')}${picked.length?button('Clear','chips-clear','sw-text'):''}</div>`;}
 function nav(){return `<nav class="sw-tabs" aria-label="Manage views"><div class="sw-tabs-scroll" tabindex="0" role="group" aria-label="Manage views, scrolls sideways">${Object.entries(labels).filter(([k])=>!ASSET_VIEWS.includes(k)||k==='assets').map(([k,l])=>`<button data-view="${k}" aria-current="${onAssets()&&k==='assets'?'page':state.view===k?'page':'false'}">${k==='assets'?'Assets':l}</button>`).join('')}</div><a href="${link('/manage?classic=1&open=queue')}">Review queue ↗</a></nav>`;}
 function rangeName(){return rangeLabel(state.range,state.data&&state.data.window);}
 function dateControl(){const D=DC();if(!D)return '';const w=state.data&&state.data.window,custom=state.range==='custom';
  const href=id=>{const u=new URL(location.href);u.searchParams.delete('from');u.searchParams.delete('to');u.searchParams.set('range',id);return u.pathname+u.search;};
  return D.html({active:state.range,start:custom?state.from:(w&&w.start),end:custom?state.to:(w&&w.end),presets:rangePresets(),href,
   custom:{action:location.pathname,from:'from',to:'to'},sub:state.range==='today'?"today so far &middot; in the account's timezone":undefined});}
 function setRange(change){if(change.compare)return;state.range=change.preset;state.from=change.from||'';state.to=change.to||'';
  try{const u=new URL(location.href);['range','from','to'].forEach(k=>u.searchParams.delete(k));if(state.range==='custom'){u.searchParams.set('from',state.from);u.searchParams.set('to',state.to);}else if(state.range!=='30'){u.searchParams.set('range',state.range);}history.replaceState(history.state,'',u.pathname+u.search+u.hash);}catch(e){}
  // Evidence belongs to a period: what is on screen stops being current.
  reach={key:'',state:'idle',data:null,error:''};load();}
 function tools(){return `<div class="sw-tools"><label class="sw-search"><span aria-hidden="true">⌕</span><input aria-label="Search returned rows" data-input="query" placeholder="Find a campaign, keyword or asset…" value="${E(state.query)}"></label><div>${button('+ Add filter','filters')}${button('Segment','segments')}${button('Columns','columns')}${button('↓ Export','export')}${dateControl()}${button('↻','reload')}</div></div><div class="sw-lenses"><span>WORKING VIEWS</span>${button('All returned rows','reset','sw-chip')}${button('Spend without conversions','waste','sw-chip')}${(state.meta?.sets?.[state.view]||[]).map((s,i)=>`<button class="sw-chip" data-preset="${i}">${E(s.name)}</button>`).join('')}<span class="sw-scope">${state.rules.length} filters · ${visible().length} rows</span></div>${state.trail.length?`<div class="sw-trail">${button('← Account','up','sw-text')} ${state.trail.map(E).join(' / ')} ${state.scope.campaignId?button('Campaign ad groups','campaign-scope','sw-text'):''} ${state.scope.adGroupId?button('Ad group keywords','adgroup-scope','sw-text'):''} <small>Campaign ${E(state.scope.campaignId||'')} ${state.scope.adGroupId?'· Ad group '+E(state.scope.adGroupId):''}</small></div>`:''}`;}
 function filterPanel(){const fields=[{key:vm()?.leadKey,label:vm()?.leadLabel,group:'Identity'},...available().filter(c=>!c.lead)];return `<section class="sw-panel"><div class="sw-panel-head"><div><h2>Build your investigation</h2><p>Filter by campaign, ad group or any available field. Filters apply to returned rows; adding a field reads that field first. Rates use decimal values: 0.10 = 10%.</p></div>${button('Close','close')}</div><form data-form="filter" class="sw-filter-builder"><label>Field<select name="field">${fields.map(c=>`<option value="${E(c.key)}">${E(c.group)} · ${E(c.label)}</option>`).join('')}</select></label><label>Condition<select name="op"><option value="gt">Greater than</option><option value="gte">At least</option><option value="lt">Less than</option><option value="lte">At most</option><option value="eq">Numeric equals</option><option value="is">Text equals</option><option value="contains">Contains</option><option value="missing">Is missing</option></select></label><label>Value<input name="value" placeholder="Enter a value"></label><button class="sw-btn sw-primary">Add condition</button></form><div class="sw-filter-rules"><label>Match <select data-change="ruleMode"><option value="all" ${state.ruleMode==='all'?'selected':''}>all conditions</option><option value="any" ${state.ruleMode==='any'?'selected':''}>any condition</option></select></label>${state.rules.map((r,i)=>`<button class="sw-chip" data-remove-rule="${i}">${E(fields.find(c=>c.key===r.field)?.label||r.field)} ${E(r.op)} ${E(r.value)} <span>×</span></button>`).join('')}</div></section>`;}
 function columnPanel(){const groups={};available().filter(c=>!c.lead).forEach(c=>(groups[c.group]??=[]).push(c));return `<section class="sw-panel"><div class="sw-panel-head"><div><h2>Your view, your questions.</h2><p>Available fields come from September’s account registry. Identity stays visible.</p></div>${button('Done','close')}</div><div class="sw-col-editor"><div>${Object.entries(groups).map(([group,fields])=>`<details open><summary>${E(group)} <small>${fields.length}</small></summary><div class="sw-check-grid">${fields.map(c=>std().includes(c.key)?`<label><input type="checkbox" checked disabled>${E(c.label)} <small>standard</small></label>`:`<label><input type="checkbox" data-column="${E(c.key)}" ${cols().includes(c.key)?'checked':''}>${E(c.label)}</label>`).join('')}</div></details>`).join('')}</div><aside><p class="sw-eyebrow">COLUMN ORDER</p><p class="sw-locked">${E(vm()?.leadLabel)} · always visible</p>${cols().filter(k=>k!==vm()?.leadKey).map(k=>`<div class="sw-order" draggable="true" data-order-key="${E(k)}" tabindex="0" aria-label="Drag ${E(k)} to reorder; Alt and arrow keys also reorder"><span>⠿ ${E(available().find(c=>c.key===k)?.label||k)}</span><button data-move="${E(k)}" aria-label="Move ${E(k)} up">↑</button>${std().includes(k)?'':`<button data-drop="${E(k)}" aria-label="Remove ${E(k)}">×</button>`}</div>`).join('')}<form data-form="preset"><label>Name this column set<input name="name" required maxlength="80" placeholder="Monday growth review"></label><button class="sw-btn sw-primary">Save column set</button></form></aside></div></section>`;}
 function segmentPanel(){const options=state.meta?.segments?.[state.view]||[];const groups={};options.forEach(o=>(groups[o.group]??=[]).push(o));return `<section class="sw-panel"><div class="sw-panel-head"><div><h2>See what’s inside the total</h2><p>One breakdown at a time. Conversion breakdowns use conversion metrics only. Unsupported combinations return a named error.</p></div>${button('Close','close')}</div><label>Break down by<select data-change="segment"><option value="none">No segment</option>${Object.entries(groups).map(([g,opts])=>`<optgroup label="${E(g)}">${opts.map(o=>`<option value="${E(o.key)}" ${state.segment===o.key?'selected':''}>${E(o.label)}</option>`).join('')}</optgroup>`).join('')}</select></label>${!options.length?'<p>No segment registry is available for this view. Install the included read-layer update.</p>':''}<p>Time, delivery and conversion options vary by resource. Samples are illustrative; live values must come from Google.</p></section>`;}
 // 2026-09-14 (Jefe): "I just see a whole lot of text text text text assets".
 // An image asset is a picture, and a list of file names is the least useful
 // way to show one. The URL is Google's own, already on the row from the
 // asset read, so nothing extra is fetched to know what an asset is. A video
 // is deliberately not shown as a picture: its thumbnail would have to come
 // from YouTube, and the page would then depend on a third party to say what
 // the account owns. It reads as a marked video instead.
 function rowThumb(r){
  if(!onAssets())return '';
  if(r.videoId||r.asset_type==='YOUTUBE_VIDEO')return '<span class="sw-thumb sw-thumb-video" aria-hidden="true">▶</span>';
  if(r.imageUrl)return `<img class="sw-thumb" loading="lazy" decoding="async" src="${E(r.imageUrl)}" alt="">`;
  return '';
 }
 // Where a linked asset actually sits, under its own name rather than in a
 // column you have to go looking for.
 function rowWhere(r){
  if(!onAssets())return '';
  const parts=[r.role?sentence(r.role):'',r.adgroup||'',r.campaign||''].filter(Boolean);
  return parts.length?`<small class="sw-sub">${E(parts.join(' · '))}</small>`:'';
 }
 // Round 109 (Jefe): "the same typography and enabled paused look as the
 // Meta manage ads ... and I like how meta shows ↑ 25.6% vs prior under
 // cost/result, make it so Google has that" for every metric column. The
 // columns are what they were; the name leads in bold with the id and type
 // under it, the status is a pill, and every metric that has a prior value
 // says how it moved. Lower is better for costs and lost share, higher for
 // the rest, and spend on its own is neither, so it is not coloured.
 const LOWER_IS_BETTER=new Set(['cost_per_conv','avg_cpc','cpa','lost_is_rank','lost_top_is_rank','lost_abs_top_is_rank','lost_is_budget','lost_top_is_budget','lost_abs_top_is_budget','display_lost_is_rank','display_lost_is_budget']);
 const NEUTRAL=new Set(['cost','impressions']);
 const SHARE_KEYS=new Set(['search_is','search_exact_is','click_share','top_is','abs_top_is','lost_is_rank','lost_top_is_rank','lost_abs_top_is_rank','lost_is_budget','lost_top_is_budget','lost_abs_top_is_budget','abs_top_pct','top_pct','display_is','display_lost_is_rank','display_lost_is_budget','relative_ctr']);
 const censored=v=>Number(v)===.0999||Number(v)===.9001;
 function delta(key,now,was){
  if(typeof now!=='number'||typeof was!=='number'||!Number.isFinite(now)||!Number.isFinite(was))return '';
  if(censored(now)||censored(was))return '<small class="sw-delta sw-flat">prior censored</small>';
  let text,dir;
  if(SHARE_KEYS.has(key)){const pts=(now-was)*100;dir=Math.sign(Math.round(pts*10));text=(dir>0?'↑ ':dir<0?'↓ ':'')+Math.abs(pts).toFixed(1)+' pts vs prior';}
  else{if(was===0)return '<small class="sw-delta sw-flat">no prior</small>';const pct=(now/was-1)*100;dir=Math.sign(Math.round(pct*10));text=(dir>0?'↑ ':dir<0?'↓ ':'')+Math.abs(pct).toFixed(1)+'% vs prior';}
  const tone=dir===0||NEUTRAL.has(key)?'sw-flat':(LOWER_IS_BETTER.has(key)?dir<0:dir>0)?'sw-good':'sw-bad';
  return `<small class="sw-delta ${tone}">${text}</small>`;
 }
 function metricCell(c,r){
  const v=r[c.key],cmp=state.data?.comparison;
  if(!cmp||cmp.state!=='complete'||!cmp.metrics.includes(c.key)||typeof v!=='number')return format(c.key,v);
  const was=r.previous?r.previous[c.key]:undefined;
  return `<strong>${format(c.key,v)}</strong>${r.previous?delta(c.key,v,was)||'<small class="sw-delta sw-flat">no prior</small>':'<small class="sw-delta sw-flat">new in period</small>'}`;
 }
 function badge(r){const s=r.status,cls=s==='ENABLED'?'sw-good-badge':s==='REMOVED'?'sw-warn-badge':'';return `<span class="sw-badge ${cls}">${format('status',s)}</span>`;}
 function subline(r){
  if(onAssets())return rowWhere(r);
  const parts=[r.id!=null&&String(r.id)!==String(r[vm().leadKey])?String(r.id):'',r.channel?sentence(r.channel):'',r.type?sentence(r.type):''].filter(Boolean);
  return parts.length?`<small class="sw-sub">${E(parts.join(' · '))}</small>`:'';
 }
 function compareFoot(){const cmp=state.data?.comparison;if(!cmp)return '';
  if(cmp.state==='complete')return ` · vs ${E(cmp.previous)}${cmp.equalLength?'':' (calendar months, unequal length)'}`;
  if(cmp.state==='unavailable')return ` · <span class="sw-foot-warn">no comparison: ${E(cmp.reason)}</span>`;
  return '';}
 function table(){const rows=visible(),columns=headers();return `<div class="sw-table-wrap"><table class="sw-table"><thead><tr><th class="sw-select"><span class="sw-sr">Select</span></th>${columns.map(c=>`<th draggable="${c.key!==vm().leadKey && c.key!=='segment'}" data-order-key="${E(c.key)}" aria-sort="${state.sort===c.key?(state.dir===1?'ascending':'descending'):'none'}"><button data-sort="${E(c.key)}">${E(c.label)} ${state.sort===c.key?(state.dir===1?'↑':'↓'):''}</button></th>`).join('')}<th><span class="sw-sr">Evidence</span></th></tr></thead><tbody>${rows.map((r,i)=>`<tr class="${state.selected.has(String(r.rowKey||r.id))?'sw-selected':''}"><td><input type="checkbox" aria-label="Select ${E(r[vm().leadKey])}" data-select="${E(r.rowKey||r.id)}" ${state.selected.has(String(r.rowKey||r.id))?'checked':''}></td>${columns.map((c,j)=>`<td>${j===0?`<button class="sw-row-name" data-row-drill="${i}">${rowThumb(r)}<span>${E(r[c.key]??'Unnamed')}</span></button>${subline(r)}`:c.key==='status'?`${badge(r)}${r.reason?`<small class="sw-sub">${E(r.reason)}</small>`:''}`:metricCell(c,r)}</td>`).join('')}<td><button class="sw-row-open" data-detail="${i}" aria-label="Inspect ${E(r[vm().leadKey])}">↗</button></td></tr>`).join('')||`<tr><td colspan="${columns.length+2}" class="sw-empty">No rows match this view. Clear filters or change the date range.</td></tr>`}</tbody></table></div><footer class="sw-table-foot"><span>${rows.length} shown / ${(state.data?.rows||[]).length} returned · API result may be capped</span><span>Google Ads · ${E(rangeName())}${compareFoot()} · read at ${E(state.readAt||'—')}</span></footer>`;}
 // The panel itself. Only what the server could establish is drawn; anything
 // absent says so and says why, because a blank row and a row Google censored
 // are different facts.
 function pct(v){return (v*100).toFixed(1)+'%';}
 function reachPanel(){
  if(!['campaigns','adgroups','keywords'].includes(state.view))return '';
  if(state.segment!=='none')return `<h3>Reach and competition</h3><p class="sw-muted">Not compared while a segment is applied. Remove the segment to inspect this row on its own.</p>`;
  if(reach.state==='loading')return `<h3>Reach and competition</h3><p class="sw-muted">Reading two windows from Google Ads…</p>`;
  if(reach.state==='unavailable')return `<h3>Reach and competition</h3><p class="sw-muted">${E(reach.error)}</p>${button('Try this read again','reach-retry','sw-text')}`;
  if(reach.state!=='complete'||!reach.data)return '';
  const d=reach.data;
  const line=(label,pair,why)=>{
   if(pair)  {const delta=(pair.current-pair.previous)*100;
    const tone=delta>0?'sw-worse':delta<0?'sw-better':'';
    return `<dt>${E(label)}</dt><dd>${pct(pair.previous)} → ${pct(pair.current)} <b class="${tone}">${delta>0?'↑':delta<0?'↓':'→'} ${Math.abs(delta).toFixed(1)} pp</b></dd>`;}
   const reason=why?[why.previous,why.current].filter(Boolean).join(' / '):'';
   return `<dt>${E(label)}</dt><dd class="sw-muted">Not compared${reason?': '+E(reason):''}</dd>`;};
  const q=d.quality;
  const qualityBlock=q?`<h4>Quality score</h4><dl>
    <dt>Now</dt><dd>${q.current!=null?E(q.current):'<span class="sw-muted">Not returned</span>'}</dd>
    ${['overall','adRelevance','landingPage','expectedCtr'].map(k=>{
      const was=q.previousHistorical&&q.previousHistorical[k],now=q.historical&&q.historical[k];
      const label={overall:'Historical score',adRelevance:'Ad relevance',landingPage:'Landing page experience',expectedCtr:'Expected CTR'}[k];
      if(now==null&&was==null)return `<dt>${label}</dt><dd class="sw-muted">Not returned for this window</dd>`;
      return `<dt>${label}</dt><dd>${was!=null?E(was)+' → ':''}${now!=null?E(now):'<span class="sw-muted">not returned</span>'}</dd>`;}).join('')}
    </dl><p class="sw-muted">Now is the score as it stands. The rest are Google's historical metrics for the compared windows, which is a different question from what the score is today.</p>`:'';
  return `<h3>Reach and competition</h3>
   <p class="sw-muted">${E(d.previousPeriod)} compared with ${E(d.period)} · ${E(d.source)}</p>
   <dl>${line('Lost impression share (rank)',d.rank,d.rankUnavailable)}
   ${d.budget!==undefined&&d.identity.level==='campaign'?line('Lost impression share (budget)',d.budget,d.budgetUnavailable):`<dt>Lost impression share (budget)</dt><dd class="sw-muted">${E(d.budgetScope)}</dd>`}
   <dt>Cost / conversion</dt><dd>${format('cpa',d.previousCPA)} → ${format('cpa',d.currentCPA)}</dd>
   <dt>Conversions</dt><dd>${format('conversions',d.previousConversions)} → ${format('conversions',d.currentConversions)}</dd></dl>
   ${qualityBlock}
   ${(d.diagnosis&&d.diagnosis.findings||[]).filter(f=>f.state==='complete').map(f=>`<p>${E(f.why)}</p><ul class="sw-checks">${(f.checks||[]).map(c=>`<li>${E(c)}</li>`).join('')}</ul>`).join('')}
   <details><summary>Auction Insights</summary><p class="sw-muted">${E(d.auctionInsights.message)}</p><p class="sw-muted">The importer is not built yet, so there is nothing to upload to. This section says what it would take rather than pretending a read failed.</p></details>
   ${d.qualityHistory?(d.qualityHistory.state==='complete'?`<details><summary>Quality score history, ${E(d.qualityHistory.days)} days</summary><table class="sw-mini"><thead><tr><th>Date</th><th>Score</th><th>Ad relevance</th><th>Landing page</th><th>Expected CTR</th></tr></thead><tbody>${d.qualityHistory.points.map(pt=>`<tr><td>${E(pt.date)}</td><td>${pt.overall!=null?E(pt.overall):'—'}</td><td>${E(sentence(pt.adRelevance)||'—')}</td><td>${E(sentence(pt.landingPage)||'—')}</td><td>${E(sentence(pt.expectedCtr)||'—')}</td></tr>`).join('')}</tbody></table><p class="sw-muted">Each day keeps its own band. A band is a category, so it is never averaged across the window.</p></details>`:`<details><summary>Quality score history</summary><p class="sw-muted">${E(d.qualityHistory.error||'Not read.')}</p></details>`):''}
   <p class="sw-muted sw-limits">${(d.diagnosis&&d.diagnosis.limitations||[]).map(E).join(' ')}</p>`;
 }
 function detail(){if(!state.detail)return '';const r=state.detail,t=C.totals([r]),priced=r.cost!=null||r.conversions!=null,next=state.view==='campaigns'&&r.channel==='PERFORMANCE_MAX'?'assetgroups':{campaigns:'adgroups',adgroups:'keywords',keywords:'searchterms'}[state.view];return `<aside class="sw-evidence" aria-label="Evidence inspector"><div class="sw-panel-head"><p class="sw-eyebrow">EVIDENCE / ${E(labels[state.view]).toUpperCase()}</p>${button('×','dismiss-detail')}</div><h2>${E(r[vm()?.leadKey])}</h2><p class="sw-muted">Resource ${E(r.id)}${priced?' · '+E(rangeName()):''}</p>${priced?`<div class="sw-evidence-score"><span>Cost / conversion</span><strong>${format('cpa',t.cpa)}</strong><small>Cost divided by attributed conversions</small></div>`:`<div class="sw-evidence-score"><span>${E(labels[state.view])}</span><strong>${E(r.members!=null?r.members+(Number(r.members)===1?' item':' items'):sentence(r.status)||'—')}</strong><small>${state.view==='neglists'?'Negative keyword lists carry no spend of their own. Cost appears on the campaigns they are attached to.':'This view does not report spend, so no cost per result is shown.'}</small></div>`}<h3>What we know</h3><dl><dt>Delivery switch</dt><dd>${E(sentence(r.status)||'Not returned')}</dd><dt>Status reason</dt><dd>${E(sentence(r.reason)||'Not returned on this view')}</dd><dt>Source</dt><dd>${demo?'Illustrative fixture':'Google Ads read'}</dd><dt>Attribution</dt><dd>Platform-reported conversions</dd></dl>${reachPanel()}<h3>What to check next</h3><p>${priced?'Confirm your conversion action, allow for reporting lag, and check the search terms or creative behind this result.':'Check where this is attached and what it excludes before changing it.'}</p>${next?button('Explore '+labels[next].toLowerCase()+' →','drill','sw-primary'):''}${button('Create investigation note','note')}<a class="sw-link" href="${link('/manage?classic=1&open='+state.view)}">Open existing management actions ↗</a><div class="sw-proof">No recommendation has changed this account. Review edits through September’s existing validation workflow.</div></aside>`;}
 function scenarioPanel(){const rows=state.selected.size?visible().filter(r=>state.selected.has(String(r.rowKey||r.id))):visible(),t=C.totals(rows),s=C.scenario(t.cost,t.conversions,state.delta,state.efficiency);return `<section class="sw-panel sw-scenario"><div class="sw-panel-head"><div><p class="sw-eyebrow">SCENARIO PLANNER</p><h2>Test an assumption before you spend.</h2><p>A proportional model of ${state.selected.size?'selected':'returned'} rows for this period. This is not a forecast or a budget change.</p></div>${button('Close','close')}</div><div class="sw-scenario-grid"><div><label>Spend change <b>${state.delta>0?'+':''}${state.delta}%</b><input aria-label="Spend change percent" type="range" min="-50" max="50" value="${state.delta}" data-input="delta"></label><label>Assumed CPA change <b>${state.efficiency>0?'+':''}${state.efficiency}%</b><input aria-label="Assumed CPA change percent" type="range" min="-30" max="50" value="${state.efficiency}" data-input="efficiency"></label><p>Increasing CPA assumes efficiency gets worse. It reduces modeled conversions at the same spend.</p></div><div class="sw-scenario-result"><span>Modeled conversions</span><strong>${s?format('conversions',s.conversions):'Unavailable'}</strong><p>${s?`${format('cost',s.cost)} modeled spend · ${format('cpa',s.cpa)} assumed CPA`:'Requires positive spend and conversions.'}</p><small>Formula: spend × (1 + spend change) ÷ [current CPA × (1 + CPA change)]</small></div></div></section>`;}
 function reviewPanel(){const selected=visible().filter(r=>state.selected.has(String(r.rowKey||r.id)));return `<section class="sw-panel"><div class="sw-panel-head"><div><p class="sw-eyebrow">DECISION WORKSPACE</p><h2>Leave a decision someone can follow.</h2><p>${selected.length} selected rows. Notes are downloadable, not automatically saved to the account.</p></div>${button('Close','close')}</div><div class="sw-review-grid"><div>${selected.map(r=>`<p class="sw-review-row">${E(r[vm().leadKey])}<span>${format('cost',r.cost)} · ${format('conversions',r.conversions)} conversions</span></p>`).join('')||'<p>Select rows in the table to attach their evidence.</p>'}<label>Hypothesis / owner / next check<textarea data-input="brief" placeholder="What happened, what we should test, who owns it, and when to check the result…">${E(state.brief)}</textarea></label>${button('Download investigation','download-note','sw-primary')}</div><aside class="sw-proof"><h3>A decision needs a receipt</h3><p>The note includes resource IDs, selected columns, filters, date range and the current read timestamp.</p><p>Use the existing review queue for account changes. Compilation and Google validation must remain separate.</p><a class="sw-link" href="${link('/manage?classic=1&open=queue')}">Open review queue ↗</a></aside></div></section>`;}
 function creativePanel(){return `<section class="sw-panel"><div class="sw-panel-head"><div><p class="sw-eyebrow">CREATIVE → PERFORMANCE</p><h2>Turn an observation into the next creative test.</h2><p>Keep the hypothesis, source result and production brief together.</p></div>${button('Close','close')}</div>${demo?`<div class="sw-creative-grid">${['Show the everyday use','Answer the strongest objection','Make the offer tangible'].map((title,i)=>`<article><div class="sw-art sw-art-${i}"><div class="sw-product"></div><span>${['BUILT FOR<br>THE EVERYDAY.','LESS GUESSING.<br>MORE GOING.','YOUR NEXT<br>GOOD FIND.'][i]}</span><small>ILLUSTRATIVE CREATIVE</small></div><div><p class="sw-eyebrow">TEST ${i+1} / ${['DEMONSTRATION','PROOF','OFFER'][i]}</p><h3>${title}</h3><p>${['Show the product solving one specific problem in the first three seconds.','Replace a broad claim with a verifiable product detail.','Keep the promise in the ad consistent with the landing page.'][i]}</p><button class="sw-btn" data-brief="${i}">Use this brief →</button></div></article>`).join('')}</div>`:'<p class="sw-note">Creative assets are managed in your existing library. This view does not infer asset-level performance from campaign totals.</p>'}<div class="sw-panel-links"><a href="${link('/creative')}">Creative library ↗</a><a href="${link('/creative-briefs')}">Creative briefs ↗</a></div></section>`;}

 // Round 69. Reach and competition evidence for the inspected row.
 //
 // Fetched on inspect rather than with the table: two windows per view on every
 // table load would double the Manage read for a panel nobody has opened.
 //
 // Every response carries the row it was asked for. A slow answer that arrives
 // after the person has moved on is dropped rather than painted into whatever
 // row is open now, which is the failure that makes an inspector untrustworthy:
 // the numbers are real, they are just about something else.
 let reach={key:'',state:'idle',data:null,error:''};
 let reachSeq=0;
 // 2026-09-14, from Codex's second review: the key left the date range out, so
 // the same row kept evidence from a different period when the range changed,
 // and a failed read stuck with no way to ask again. The range is part of what
 // the evidence IS, so it belongs in the key.
 const reachKey=r=>[state.view,state.data?.dateRange||state.range,r&&(r.rowKey||r.id),r&&r.adGroupId].join('|');
 async function loadReach(r){
  if(!['campaigns','adgroups','keywords'].includes(state.view))return;
  const key=reachKey(r);
  // A completed read is reused. A failed one is not: a person clicking again
  // is asking for a retry, and answering a retry from a cached failure is the
  // product refusing to try while looking like it tried.
  if(reach.key===key&&(reach.state==='loading'||reach.state==='complete'))return;
  const seq=++reachSeq;
  reach={key,state:'loading',data:null,error:''};render();
  try{
   // Only the ids travel. The current quality score used to ride along from
   // the row and be displayed as an account fact, which is the page supplying
   // its own evidence. The server reads it now.
   const out=await service.reach({view:state.view,dateRange:state.data?.dateRange||state.range,startDate:state.range==='custom'?state.from:'',endDate:state.range==='custom'?state.to:'',
     row:{id:String(r.id||''),adGroupId:String(r.adGroupId||'')}});
   if(seq!==reachSeq)return;                     // a newer row is being looked at
   if(out&&out.state==='complete')reach={key,state:'complete',data:out.evidence,error:''};
   else reach={key,state:'unavailable',data:null,error:(out&&out.error)||'No reason was returned.'};
  }catch(err){
   if(seq!==reachSeq)return;
   reach={key,state:'unavailable',data:null,error:err.message};
  }
  render();
 }
 let mutation=null;
 function chosen(){return visible().filter(r=>state.selected.has(String(r.rowKey||r.id)));}
 function changeState(){const rows=chosen();if(rows.length===0)return {ok:false,hint:'Select one row to prepare a change.'};if(rows.length>1)return {ok:false,hint:rows.length+' rows selected. Account changes are prepared one row at a time, so clear the rest.'};const r=rows[0];if(r.status==='REMOVED')return {ok:false,row:r,hint:'This row is removed. Removed items cannot be changed.'};return {ok:true,row:r,hint:'Ready: '+String(r[vm()?.leadKey]||r.id)+'. Every change is validated with Google before anything is applied.'};}
 // 2026-09-14 (Jefe): "did you test creating ... keywords in platform, ad
 // groups in platform". The answer was that the workspace could not do either:
 // status changes and ad copy were the only writes it carried, and adding a
 // keyword meant leaving for the classic screen. These are the entry points
 // for the creates. Each one needs a parent, and the parent comes from the
 // selected row or from the drill scope, never from a free typed id.
 function creates(){
  const one=chosen().length===1?chosen()[0]:null;
  const out=[];
  if(state.view==='campaigns'&&one)out.push(['create-adgroup','New ad group in '+String(one.name||one.id)]);
  if(state.view==='adgroups'&&(one||state.scope.campaignId))out.push(['create-adgroup','New ad group']);
  if(state.view==='keywords'&&(one||state.scope.adGroupId))out.push(['add-keyword','Add keyword']);
  if(state.view==='searchterms'&&one)out.push(['add-keyword','Add as keyword']);
  if(state.view==='neglists'){out.push(['create-list','New negative list']);if(one)out.push(['add-negative','Add negative to '+String(one.name||one.id)]);}
  // 2026-09-14 (Jefe): "should be able to add account level settings ... the
  // tracking url". One row, one account, so the row is taken from the view
  // rather than from a selection: there is nothing else it could be.
  if(state.view==='accountsettings'&&(state.data?.rows||[]).length)out.push(['update-account','Edit account settings']);
  return out;
 }
 function createControls(){if(state.view==='searchterms'){const n=chosen().length;return n?`<div class="sw-negatives"><div class="sn-selection"><strong>${n} selected</strong><button class="sw-btn sw-primary" data-action="negative-selected">Add as negatives</button>${n===1?'<button class="sw-btn" data-create="add-keyword">Add as keyword</button>':''}</div><div data-negative-editor></div></div>`:'';}const c=creates();const settings=state.view==='accountsettings';const hint={campaigns:'Select one campaign to add an ad group to it.',adgroups:'Select one ad group, or open a campaign, to add another ad group.',keywords:'Select one keyword, or open an ad group, to add another keyword.',searchterms:'Select one search term to add it as a keyword or exclude it.',neglists:'',accountsettings:'These settings apply to the whole account. A change here affects every campaign in it.'}[state.view];
  if(!c.length&&!hint)return '';
  return `<div class="sw-tools sw-creates"><div>${c.map(([k,l])=>`<button class="sw-btn" data-create="${k}">${E(l)}</button>`).join('')}</div><small>${c.length?(settings?'Nothing is sent until Google has validated it. Account settings take effect immediately once applied.':'Everything created here arrives paused, and nothing is sent until Google has validated it.'):E(hint)}</small></div>`;}
 function manageControls(){const linked=['accountassets','campaignassets','adgroupassets'].includes(state.view);
  if(linked)return `<div class="sw-tools"><label>Serving <select data-change="status">${Object.entries({ACTIVE:'Enabled and paused',ALL:'All statuses',ENABLED:'Enabled',PAUSED:'Paused',REMOVED:'Removed'}).map(([k,v])=>`<option value="${k}" ${state.status===k?'selected':''}>${v}</option>`).join('')}</select></label><small>Serving is whether the link is switched on. Policy is Google's review of the asset itself, and the two are different questions.</small></div>`;
  if(!['campaigns','adgroups','ads','keywords'].includes(state.view))return '';const g=changeState(),off=g.ok?'':'disabled',editable=g.ok&&(state.view!=='ads'||g.row.type==='RESPONSIVE_SEARCH_AD');return `<div class="sw-tools"><label>Status <select data-change="status">${Object.entries({ACTIVE:'Enabled and paused',ALL:'All statuses',ENABLED:'Enabled',PAUSED:'Paused',REMOVED:'Removed'}).map(([k,v])=>`<option value="${k}" ${state.status===k?'selected':''}>${v}</option>`).join('')}</select></label><div>${['ENABLED','PAUSED','REMOVED'].map((k,i)=>`<button class="sw-btn" data-mutation="${k}" ${off||(g.ok&&g.row.status===k?'disabled':'')}>${['Enable selected','Pause selected','Remove selected'][i]}</button>`).join('')}${state.view==='ads'?`<button class="sw-btn" data-mutation="edit" ${editable?'':'disabled'}>Edit selected ad</button>`:''}</div><small data-change-hint>${E(g.hint)}${g.ok&&state.view==='ads'&&!editable?' Copy editing is available for responsive search ads only.':''}</small></div>`;}
 // 2026-09-14 (Jefe): "when creating an ad group that has to match the
 // option available based on the campaign type" and "if its tcpa then it needs
 // to have the tcpa i want same with troas". The field offered comes from the
 // parent campaign's own bidding strategy, carried on every campaign row. The
 // server checks the same thing against the live account before anything is
 // sent, so a stale row can never talk the product into the wrong bid.
 const ADGROUP_BID={
  MANUAL_CPC:{key:'cpcBidMicros',label:'Maximum CPC bid',placeholder:'2.50',scale:1e6,hint:'Account currency. Left empty, the ad group inherits the campaign bid.'},
  ENHANCED_CPC:{key:'cpcBidMicros',label:'Maximum CPC bid',placeholder:'2.50',scale:1e6,hint:'Account currency. Google adjusts it on each auction.'},
  TARGET_SPEND:{key:'cpcBidMicros',label:'Maximum CPC bid',placeholder:'2.50',scale:1e6,hint:'Account currency. Caps any single click under maximize clicks.'},
  TARGET_IMPRESSION_SHARE:{key:'cpcBidMicros',label:'Maximum CPC bid',placeholder:'2.50',scale:1e6,hint:'Account currency. Caps any single click under the position target.'},
  TARGET_CPA:{key:'targetCpaMicros',label:'Target CPA',placeholder:'25.00',scale:1e6,hint:'Account currency. Overrides the campaign target for this ad group only.'},
  TARGET_ROAS:{key:'targetRoas',label:'Target ROAS (%)',placeholder:'400',scale:0.01,hint:'400 means four back for every one spent. Overrides the campaign target for this ad group only.'},
  MAXIMIZE_CONVERSIONS:{key:'',hint:'This campaign maximizes conversions, so Google sets the bids and an ad group carries none.'},
  MAXIMIZE_CONVERSION_VALUE:{key:'',hint:'This campaign maximizes conversion value, so Google sets the bids and an ad group carries none.'}};
 function adGroupBid(m){const r=m.row||{};
  const strategy=String(r.biddingStrategyType||(state.data?.rows||[]).find(x=>String(x.id)===String(r.campaignId||''))?.biddingStrategyType||'');
  if(ADGROUP_BID[strategy])return ADGROUP_BID[strategy];
  return {key:'',hint:strategy?'September does not set bids under '+sentence(strategy)+', so this ad group is created without one.':'The campaign bidding strategy was not returned, so this ad group is created without a bid.'};}
 const CREATE_TITLES={'update-account':'Account settings','create-adgroup':'New ad group','add-keyword':'Add keyword','exclude-term':'Exclude search term','create-list':'New negative keyword list','add-negative':'Add negative keyword'};
 const CREATE_NOTES={'update-account':'These apply to every campaign in the account. A tracking template must carry {lpurl} or clicks never reach the landing page. Leave a box empty to clear that setting.','create-adgroup':'The ad group is created paused, so nothing serves until you enable it. It needs at least one ad before it can run.','add-keyword':'The keyword is created paused, so it cannot spend until you enable it.','exclude-term':'An excluded term stops matching in this ad group as soon as it is applied.','create-list':'An empty list changes nothing until you add negatives and attach it to a campaign.','add-negative':'This stops matching on every campaign the list is attached to as soon as it is applied.'};
 function matchField(v){return `<label>Match type<select name="matchType">${['EXACT','PHRASE','BROAD'].map(m=>`<option value="${m}" ${v===m?'selected':''}>${E(sentence(m))}</option>`).join('')}</select></label>`;}
 function toggleField(name,label,value,note){const on=value===true,off=value===false;
  return `<label>${E(label)}<select name="${E(name)}"><option value="keep">Leave as it is${on?' (on)':off?' (off)':' (not reported)'}</option><option value="on">Turn on</option><option value="off">Turn off</option></select>${note?`<small class="sw-count">${E(note)}</small>`:''}</label>`;}
 function accountForm(r){
  // Every box is prefilled with what Google returned for this account, so
  // the form shows the current state rather than an empty one that looks
  // like a clearing. The level line says where each value is read, and it
  // says "not reported" where Google reported nothing rather than claiming
  // the value belongs to this account by default.
  return `<p class="sw-muted">Read on this account. Conversion tracking: ${E(r.conversionLevel||'Not reported by Google')}.${r.manager?' This is a manager account.':''}</p>
  <p class="sw-muted">Customer match: ${E(r.customerMatch||'Not reported by Google')}</p>
  <label>Tracking template<input name="tracking" maxlength="2048" value="${E(r.tracking||'')}" placeholder="https://tracker.example/?url={lpurl}"><small class="sw-count">Must contain {lpurl}. Empty clears it.</small></label>
  <label>Final URL suffix<input name="suffix" maxlength="2048" value="${E(r.suffix||'')}" placeholder="utm_source=google&utm_medium=cpc"><small class="sw-count">Parameters only, no leading question mark. Empty clears it.</small></label>
  ${toggleField('autotag','Auto tagging',r.autotag,'Adds the click id to every landing page URL. Conversion imports depend on it.')}
  ${toggleField('callReporting','Call reporting',r.callReporting,'Google forwarding numbers on call assets and call extensions.')}
  ${toggleField('callConversionReporting','Call conversion reporting',r.callConversionReporting,'Counts calls of a qualifying length as conversions.')}`;}
 function createForm(m){const r=m.row||{};
  if(m.kind==='update-account')return accountForm(r);
  if(m.kind==='create-adgroup'){const b=adGroupBid(m);
   return `<label>Ad group name<input name="name" maxlength="255" required placeholder="Brand exact"></label>`+
     (b.key?`<label>${E(b.label)}, optional<input name="bid" inputmode="decimal" placeholder="${E(b.placeholder)}"><small class="sw-count">${E(b.hint)}</small></label>`
           :`<p class="sw-muted">${E(b.hint)}</p>`);}
  if(m.kind==='create-list')return `<label>List name<input name="name" maxlength="255" required placeholder="Brand negatives"></label>`;
  // Only a search term seeds the box: it is the one case where the row IS the
  // text you want. Seeding from a keyword row would offer a duplicate.
  const seed=m.entity==='searchterms'?String(r.term||''):'';
  return `<label>Keyword text<input name="text" maxlength="80" required value="${E(seed)}" data-count="kwtext"><small class="sw-count" data-count-for="kwtext">${String(seed).length} / 80</small></label>${matchField('EXACT')}`;}
 function createParent(m){const r=m.row||{};
  if(m.kind==='update-account')return {};
  if(m.kind==='create-adgroup')return {campaignId:String(state.view==='campaigns'?(r.id||''):(r.campaignId||state.scope.campaignId||''))};
  if(m.kind==='add-negative')return {listId:String(r.id||'')};
  if(m.kind==='create-list')return {};
  return {adGroupId:String(r.adGroupId||state.scope.adGroupId||'')};}
 function parentLine(m){const p=createParent(m);const k=Object.keys(p)[0];
  if(!k)return '';
  return `<p class="sw-muted">${k==='campaignId'?'Campaign':k==='listId'?'List':'Ad group'} ${E(p[k]||'not resolved')}</p>`;}
 function mutationPanel(){if(!mutation)return '';const r=mutation.row||{};const create=!!CREATE_TITLES[mutation.kind];return `<section class="sw-panel"><h2>${create?E(CREATE_TITLES[mutation.kind]):`${mutation.kind==='edit'?'Edit responsive search ad':mutation.kind==='REMOVED'?'Remove permanently':mutation.kind==='ENABLED'?'Enable':'Pause'}: ${E(r[vm().leadKey])}`}</h2><p>${create?E(CREATE_NOTES[mutation.kind]):mutation.kind==='REMOVED'?'Removal cannot be undone. Historical reporting remains.':'Review the change before applying it to Google Ads.'}</p>${create?parentLine(mutation):''}${mutation.error?`<p class="sw-change-error" role="alert" data-change-error tabindex="-1">${E(mutation.error)}</p>`:''}${mutation.approval?`<p>Local compilation passed. Google validation passed. Ready to apply the exact reviewed change.</p><pre>${E(JSON.stringify(mutation.plan,null,2))}</pre><button class="sw-btn" data-apply-change ${mutation.busy?'disabled':''}>Apply to Google Ads</button>`:`<form data-form="account-change">${create?createForm(mutation):mutation.kind==='edit'?`<label>Final URL<input name="finalUrl" value="${E(r.finalUrls?.[0]||'')}" required></label>${['headlines','descriptions'].map(key=>{const cap=key==='headlines'?30:90;return `<h3>${key==='headlines'?'Headlines':'Descriptions'} <small>${(r[key]||[]).length} of ${key==='headlines'?15:4} · ${cap} characters each</small></h3>${(r[key]||[]).map((a,i)=>`<label>${i+1}${a.pinnedField?` · <span class="sw-pin" title="Pinned by Google Ads">Pinned to ${E(pinLabel(a.pinnedField))}</span>`:''}<input name="${key}${i}" value="${E(a.text)}" maxlength="${cap}" data-count="${key}${i}" required><small class="sw-count" data-count-for="${key}${i}">${(a.text||'').length} / ${cap}</small></label>`).join('')}`;}).join('')}`:''}<button class="sw-btn" ${mutation.busy?'disabled':''}>Validate change</button></form>`}${button('Cancel','cancel-change')}</section>`;}
 root.addEventListener('click',async e=>{
  const b=e.target.closest('button');if(!b)return;
  if(b.dataset.action==='cancel-change'){mutation=null;state.panel='';render();return;}
  if(b.dataset.mutation){if(b.disabled)return;const rows=chosen();if(rows.length!==1){state.notice='Select exactly one row.';render();return;}const r=rows[0];if(r.status==='REMOVED'){state.notice='Removed items cannot be changed.';render();return;}if(b.dataset.mutation==='edit'&&r.type!=='RESPONSIVE_SEARCH_AD'){state.notice='Copy editing is available for responsive search ads.';render();return;}mutation={row:r,kind:b.dataset.mutation,entity:state.view};state.panel='mutation';render();}
  if(b.dataset.create){const rows=chosen();const m={kind:b.dataset.create,row:(b.dataset.create==='update-account'?(state.data?.rows||[])[0]:rows[0])||null,entity:state.view};const p=createParent(m),k=Object.keys(p)[0];
   if(k&&!p[k]){state.notice='Select the '+(k==='campaignId'?'campaign':k==='listId'?'list':'ad group')+' this belongs to first.';render();return;}
   mutation=m;state.panel='mutation';render();return;}
  if(b.hasAttribute('data-apply-change')&&mutation?.approval&&!mutation.busy){const current=mutation;current.busy=true;render();try{const result=await service.change({approval:current.approval});
 // Round 148 (review TR-148O-2): a read back says what it saw. "Confirmed"
 // only for Google's own receipt; a negative that was already there is said
 // as already there, in the server's words.
 if(result.status!=='APPLIED'&&!(result.status==='OBSERVED'&&result.confirmed))throw Error('No applied receipt was returned. Check account before retrying.');mutation=null;state.panel='';state.notice=result.basis==='read back'?(result.confirmed||'The account shows the change.'):'Google Ads confirmed the change.';await load();}
 catch(err){current.error=err.message;current.approval=null;current.busy=false;
 state.notice=outcomeNotice(err);render();alert_focus();}}
 });
 root.addEventListener('submit',async e=>{if(e.target.dataset.form!=='account-change'||!mutation||mutation.busy)return;e.preventDefault();const current=mutation,d=new FormData(e.target),r=current.row;let plan;try{plan=buildPlan(current,d,r);}catch(err){current.error=err.message;render();alert_focus();return;}current.busy=true;render();try{if(demo)throw Error('Offline preview. No changes are sent to Google.');const out=await service.change({plan});if(!out.compile?.ok)throw Error(out.compile?.error||'Compile failed.');if(!out.googleValidate?.ok)throw Error(out.googleValidate?.error||'Google validation failed.');if(!out.approval)throw Error('No approval receipt.');current.plan=plan;current.approval=out.approval;}catch(err){current.error=err.message;state.notice=err.unread?'The validation answer could not be read. Nothing was sent to Google Ads; prepare the change again.':'Change was not validated. Nothing was sent to Google Ads.';}finally{current.busy=false;render();alert_focus();}});
 function plain_number(v,label){let s=String(v||'').trim().replace(/[$%]/g,'');if(s.includes(',')){if(!/^\d{1,3}(,\d{3})+(\.\d+)?$/.test(s))throw Error('Use a dot for decimals, for example 2.50.');s=s.replace(/,/g,'');}if(!/^[0-9]+(\.[0-9]{1,6})?$/.test(s))throw Error('Enter '+label.toLowerCase()+' as a plain amount, for example 2.50.');return parseFloat(s);}
 function buildPlan(current,d,r){
  if(current.kind==='update-account'){
   const plan={action:'update-account'};
   const text=(k)=>{const v=String(d.get(k)??'').trim();return v;};
   // Only what the person actually changed is sent. An untouched box must
   // not travel as a rewrite of the same value, and a three way select is
   // what keeps "leave it alone" distinct from "turn it off".
   if(text('tracking')!==String(r.tracking||''))plan.trackingUrlTemplate=text('tracking');
   if(text('suffix')!==String(r.suffix||''))plan.finalUrlSuffix=text('suffix');
   for(const [field,key] of [['autotag','autoTagging'],['callReporting','callReporting'],['callConversionReporting','callConversionReporting']]){
    const choice=String(d.get(field)||'keep');
    if(choice!=='keep')plan[key]=choice==='on';}
   if(Object.keys(plan).length===1)throw Error('Change at least one setting before validating.');
   return plan;}
  if(CREATE_TITLES[current.kind]){
   const plan={action:current.kind,...createParent(current)};
   if(current.kind==='create-adgroup'){plan.name=String(d.get('name')||'').trim();
    const b=adGroupBid(current),raw=String(d.get('bid')||'').trim();
    if(b.key&&raw){const n=plain_number(raw,b.label);plan[b.key]=b.scale===0.01?Math.round(n)/100:Math.round(n*b.scale);}}
   else if(current.kind==='create-list'){plan.name=String(d.get('name')||'').trim();}
   else {plan.text=String(d.get('text')||'').trim();plan.matchType=String(d.get('matchType')||'EXACT');}
   return plan;}
  if(current.kind==='edit')return {action:'edit-ad',id:r.id,adGroupId:r.adGroupId,finalUrls:[d.get('finalUrl')],...Object.fromEntries(['headlines','descriptions'].map(k=>[k,r[k].map((a,i)=>({...a,text:d.get(k+i)}))]))};
  return {action:'set-status',entity:current.entity,id:r.id,adGroupId:r.adGroupId,status:current.kind};}
 function alert_focus(){const a=root.querySelector('[data-change-error]');if(!a)return;try{a.scrollIntoView({block:'center'});}catch(e){}try{a.focus({preventScroll:true});}catch(e){}}

 /* Round 83 (Jefe): "the campaign history should be ... the second to last tab
    in teh manage campaign tab next to negative lists."

    The panel is rendered on the server, because reading Google's change_event
    and change_status is two independent live reads and each one has to be able
    to be unavailable on its own with its cause. Reimplementing that here would
    have been a second place for those two failure states to be got wrong. */
 let historyHtml=null, historyError='', historyBusy=false;
 function historyPanel(){
   if(historyBusy)return '<div class="sw-empty" role="status">Reading the account\u2019s change history\u2026</div>';
   if(historyError)return `<div class="sw-error" role="alert"><h2>We couldn\u2019t read the change history.</h2><p>${E(historyError)}</p>${button('Try again','history-reload','sw-primary')}</div>`;
   if(historyHtml===null){loadHistory();return '<div class="sw-empty" role="status">Reading the account\u2019s change history\u2026</div>';}
   return `<div class="sw-history">${historyHtml}</div>`;
 }
 async function loadHistory(){
   if(historyBusy)return;
   historyBusy=true;historyError='';
   try{
     const res=await fetch(link('/manage/history'),{headers:{'Accept':'text/html'}});
     if(!res.ok)throw Error('The account did not answer ('+res.status+').');
     historyHtml=await res.text();
   }catch(e){historyError=e.message;historyHtml=null;}
   historyBusy=false;render();
 }
 function render(){if(negativeBusy)return;const active=root.contains(document.activeElement)?document.activeElement:null, focus=active?.dataset.input, start=active?.selectionStart;root.innerHTML=`${demo?'<div class="sw-demo">INTERACTIVE DESIGN PREVIEW <span>All brands, results and creative examples are illustrative. No ad account is connected.</span></div>':''}${headline()}${state.notice?`<div class="sw-notice" role="status">${E(state.notice)} ${button('×','notice-close')}</div>`:''}${focusCard()}${nav()}<section class="sw-workbench">${assetLevels()}${assetFilters()}${tools()}${manageControls()}${createControls()}${state.data?.note?`<p class="sw-muted">${E(state.data.note)}</p>`:''}${state.panel==='mutation'?mutationPanel():state.panel==='filters'?filterPanel():state.panel==='columns'?columnPanel():state.panel==='segments'?segmentPanel():state.panel==='scenario'?scenarioPanel():state.panel==='review'?reviewPanel():state.panel==='creative'?creativePanel():''}${state.view==='history'?historyPanel():state.busy?'<div class="sw-empty" role="status">Reading account data…</div>':state.error?`<div class="sw-error" role="alert"><h2>We couldn’t read this view.</h2><p>${E(state.error)}</p>${button('Try again','reload','sw-primary')}</div>`:table()}</section><div class="sw-bottom"><div><p class="sw-eyebrow">CLOSE THE LOOP</p><h2>Better creative starts with a better question.</h2><p>Bring the campaign evidence into your next brief, then measure the test.</p></div>${button('Build a creative test →','creative','sw-primary')}</div>${detail()}`;const negSlot=root.querySelector('[data-negative-editor]');if(negSlot)negSlot.replaceWith(negativeHost);if(focus){const x=root.querySelector(`[data-input="${focus}"]`);x?.focus();if(start!=null&&x?.setSelectionRange)try{x.setSelectionRange(start,start);}catch(e){}}}
 function focusCard(){return state.busy||state.error?'':focus();}
 let draggedColumn=null, savingOrder=false;
 async function moveColumn(from,to){
  if(savingOrder||from===to||from===vm().leadKey||to===vm().leadKey)return;
  const order=cols().slice(),a=order.indexOf(from),b=order.indexOf(to);if(a<0||b<0)return;
  order.splice(a,1);order.splice(b,0,from);state.cols=order;render();savingOrder=true;
  const view=state.view;
  try{const out=await service.columns({view,columns:order,ifVersion:state.meta.version});state.meta.version=out.version;state.meta.saved??={};state.meta.saved[view]=order;state.notice='Column order saved.';}
  catch(err){state.notice=err.unread?err.message:'Order changed here but was not saved: '+err.message;}
  finally{savingOrder=false;render();}
 }
 root.addEventListener('dragstart',e=>{const el=e.target.closest('[data-order-key]');if(!el||savingOrder||el.dataset.orderKey===vm().leadKey){e.preventDefault();return;}draggedColumn=el.dataset.orderKey;e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',draggedColumn);});
 root.addEventListener('dragover',e=>{const el=e.target.closest('[data-order-key]');if(draggedColumn&&el&&el.dataset.orderKey!==vm().leadKey){e.preventDefault();e.dataTransfer.dropEffect='move';}});
 root.addEventListener('drop',e=>{const el=e.target.closest('[data-order-key]');if(!el||!draggedColumn)return;e.preventDefault();const from=draggedColumn;draggedColumn=null;moveColumn(from,el.dataset.orderKey);});
 root.addEventListener('dragend',()=>{draggedColumn=null;});
 root.addEventListener('keydown',e=>{const el=e.target.closest('[data-order-key]');if(!el||!e.altKey||!['ArrowUp','ArrowDown','ArrowLeft','ArrowRight'].includes(e.key))return;e.preventDefault();const a=cols(),i=a.indexOf(el.dataset.orderKey),to=a[i+(['ArrowUp','ArrowLeft'].includes(e.key)?-1:1)];if(to)moveColumn(el.dataset.orderKey,to);});
 root.addEventListener('input',e=>{const k=e.target.dataset.input;if(!k)return;state[k]=['delta','efficiency'].includes(k)?Number(e.target.value):e.target.value;if(k!=='brief')render();});
 root.addEventListener('change',e=>{const k=e.target.dataset.change;if(k){state[k]=e.target.value;
  // Evidence belongs to a period. Changing the range makes what is on screen
  // about a different one, so it is dropped rather than left to look current.
  if(k==='range'||k==='segment')reach={key:'',state:'idle',data:null,error:''};
  if(k==='range'||k==='segment'||k==='status')load();else render();return;}if(e.target.dataset.select){const id=e.target.dataset.select;state.selected.has(id)?state.selected.delete(id):state.selected.add(id);render();return;}if(e.target.dataset.column){const key=e.target.dataset.column;state.cols=e.target.checked?[...new Set([...cols(),key])]:cols().filter(c=>c!==key);load();}});
 root.addEventListener('submit',async e=>{e.preventDefault();const f=e.target.dataset.form,d=new FormData(e.target);if(f==='filter'){const field=d.get('field'),op=d.get('op'),value=d.get('value');if(['gt','gte','eq','lt','lte'].includes(op)&&(!value.trim()||!Number.isFinite(Number(value)))){state.notice='Enter a number for this condition.';render();return;}state.rules.push({field,op,value});await load();}if(f==='preset'){const name=d.get('name').trim();if(!name)return;try{const out=await service.columns({view:state.view,columns:cols(),saveAs:name,ifVersion:state.meta.version});state.meta.version=out.version;state.meta.sets??={};state.meta.sets[state.view]=out.sets;state.notice='Column set saved.';}catch(err){state.notice=err.unread?err.message:'Not saved: '+err.message;}render();}});
 root.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;if(b.dataset.view){const v=b.dataset.view,scope={};if(['adgroups','ads','assetgroups','keywords','searchterms','audience'].includes(v)&&state.scope.campaignId)scope.campaignId=state.scope.campaignId;if(['ads','keywords','searchterms','audience'].includes(v)&&state.scope.adGroupId)scope.adGroupId=state.scope.adGroupId;return navigate(v,scope,Object.keys(scope).length?state.trail:[]);}if(b.dataset.chip){const k=b.dataset.chip,held=state.chips||[];state.chips=held.includes(k)?held.filter(x=>x!==k):[...held,k];return load();}
  if(b.dataset.action==='history-reload'){historyHtml=null;historyError='';return loadHistory();}
  if(b.dataset.action==='chips-clear'){state.chips=[];return load();}
  if(b.dataset.sort){state.dir=state.sort===b.dataset.sort?-state.dir:1;state.sort=b.dataset.sort;render();return;}if(b.dataset.rowDrill!=null){const r=visible()[Number(b.dataset.rowDrill)];if(['campaigns','adgroups','keywords'].includes(state.view))return drillRow(r);state.detail=r;render();return;}if(b.dataset.detail!=null){state.detail=visible()[Number(b.dataset.detail)];render();loadReach(state.detail);return;}if(b.dataset.preset!=null){state.cols=state.meta.sets[state.view][Number(b.dataset.preset)].columns;return load();}if(b.dataset.removeRule!=null){state.rules.splice(Number(b.dataset.removeRule),1);render();return;}if(b.dataset.drop){state.cols=cols().filter(k=>k!==b.dataset.drop);return load();}if(b.dataset.move){const a=cols().slice(),i=a.indexOf(b.dataset.move);if(i>0)[a[i],a[i-1]]=[a[i-1],a[i]];state.cols=a;return load();}if(b.dataset.brief!=null){state.brief=['Hypothesis: a clear first-three-second demonstration will improve qualified response.\nScene 1: Show the problem.\nScene 2: Demonstrate the product.\nScene 3: Show the offer and next step.','Hypothesis: verifiable proof addresses a specific objection.\nAdd the approved evidence before production.','Hypothesis: a clearer offer improves landing-page continuity.\nKeep the offer and destination consistent.'][Number(b.dataset.brief)];state.panel='review';render();return;}
 const a=b.dataset.action;if(!a)return;if(a==='negative-selected'){return window.SeptemberNegativeActions.open(negativeHost,chosen().map(r=>({source:String(r.rowKey||r.id||r.term),term:r.term,adGroupId:r.adGroupId||'',campaignId:r.campaignId||'',conversions:r.conversions,verdict:(Number(r.conversions)>0?'Keep':'')})),{slug:ctx.slug,csrf:ctx.csrf,onLock:on=>{negativeBusy=on;},onClose:()=>{negativeHost.replaceChildren();}});}if(['filters','columns','segments','scenario','review','creative'].includes(a)){state.panel=state.panel===a?'':a;render();return;}if(a==='reload')return load();if(a==='close')state.panel='';if(a==='notice-close')state.notice='';if(a==='dismiss-detail')state.detail=null;if(a==='up')return navigate('campaigns');if(a==='campaign-scope')return navigate(state.view==='assetgroups'?'assetgroups':'adgroups',{campaignId:state.scope.campaignId},state.trail.slice(0,1));if(a==='adgroup-scope')return navigate('keywords',{campaignId:state.scope.campaignId,adGroupId:state.scope.adGroupId},state.trail.slice(0,2));if(a==='reset'){state.rules=[];state.query='';}if(a==='waste'){if(!available().some(c=>c.key==='cost')||!available().some(c=>c.key==='conversions')){state.notice='This view does not offer spend and conversion metrics.';}else{state.rules=[{field:'cost',op:'gt',value:0},{field:'conversions',op:'eq',value:0}];state.ruleMode='all';return load();}}
 if(a==='investigate'){state.detail=visible().find(r=>r.cost>0&&r.conversions===0)||visible()[0];if(state.detail)loadReach(state.detail);}
 if(a==='drill'&&state.detail)return drillRow(state.detail);
 if(a==='note'&&state.detail){state.selected.add(String(state.detail.rowKey||state.detail.id));state.detail=null;state.panel='review';}
 if(a==='export')download('september-'+state.view+'.csv',C.csv(visible(),headers()),'text/csv');
 if(a==='download-note')download('september-investigation.json',JSON.stringify({kind:'investigation_not_account_change',demo,account:ctx.accountLabel,view:state.view,dateRange:state.data?.dateRange||state.range,window:state.data?.window||null,readAt:state.readAt,scope:state.scope,filters:state.rules,columns:headers(),note:state.brief,rows:visible().filter(r=>state.selected.has(String(r.rowKey||r.id)))},null,2),'application/json');render();});
 root.addEventListener('input',e=>{const f=e.target.dataset&&e.target.dataset.count;if(!f)return;const out=root.querySelector('[data-count-for="'+f+'"]');if(!out)return;const cap=e.target.getAttribute('maxlength');out.textContent=e.target.value.length+' / '+cap;out.classList.toggle('sw-count-full',String(e.target.value.length)===String(cap));});
 root.addEventListener('keydown',e=>{if(e.key==='Escape'){state.detail=null;state.panel='';render();}});
 if(DC())DC().bind(root,setRange);
 service.meta().then(m=>{if(!m?.views?.[state.view])throw Error('Account metadata is unavailable.');state.meta=m;return load();}).catch(e=>{state.busy=false;state.error=e.message;render();});render();return {reload:load};
}
function boot(){const r=document.getElementById('manage-root'),d=document.getElementById('manage-data');if(!r||!d)return;try{mount(r,JSON.parse(d.textContent));}catch(e){r.textContent='Workspace unavailable: '+e.message;}}
g.SeptemberPerformanceWorkspace={mount};if(!g.SEPTEMBER_WORKSPACE_PREVIEW){document.addEventListener('DOMContentLoaded',boot);document.addEventListener('turbo:load',boot);document.addEventListener('turbo:render',boot);boot();}
})(window);
