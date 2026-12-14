/* Round 401 (Meta round E): Create campaign for Meta. Owners and admins only.
   Nothing is sent until the person checks the plan with Meta, ticks the
   approval and presses Create; everything is created paused. No automatic
   writes, no document reloads, no outside scripts. */
(function(){'use strict';
if(window.__SeptemberMetaCreateV1)return;window.__SeptemberMetaCreateV1=true;
const SPECIAL=[['HOUSING','Housing'],['EMPLOYMENT','Employment'],['CREDIT','Credit'],['FINANCIAL_PRODUCTS_SERVICES','Financial products'],['ISSUES_ELECTIONS_POLITICS','Social issues, elections or politics']];
const MAX_ADS=6;
function boot(){const root=document.getElementById('meta-create');if(!root||root.dataset.ready)return;root.dataset.ready='1';
let cfg={};try{cfg=JSON.parse(root.dataset.config||'{}')}catch(e){cfg={}}
const base='/c/'+encodeURIComponent(cfg.slug||'')+'/meta/create';
let ctx=null,planId='',busy=false,locked=false,ver=0,touched=false;
const el=(t,c,x)=>{const n=document.createElement(t);if(c)n.className=c;if(x!=null)n.textContent=x;return n};
const $=s=>root.querySelector(s);
async function call(path,args,post){const r=await fetch(base+(path?'/'+path:''),{method:post?'POST':'GET',credentials:'same-origin',headers:post?{'Content-Type':'application/json','X-CSRF-Token':cfg.csrf||''}:{},body:post?JSON.stringify(args):undefined});let d={};try{d=await r.json()}catch(e){d={error:'The answer could not be read. Nothing more was sent.'}}d.httpStatus=r.status;return d}
function note(box,text,kind){box.replaceChildren();if(!text)return;const n=el('div','mc-note'+(kind?' '+kind:''),text);n.setAttribute('role',kind==='bad'?'alert':'status');box.append(n)}
root.innerHTML=`<small class="mc-kicker">META ADS / CREATE CAMPAIGN</small><h1>Create campaign</h1>
<p class="mc-muted" id="mc-sub"></p><div id="mc-ctx"><div class="mc-note">Reading what this sign in may do on the ad account.</div></div>
<form id="mc-form" novalidate hidden>
<section class="mc-sec"><h2>Campaign</h2><div class="mc-grid">
<label>Campaign name<input type="text" id="mc-name" maxlength="180" autocomplete="off"></label>
<label>Objective<select id="mc-objective"><option value="traffic">Traffic</option></select></label></div>
<p class="mc-muted" style="margin:12px 0 6px">Are the ads about any of these? Meta requires an answer.</p>
<div class="mc-checks" id="mc-special"><label class="mc-check"><input type="checkbox" id="mc-none" checked> None of these</label></div></section>
<section class="mc-sec"><h2>Budget and bidding</h2><div class="mc-grid">
<label><span>Daily budget <span id="mc-cur"></span></span><input type="number" id="mc-budget" min="0" step="0.01" inputmode="decimal"></label>
<label>Bid strategy<select id="mc-strategy"><option value="highest_volume">Highest volume</option><option value="cost_cap">Cost per result goal</option><option value="bid_cap">Bid cap</option></select></label>
<label id="mc-bid-box" hidden><span>Bid or goal</span><input type="number" id="mc-bid" min="0" step="0.01" inputmode="decimal"></label></div>
<p class="mc-muted" id="mc-min"></p></section>
<section class="mc-sec"><h2>Audience</h2><div class="mc-grid">
<label>Countries<input type="text" id="mc-countries" value="US" placeholder="US, CA" autocomplete="off"></label>
<label>Youngest age<input type="number" id="mc-age-min" value="18" min="18" max="65"></label>
<label>Oldest age<input type="number" id="mc-age-max" value="65" min="18" max="65"></label></div>
<label class="mc-check" style="margin-top:10px"><input type="checkbox" id="mc-adv" checked> Advantage audience on</label></section>
<section class="mc-sec"><h2>Ads from existing posts</h2>
<label style="margin-bottom:12px">Facebook page id<input type="text" id="mc-page" inputmode="numeric" autocomplete="off"></label>
<div id="mc-ads"></div><button type="button" class="mc-btn" id="mc-add">Add an ad</button></section>
<div class="mc-row"><button type="submit" class="mc-btn primary" id="mc-check">Check with Meta</button><span class="mc-muted">Nothing is created by checking.</span></div>
</form>
<section class="mc-sec" id="mc-plan" hidden aria-live="polite"><h2>Checked plan</h2><ul class="mc-lines" id="mc-lines"></ul>
<label class="mc-check"><input type="checkbox" id="mc-approve"> I approve creating this exact campaign as paused</label>
<div class="mc-row" style="margin-top:12px"><button type="button" class="mc-btn primary" id="mc-send" disabled>Create paused campaign</button><button type="button" class="mc-btn" id="mc-settle" hidden>Settle the lost answer</button><button type="button" class="mc-btn" id="mc-new" hidden>Start a new campaign</button></div>
<div id="mc-send-note"></div></section><div id="mc-msg" aria-live="polite"></div>`;
$('#mc-sub').textContent=(cfg.name||'')+(cfg.account?' · ad account '+String(cfg.account).replace(/^act_/,''):'');
SPECIAL.forEach(([v,t])=>{const l=el('label','mc-check');const i=el('input');i.type='checkbox';i.value=v;i.className='mc-sp';l.append(i,document.createTextNode(' '+t));$('#mc-special').append(l)});
root.querySelectorAll('.mc-sp').forEach(i=>i.onchange=()=>{if(i.checked)$('#mc-none').checked=false;stale()});
$('#mc-none').onchange=()=>{if($('#mc-none').checked)root.querySelectorAll('.mc-sp').forEach(i=>i.checked=false);stale()};
function adRow(){const box=$('#mc-ads');if(box.children.length>=MAX_ADS)return;const r=el('div','mc-ad');const n=box.children.length+1;
 r.innerHTML=`<label>Ad name<input type="text" class="mc-ad-name" maxlength="180" autocomplete="off"></label><label>Post id<input type="text" class="mc-ad-post" placeholder="The post number" autocomplete="off"></label>`;
 r.querySelector('.mc-ad-name').value='Ad '+n;const x=el('button','mc-btn','Remove');x.type='button';x.onclick=()=>{r.remove();addState();stale()};r.append(x);box.append(r);addState()}
function addState(){const k=$('#mc-ads').children.length;$('#mc-add').disabled=k>=MAX_ADS;root.querySelectorAll('.mc-ad .mc-btn').forEach(b=>b.disabled=k<=1)}
$('#mc-add').onclick=()=>{adRow();stale()};adRow();
$('#mc-strategy').onchange=()=>{$('#mc-bid-box').hidden=$('#mc-strategy').value==='highest_volume';stale()};
$('#mc-form').addEventListener('input',()=>{ver++;stale()});
function stale(){if(locked||!planId)return;planId='';$('#mc-plan').hidden=true;note($('#mc-msg'),'The form changed, so check it with Meta again.','warn')}
function minor(v,label){const d=ctx&&Number.isInteger(ctx.decimals)?ctx.decimals:2;const s=String(v||'').trim();if(!/^\d+(\.\d+)?$/.test(s))throw Error(label+' must be a number.');const [w,f='']=s.split('.');if(f.length>d)throw Error(label+' has more decimals than the currency allows.');return String(BigInt(w+f.padEnd(d,'0')))}
function ask(){const page=$('#mc-page').value.trim();const special=[...root.querySelectorAll('.mc-sp:checked')].map(i=>i.value);
 if(!$('#mc-none').checked&&!special.length)throw Error('Say whether the ads are about any of the listed topics, or choose none of these.');
 const out={name:$('#mc-name').value.trim(),objective:$('#mc-objective').value,special_ad_categories:special,daily_budget:minor($('#mc-budget').value,'The daily budget'),bid_strategy:$('#mc-strategy').value,
  targeting:{countries:$('#mc-countries').value.split(/[\s,]+/).filter(Boolean).map(c=>c.toUpperCase()),age_min:Number($('#mc-age-min').value),age_max:Number($('#mc-age-max').value),advantage_audience:$('#mc-adv').checked},page_id:page,ads:[]};
 if(out.bid_strategy!=='highest_volume')out.bid_amount=minor($('#mc-bid').value,'The bid');
 $('#mc-ads').querySelectorAll('.mc-ad').forEach(r=>{let p=r.querySelector('.mc-ad-post').value.trim();if(/^\d+$/.test(p)&&page)p=page+'_'+p;out.ads.push({name:r.querySelector('.mc-ad-name').value.trim(),post_id:p})});
 return out}
$('#mc-form').onsubmit=async e=>{e.preventDefault();if(busy)return;let a;try{a=ask()}catch(err){note($('#mc-msg'),err.message,'bad');return}
 busy=true;$('#mc-check').disabled=true;note($('#mc-msg'),'Checking with Meta. Nothing is created.');const asked=ver;
 try{const d=await call('prepare',a,true);if(asked!==ver){note($('#mc-msg'),'The form changed while Meta was checking it, so check it again.','warn');return}if(d.httpStatus!==200||!d.planId){note($('#mc-msg'),d.error||'Meta did not confirm the plan. Nothing was created.','bad');return}
  planId=d.planId;const ul=$('#mc-lines');ul.replaceChildren(...(d.preview||[]).map(t=>el('li','',t)));$('#mc-approve').checked=false;$('#mc-plan').hidden=false;$('#mc-settle').hidden=true;
  note($('#mc-send-note'),d.sendOn?'':'Sending is switched off for this client, so this plan can only be checked here.',d.sendOn?'':'warn');ctx&&(ctx.sendOn=!!d.sendOn);gate();note($('#mc-msg'),d.note||'',d.sendOn?'good':'warn')}
 catch(err){note($('#mc-msg'),'Meta could not be reached. Nothing was created. Try again.','bad')}
 finally{busy=false;$('#mc-check').disabled=false}};
function gate(){$('#mc-send').disabled=busy||!planId||!(ctx&&ctx.sendOn)||!$('#mc-approve').checked}
$('#mc-approve').onchange=gate;
// Review R401-B1, B2: once Create is pressed the form is locked until the
// plan's outcome is final, so a lost answer can never be dropped by an edit.
function lock(on){locked=on;root.querySelectorAll('#mc-form input,#mc-form select,#mc-form button').forEach(x=>x.disabled=on);if(!on)addState()}
const FINAL=['complete','stopped','needs_person'],OPEN=['needs_reconciliation','sending','settling','taken'];
function result(d,fromSend){const lines=d.message||d.error||'';const open=OPEN.includes(d.state);
 const kind=d.state==='complete'||d.state==='settled'?'good':(open||d.state==='needs_person'?'warn':'bad');note($('#mc-send-note'),lines,kind);
 $('#mc-settle').hidden=!open;$('#mc-approve').checked=false;
 const final=FINAL.includes(d.state);if(open||final||d.state==='settled'||(d.log&&Object.keys(d.log).length))touched=true;
 // a plan that ever reached Meta never unlocks except through Start a new campaign
 const before=!touched&&!open&&!final&&d.state!=='settled'&&(d.state==='validated'||(fromSend&&!(d.log&&Object.keys(d.log).length)));
 if(before)lock(false);$('#mc-new').hidden=!final;
 $('#mc-send').textContent=d.state==='settled'?'Send the rest':'Create paused campaign';gate()}
$('#mc-new').onclick=()=>{planId='';touched=false;$('#mc-plan').hidden=true;$('#mc-new').hidden=true;note($('#mc-send-note'),'');note($('#mc-msg'),'');lock(false)};
$('#mc-send').onclick=async()=>{if(busy||!planId)return;busy=true;lock(true);gate();note($('#mc-msg'),'');note($('#mc-send-note'),'Creating in Meta, paused. Do not close this page.');
 try{const d=await call('send',{planId,confirm:true},true);result(d,true)}catch(err){note($('#mc-send-note'),'The answer was lost. Meta may have made part of it. Wait a few minutes, then settle.','warn');$('#mc-settle').hidden=false}
 finally{busy=false;gate()}};
$('#mc-settle').onclick=async()=>{if(busy||!planId)return;busy=true;$('#mc-settle').disabled=true;note($('#mc-send-note'),'Reading the account to see what Meta made. Nothing is sent.');
 try{const d=await call('settle',{planId},true);result(d,false)}catch(err){note($('#mc-send-note'),'The account could not be read. Try settling again.','warn')}
 finally{busy=false;$('#mc-settle').disabled=false;gate()}};
(async()=>{try{const d=await call('context');ctx=d;const box=$('#mc-ctx');
 if(d.httpStatus!==200){note(box,d.error||'The ad account could not be read.','bad');return}
 if(d.permission){note(box,d.permission,'bad');return}
 const bits=[];if(d.testClient)bits.push('This is the Meta test account: the campaign name must start with TEST and a space, then the name, like TEST spring sale.');
 bits.push(d.sendOn?'Creating is switched on for this client. Everything is created paused.':'Creating is switched off for this client: you can check a plan with Meta, and nothing is created.');
 note(box,bits.join(' '),d.sendOn?'good':'warn');
 $('#mc-cur').textContent=d.currency?'('+d.currency+')':'';
 if(d.min_daily_budget)$('#mc-min').textContent='Meta asks for at least '+(Number(d.min_daily_budget)/Math.pow(10,d.decimals||0)).toFixed(d.decimals||0)+' '+(d.currency||'')+' a day on this account.';
 if(d.testClient&&!$('#mc-name').value)$('#mc-name').value='TEST ';
 $('#mc-form').hidden=false}catch(err){note($('#mc-ctx'),'The ad account could not be read. Refresh in a minute.','bad')}})();
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot);else boot();
document.addEventListener('turbo:load',boot);
document.addEventListener('turbo:before-cache',()=>{const r=document.getElementById('meta-create');if(r)delete r.dataset.ready});
})();
