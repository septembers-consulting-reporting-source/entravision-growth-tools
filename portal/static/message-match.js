/* Scoped reviews and portable page briefs. Never publishes ads or pages. */
(function () {
  'use strict';
  window.SeptemberAssetReview={merge:function(before,current,changes){
    const canonical=x=>['headlines','descriptions'].map(k=>(x[k]||[]).map(a=>[a.text,a.pinnedField||'']));
    if(JSON.stringify(canonical(before))!==JSON.stringify(canonical(current)))throw Error('The ad copy or pins changed after analysis. Re-run the review before applying these suggestions.');
    const out=JSON.parse(JSON.stringify(current)),seen=new Set();
    for(const change of changes){const m=/^([HD])([1-9][0-9]*)$/.exec(change.id);if(!m||seen.has(change.id))throw Error('Invalid or duplicate asset slot.');seen.add(change.id);const field=m[1]==='H'?'headlines':'descriptions',index=Number(m[2])-1;
      if(!out[field]?.[index])throw Error('The selected asset is no longer present.');
      const text=change.text;if(typeof text!=='string'||!text.trim()||/[\r\n]/.test(text))throw Error('Provide a nonempty single-line replacement.');
      const units=[...text].reduce((n,c)=>n+(c.length===2||/[\p{Script=Han}\p{Script=Hangul}\p{Script=Hiragana}\p{Script=Katakana}\uFF01-\uFF60\uFFE0-\uFFE6]/u.test(c)?2:1),0);
      if(units>(field==='headlines'?30:90))throw Error(change.id+' exceeds its character limit. Google validation is still required.');
      out[field][index].text=text;
    }return out;
  }};
  function boot() {
    const root=document.getElementById('message-lab'), cfg=document.getElementById('opt-config');
    if(!root||!cfg||root.dataset.booted) return;
    root.dataset.booted='1';
    const $=id=>root.querySelector('#ml-'+id), rows=[], selected=new Set(), reviews=new Map(), failures=new Map(), edits=new Map();
    let active='', tab=location.hash==='#assets'?'assets':'findings', busy=false, stop=false, epoch=0, nextInventory='', inventoryPage=0;
    const source={start:cfg.dataset.windowStart,end:cfg.dataset.windowEnd};
    function el(tag,cls,text){const n=document.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;}
    function button(text,action,cls='button'){const n=el('button',cls,text);n.type='button';n.onclick=action;return n;}
    function note(text){$('status-line').textContent=text;}
    function key(r){return r.adGroupId+':'+r.adId;}
    function fmt(n){return typeof n==='number'?n.toLocaleString(undefined,{maximumFractionDigits:2}):'Not reported';}
    async function post(path,body){const res=await fetch('/c/'+cfg.dataset.slug+'/optimize/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':cfg.dataset.csrf},body:JSON.stringify({...body,...(source.start&&source.end?{window:source}:{})})});/* Round 922: an answer that is not JSON shows a plain sentence, never the browser's parse error. */const d=await res.json().catch(()=>undefined);if(d===undefined)throw Error('The answer could not be read. Reload the page to check before you try again.');if(!res.ok)throw Error(d.error||'The review could not complete.');return d;}
    function option(select,value,text){const n=el('option','',text);n.value=value;select.append(n);}
    function visible(){return rows.filter(r=>(!$('campaign').value||r.campaignId===$('campaign').value)&&(!$('group').value||r.adGroupId===$('group').value)&&(!$('status').value||r.status===$('status').value)&&(!($('search').value.trim())||(r.name+' '+r.finalUrl).toLowerCase().includes($('search').value.trim().toLowerCase())));}
    function counts(){const shown=new Set(visible().map(key));const hidden=[...selected].filter(k=>!shown.has(k)).length;$('count').textContent=selected.size+' selected'+(hidden?' · '+hidden+' outside this filter':'');$('run').disabled=busy||!selected.size;$('clear').disabled=busy;$('all').disabled=busy;}

    // Synchronous repaint preserves viewport and keyboard focus, without a delayed
    // scroll callback that could fight the user's next gesture.
    function paintStable(id,paint){
      const box=$(id), x=window.scrollX,y=window.scrollY,focus=document.activeElement;
      const focusId=box.contains(focus)?focus.id:'', label=box.contains(focus)?focus.getAttribute('aria-label'):null;
      if(id==='results')box.style.minHeight=box.offsetHeight+'px';
      try{return paint();}finally{
        const next=focusId?document.getElementById(focusId):label?Array.from(box.querySelectorAll('[aria-label]')).find(n=>n.getAttribute('aria-label')===label):null;
        if(next)next.focus({preventScroll:true});
        if(window.scrollX!==x||window.scrollY!==y)window.scrollTo({left:x,top:y,behavior:'instant'});
      }
    }
    function inventory(){return paintStable('inventory',paintInventory);}
    function paintInventory(){
      const box=$('inventory');box.replaceChildren();const table=el('table','ml-table');const head=el('thead');const tr=el('tr');['Select','Ad / ad group','Campaign','Destination','Status'].forEach(x=>tr.append(el('th','',x)));head.append(tr);table.append(head);const body=el('tbody');
      const filtered=visible();inventoryPage=Math.min(inventoryPage,Math.max(0,Math.ceil(filtered.length/100)-1));
      filtered.slice(inventoryPage*100,(inventoryPage+1)*100).forEach(r=>{const row=el('tr'),cell=el('td'),check=el('input');check.type='checkbox';check.checked=selected.has(key(r));check.disabled=busy;check.setAttribute('aria-label','Select '+r.name);check.onchange=()=>{if(check.checked&&selected.size>=5000){check.checked=false;note('Choose up to 5,000 ads per durable batch. Nothing was silently excluded.');return;}check.checked?selected.add(key(r)):selected.delete(key(r));counts();results();};cell.append(check);row.append(cell);const name=el('td');name.append(el('strong','',r.name),el('small','',r.adGroup));row.append(name,el('td','',r.campaign),el('td','ml-url',r.finalUrl||'No single destination'),el('td','',r.status));body.append(row);});
      table.append(body);box.append(table);
      if(filtered.length>100){const pager=el('div','ml-actions');pager.append(button('Previous rows',()=>{inventoryPage=Math.max(0,inventoryPage-1);inventory();}),el('span','','Rows '+(inventoryPage*100+1)+'–'+Math.min((inventoryPage+1)*100,filtered.length)+' of '+filtered.length),button('Next rows',()=>{inventoryPage=Math.min(Math.ceil(filtered.length/100)-1,inventoryPage+1);inventory();}));box.append(pager);}if(!visible().length)box.append(el('p','','No ads match these filters.'));
      counts();bulk();
    }
    async function load(){
      const previousCampaign=$('campaign').value;$('load').disabled=true;note('Loading current responsive search ads and saved reviews…');
      try{const d=await post('delivery/inventory',{});const previousRows=new Map(rows.map(r=>[key(r),r]));rows.length=0;$('campaign').replaceChildren();option($('campaign'),'','All campaigns');
        rows.push(...d.items);
        const returned=new Set(rows.map(key));
        [...selected].forEach(id=>{if(!returned.has(id)){if(reviews.has(id)&&previousRows.has(id))rows.push({...previousRows.get(id),status:'SAVED'});else selected.delete(id);}});
        nextInventory=d.next||'';const campaigns=new Map(rows.map(r=>[r.campaignId,r.campaign]));campaigns.forEach((name,id)=>option($('campaign'),id,name));$('more').hidden=!nextInventory;
        $('campaign').value=previousCampaign;groups();inventory();
        note(rows.length+' ads loaded. '+(nextInventory?'More inventory pages are available. All means the loaded inventory. ':'')+'Choose all visible ads or specific ads. A page change may affect other ads sharing the destination.');
        note(rows.length+' ads loaded. '+(nextInventory?'More inventory pages are available. ':'')+'Open saved work to resume a draft. Existing review edits stay in place when inventory refreshes.');
        results();return true;
      }catch(e){note(e.message);return false;}finally{$('load').disabled=false;}
    }
    function groups(){const remembered=$('group').value;$('group').replaceChildren();option($('group'),'','All ad groups');const seen=new Set();rows.filter(r=>!$('campaign').value||r.campaignId===$('campaign').value).forEach(r=>{if(!seen.has(r.adGroupId)){option($('group'),r.adGroupId,r.adGroup);seen.add(r.adGroupId);}});if(seen.has(remembered))$('group').value=remembered;}
    $('load').onclick=load;
    // Audit links select an ad group; Brain links select one exact ad.
    // Resolve both against returned inventory. An incomplete/conflicting link
    // selects nothing and never queues a review or widens to the whole group.
    (function(){const p=new URLSearchParams(location.search),c=p.get('mm_campaign')||'',g=p.get('mm_group')||'';
      const group=p.get('adGroupId')||'',ad=p.get('adId')||'';
      const single=p.has('adGroupId')||p.has('adId');
      if(!c&&!g&&!single)return;
      if((single&&(!group||!ad||(g&&g!==group)))||(!single&&!g)){
        note('This review link is incomplete or has conflicting ad groups. Nothing was selected.');return;
      }
      load().then(loaded=>{
        if(!loaded)return; // Preserve the read error, including a retryable outage.
        const wantedGroup=single?group:g;
        const hasC=!c||[...$('campaign').options].some(o=>o.value===c);
        if(c&&hasC){$('campaign').value=c;groups();}
        const hasG=[...$('group').options].some(o=>o.value===wantedGroup);
        if(hasG)$('group').value=wantedGroup;
        const vis=(hasC&&hasG)?visible():[];
        const matches=single?vis.filter(r=>r.adGroupId===group&&r.adId===ad):vis;
        if(matches.length&&matches.length<=5000)matches.forEach(r=>selected.add(key(r)));
        inventory();results();counts();
        note(matches.length&&matches.length<=5000?matches.length+(matches.length===1?' linked ad is':' linked ads are')+' selected. Queue the review when you are ready.':'The linked ad or ad group could not be selected from the loaded inventory. Nothing was selected. Check the link or load more ads.');
        // No scrollIntoView here: a delayed inventory response must not move
        // a person who has already scrolled. The URL fragment handles arrival.
      });
    })();
    $('saved').hidden=true; // Team collaboration is deferred for this release.

    $('more').onclick=async()=>{try{const d=await post('delivery/inventory',{next:nextInventory});const seen=new Set(rows.map(key));d.items.forEach(r=>{if(!seen.has(key(r)))rows.push(r);});nextInventory=d.next||'';$('more').hidden=!nextInventory;const current=$('campaign').value;$('campaign').replaceChildren();option($('campaign'),'','All campaigns');new Map(rows.map(r=>[r.campaignId,r.campaign])).forEach((name,id)=>option($('campaign'),id,name));$('campaign').value=current;groups();inventory();note(rows.length+' ads loaded across fetched pages.');}catch(e){note(e.message);}};
    document.addEventListener('delivery:open-review',e=>{const h=e.detail,r=h.result.ad;if(h.source&&(h.source.start!==source.start||h.source.end!==source.end)){h.stale=true;h.staleReasons=[...(h.staleReasons||[]),'This saved review uses a different date window.'];}let row=rows.find(x=>key(x)===key(r));if(!row){row={...r,campaignId:r.campaignId||'',status:'SAVED'};rows.push(row);}reviews.set(key(row),h);bulk();selected.add(key(row));active=key(row);results();});
    document.addEventListener('delivery:reviews-ready',load);

    $('campaign').onchange=()=>{groups();inventory();results();};['group','status','search'].forEach(id=>$(id).addEventListener(id==='search'?'input':'change',()=>{inventory();results();}));
    $('all').onclick=()=>{const wanted=new Set([...selected,...visible().map(key)]);if(wanted.size>5000){note('This would select '+wanted.size+' ads. Filter to 5,000 or fewer, or select individual ads.');return;}wanted.forEach(k=>selected.add(k));inventory();results();};
    $('clear').onclick=()=>{selected.clear();inventory();results();};
    $('stop').onclick=()=>{stop=true;note('Stopping after the current ad finishes. Completed reviews remain available.');};
    $('run').onclick=async()=>{
      busy=true;inventory();
      try{const items=rows.filter(r=>selected.has(key(r))).map(r=>({adGroupId:r.adGroupId,adId:r.adId}));
        const storageKey='september-message-submit:'+cfg.dataset.slug,signature=JSON.stringify({source,items});
        let pending;try{pending=JSON.parse(sessionStorage.getItem(storageKey));}catch(e){}
        if(!pending||pending.signature!==signature)pending={signature,id:crypto.randomUUID()};
        sessionStorage.setItem(storageKey,JSON.stringify(pending));
        const data=await post('delivery/jobs',{items,requestId:pending.id});sessionStorage.removeItem(storageKey);
        note('Batch queued: '+data.total+' ads. It continues when this page closes. Open Processing for progress, failures and resume controls.');
        document.dispatchEvent(new CustomEvent('delivery:queued',{detail:data}));beginBatch({...data,requestedKeys:items.map(key)});
      }catch(e){note(e.message);}finally{busy=false;inventory();}
    };
    function heading(parent,kicker,title){parent.append(el('small','ml-kicker',kicker),el('h3','',title));}
    function evidence(parent,f){
      parent.append(el('p','',f.why));const why=el('div','ml-business');why.append(el('b','','Why it matters for this business'));Object.entries(f.context||{}).forEach(([k,v])=>why.append(el('p','',k.replaceAll('_',' ')+': '+v)));parent.append(why);
      (f.evidence_quotes||[]).forEach(q=>{const quote=el('blockquote','',q.quote);quote.append(el('small','',q.id+' · exact evidence excerpt'));parent.append(quote);});
    }
    const receipts=new Map();let batchKeys=new Set();let resultBand='',resultPage=0,batch=null,batchCursor='',batchTimer=null,batchEpoch=0,batchLoading=false,batchError='';
    const batchStorage='september-message-batch:'+cfg.dataset.slug+':'+source.start+':'+source.end;
    function scoreOf(row){const id=key(row),t=receipts.get(id);if(t)return t.state==='complete'?t.summary?.messageMatchScore:null;if(batchKeys.has(id))return null;return reviews.get(id)?.result?.messageMatchScore;}
    function historical(row){const h=reviews.get(key(row)),s=receipts.get(key(row))?.summary;return !!h?.stale||!!(s&&(batch?.stale||s.source?.start!==source.start||s.source?.end!==source.end));}
    function ingest(h){const r=h.result.ad,id=key(r);if(h.source&&(h.source.start!==source.start||h.source.end!==source.end)){h.stale=true;h.staleReasons=[...(h.staleReasons||[]),'Different date window'];}if(!rows.some(x=>key(x)===id))rows.push({...r,status:r.status||'SAVED'});reviews.set(id,h);}
    async function read(path){const r=await fetch('/c/'+cfg.dataset.slug+'/optimize/delivery/'+path),d=await r.json().catch(()=>undefined);if(d===undefined)throw Error('This could not be read just now. Try again in a minute.');if(!r.ok)throw Error(d.error||'Could not load batch results.');return d;}
    async function openResult(r){const t=receipts.get(key(r));try{if(t?.reviewId){const h=await read('reviews/'+encodeURIComponent(t.reviewId));h.collaborationId=t.reviewId;ingest(h);}selected.add(key(r));active=key(r);inventory();results();}catch(e){batchError=e.message;bulk();}}
    function beginBatch(j){clearTimeout(batchTimer);++batchEpoch;batch=j;batchKeys=new Set(j.requestedKeys||[]);batchCursor='';batchError='';batchLoading=false;receipts.clear();try{sessionStorage.setItem(batchStorage,j.id);}catch(e){}refreshBatch();}
    async function refreshBatch(){
      if(!batch||batchLoading||!root.isConnected)return;clearTimeout(batchTimer);const ticket=batchEpoch;batchLoading=true;bulk();
      try{const j=await read('jobs/'+encodeURIComponent(batch.id));if(ticket!==batchEpoch)return;batch=j;
        let more=false;
        for(let page=0;page<4;page++){
          const d=await read('jobs/'+encodeURIComponent(batch.id)+'/tasks'+(batchCursor?'?after='+encodeURIComponent(batchCursor):''));if(ticket!==batchEpoch)return;
          for(const t of d.items){const id=key(t.item);receipts.set(id,t);const a=t.summary?.ad;if(!rows.some(r=>key(r)===id))rows.push(a?{...a,status:a.status||'SAVED'}:{...t.item,campaignId:'',campaign:'Not returned',adGroup:'Ad group '+t.item.adGroupId,name:'Ad '+t.item.adId,status:'UNKNOWN',finalUrl:''});
            // Retrying receipts stay behind the cursor so the next poll re-reads them.
            if(['complete','failed'].includes(t.state)&&t.id)batchCursor=t.id;
          }
          more=!!d.next;if(!more)break;
        }
        batchError='';refreshCampaigns();groups();inventory();results();
        if(!more&&['queued','running'].includes(batch.state))batchCursor=batch.cursor>0?batch.id+':'+String(batch.cursor-1).padStart(6,'0'):'';
        if(more||['queued','running'].includes(batch.state))batchTimer=setTimeout(refreshBatch,more?200:8000);
      }catch(e){if(ticket===batchEpoch){batchError=e.message;batchTimer=setTimeout(refreshBatch,15000);}}
      finally{if(ticket===batchEpoch){batchLoading=false;bulk();}}
    }
    function refreshCampaigns(){const saved=$('campaign').value;$('campaign').replaceChildren();option($('campaign'),'','All campaigns');new Map(rows.filter(r=>r.campaignId).map(r=>[r.campaignId,r.campaign])).forEach((name,id)=>option($('campaign'),id,name));$('campaign').value=saved;}
    document.addEventListener('message-match:batch',e=>{beginBatch(e.detail);});
    function filteredResults(){return visible().filter(r=>batch?(batchKeys.has(key(r))||receipts.has(key(r))):(selected.has(key(r))||reviews.has(key(r)))).filter(r=>!resultBand||(resultBand==='unscored'?scoreOf(r)?.value==null:scoreOf(r)?.band===resultBand)).sort((a,b)=>(scoreOf(a)?.value??101)-(scoreOf(b)?.value??101)||a.name.localeCompare(b.name));}
    function bulk(){return paintStable('bulk',paintBulk);}
    function paintBulk(){
      const box=$('bulk');box.replaceChildren();heading(box,'02 / YOUR RESULTS','See the whole picture. Improve the weakest match.');
      box.append(el('p','ml-muted','The current batch results follow Campaign, Ad group, Ad status and Find an ad above. Lowest scores first. Ratings assess current captured content; editing a draft does not improve its score.'));
      const controls=el('div','ml-actions'),label=el('label','','Score band'),band=el('select');band.id='ml-result-band';band.setAttribute('aria-label','Filter results by score band');
      [['','All score bands'],['Needs optimization','Below 75 · Needs optimization'],['Good match','75–85 · Good match'],['Great match','86–95 · Great match'],['Excellent match','96–100 · Excellent match'],['unscored','Pending / needs evidence']].forEach(([v,l])=>option(band,v,l));band.value=resultBand;band.onchange=()=>{resultBand=band.value;resultPage=0;bulk();};label.append(band);controls.append(label,button('Refresh batch results',refreshBatch));
      const items=filteredResults(),scored=items.filter(r=>scoreOf(r)?.value!=null&&!historical(r));
      controls.append(button('Export visible results',()=>{const data=items.map(r=>({ad:r,score:scoreOf(r)||null,historical:historical(r),processing:receipts.get(key(r))?.state||'not_queued'}));const u=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));const a=el('a');a.href=u;a.download='september-message-match-results.json';a.click();setTimeout(()=>URL.revokeObjectURL(u),1000);}));box.append(controls);
      const stats=el('div','ml-score-stats');[[items.length,'ads in this result view'],[scored.length,'current scored reviews'],[scored.filter(r=>scoreOf(r).value<75).length,'need optimization'],[scored.length?(scored.reduce((n,r)=>n+scoreOf(r).value,0)/scored.length).toFixed(1):'—','mean score · scored ads only']].forEach(([v,l])=>{const a=el('article');a.append(el('strong','',v),el('small','',l));stats.append(a);});box.append(stats);
      if(batch)box.append(el('p','ml-batch-state',`${batchLoading?'Refreshing · ':''}Batch ${batch.state||'loading'} · ${batch.completed||0} complete · ${batch.failed||0} failed · ${batch.total||0} requested. ${receipts.size} item receipts loaded.${batch.stale?' Historical context/account; rebuild before acting.':''}`));
      if(batchError)box.append(el('p','ml-error',batchError+' Refresh to retry; existing results remain visible.'));
      const table=el('table','ml-table ml-score-table'),head=el('tr');['Ad / campaign / ad group','Message Match','Assessment','Why this score','Review'].forEach(t=>head.append(el('th','',t)));const th=el('thead');th.append(head);table.append(th);const body=el('tbody');
      resultPage=Math.min(resultPage,Math.max(0,Math.ceil(items.length/50)-1));
      items.slice(resultPage*50,(resultPage+1)*50).forEach(r=>{const score=scoreOf(r),t=receipts.get(key(r)),tr=el('tr'),name=el('td'),num=el('td','ml-score-number'),verdict=el('td'),why=el('td','ml-score-why'),action=el('td');tr.dataset.adId=r.adId;name.append(el('strong','',r.name),el('small','',r.campaign+' / '+r.adGroup),el('small','ml-url',r.finalUrl));num.textContent=score?.value==null?'—':score.value+'/100';
        const state=historical(r)?'Historical · rebuild':score?.band||((t?.state==='failed'||t?.state==='retrying')?t.state:(t?.state==='complete'?'Legacy review · re-score':batch?'Pending review':'Ready to queue'));
        verdict.append(el('span','ml-score-badge '+(score?.value!=null&&score.value<75?'ml-score-low':''),state));
        if(score){const components=[...score.components].sort((a,b)=>(b.deduction??101)-(a.deduction??101));components.slice(0,2).forEach(c=>why.append(el('p','',c.key+': '+(c.deduction==null?'unresolved':c.deduction?'−'+c.deduction+' points':'full credit')+' · '+c.why)));}
        else why.textContent=t?.error||'The total appears after the evidence-backed review completes. No score is guessed.';
        if(t?.reviewId||reviews.has(key(r)))action.append(button(t&&t.state!=='complete'?'Open previous review':'Inspect score & review',()=>openResult(r)));tr.append(name,num,verdict,why,action);body.append(tr);
      });table.append(body);const wrap=el('div','ml-table-wrap');wrap.append(table);box.append(wrap);
      if(!items.length)box.append(el('p','ml-empty','Select ads and queue their reviews. Completed results remain available under the same filters.'));
      if(items.length>50){const pager=el('div','ml-actions');pager.append(button('Previous results',()=>{resultPage=Math.max(0,resultPage-1);bulk();}),el('span','','Results '+(resultPage*50+1)+'–'+Math.min((resultPage+1)*50,items.length)+' of '+items.length),button('Next results',()=>{resultPage++;bulk();}));box.append(pager);}
      box.append(el('p','ml-muted','Weights: Promise 35 · Offer 25 · Proof 20 · Action 20. AI-assessed alignment, not Google Quality Score, guaranteed revenue or a live-page performance test.'));
    }
    function scoreDetail(box,report){const s=report.messageMatchScore;if(!s){box.append(el('p','ml-muted','Historical review has no scored rubric. Queue a fresh review to calculate it.'));return;}
      const card=el('section','ml-score-detail');const h=el('div','ml-score-head');h.append(el('strong','ml-score-total',s.value==null?'Needs evidence':s.value+'/100'),el('div','',s.band+' · Message Match'));card.append(h,el('p','',s.basis));
      const grid=el('div','ml-score-breakdown');s.components.forEach(c=>{const d=el('article');d.append(el('small','',c.key.toUpperCase()+' · '+c.weight+' points'),el('strong','',c.earned==null?'Unresolved':c.earned+' / '+c.weight),el('p','',c.why));const details=el('details');details.append(el('summary','','Business context & supporting evidence'));evidence(details,c);d.append(details);grid.append(d);});card.append(grid,el('p','ml-muted',s.formula+' Rubric '+s.version+'. Unknown coverage: '+(100-s.coverageWeight)+' / 100 possible points.'));box.append(card);
    }

    function results(refreshBulk=true){return paintStable('results',()=>paintResults(refreshBulk));}
    function paintResults(refreshBulk){
      if(refreshBulk)bulk();const box=$('results');box.replaceChildren();const eligible=visible().filter(r=>selected.has(key(r)));
      eligible.filter(r=>failures.has(key(r))).forEach(r=>box.append(el('p','ml-error',r.name+': '+failures.get(key(r)))));
      const ready=eligible.filter(r=>reviews.has(key(r)));if(!ready.length){if(selected.size)box.append(el('div','ml-empty','Your selected ads are ready for review. Build reviews to see grounded findings, page proposals and a test brief.'));return;}
      if(!ready.some(r=>key(r)===active))active=key(ready[0]);
      const pick=el('div','ml-review-switch');ready.forEach(r=>{const b=button(r.name,()=>{active=key(r);results();},'ml-review-pill');b.setAttribute('aria-pressed',String(active===key(r)));pick.append(b);});box.append(pick);
      const held=reviews.get(active), report=held.result,r=ready.find(r=>key(r)===active);if(!report)return;
      const local=currentEdits(report);document.dispatchEvent(new CustomEvent('delivery:review',{detail:{held,row:r,local,apply:d=>{local.sections=JSON.parse(JSON.stringify(d.sections));local.checks=[...d.checks];local.dirty=false;local.loadedRevision=d.revision;if(tab==='blueprint'||tab==='test')results();}}}));
      const header=el('div','ml-report-head');heading(header,'02 / CONNECTED REVIEW',report.summary);header.append(el('p','',r.campaign+' / '+r.adGroup+' / '+r.name));
      header.append(el('small','',report.source.start+' → '+report.source.end+' · context v'+report.contextVersion+' · captured '+report.page.observed_at));
      if(held.stale)header.append(el('p','ml-error','Historical review: '+(held.staleReasons||['Business context or dates changed']).join('; ')+'. Rebuild before using this proposal.'));
      const controls=el('div','ml-actions');controls.append(button('Inspect headlines & descriptions',()=>{tab='assets';results(false);}),button('Export implementation brief',()=>download(report,r,'md')),button('Export evidence + edits',()=>download(report,r,'json')),button('Review RSA assets',()=>{document.dispatchEvent(new CustomEvent('message-match:edit-ad',{detail:r}));}));header.append(controls);box.append(header);
      const shared=rows.filter(x=>x.finalUrl&&x.finalUrl===r.finalUrl&&key(x)!==active);if(shared.length)box.append(el('p','ml-impact','Shared destination: '+shared.length+' other loaded ads point here: '+shared.map(x=>x.name).join(', ')+'. Review their promises before changing this page. This is URL sharing, not proof of shared intent.'));
      scoreDetail(box,report);
      const ribbon=el('div','ml-rubric');report.dimensions.forEach(d=>{const n=el('article','ml-dimension '+d.status);n.append(el('small','',d.key),el('strong','',d.status==='gap'?'Needs review':d.status==='aligned'?'Aligned':'Unresolved'),el('p','',d.why));ribbon.append(n);});box.append(ribbon);
      const tabs=el('div','ml-tabs');tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','Review deliverables');
      const options=[['findings','Evidence & reasoning'],['assets','Headlines & descriptions'],['blueprint','Page blueprint'],['quality','Google diagnostics'],['test','Test & handoff']];
      options.forEach(([id,label],i)=>{const b=button(label,()=>{tab=id;results(false);root.querySelector('#ml-tab-'+id)?.focus({preventScroll:true});},'ml-tab');b.id='ml-tab-'+id;b.setAttribute('role','tab');b.setAttribute('aria-selected',String(tab===id));b.setAttribute('aria-controls','ml-report-content');b.tabIndex=tab===id?0:-1;b.onkeydown=e=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(e.key)){e.preventDefault();tab=options[e.key==='Home'?0:e.key==='End'?options.length-1:(i+(e.key==='ArrowRight'?1:options.length-1))%options.length][0];results(false);root.querySelector('#ml-tab-'+tab)?.focus({preventScroll:true});}};tabs.append(b);});box.append(tabs);
      const content=el('div','ml-report-content');content.id='ml-report-content';content.setAttribute('role','tabpanel');content.setAttribute('aria-labelledby','ml-tab-'+tab);box.append(content);
      if(tab==='findings')findings(content,report);
      if(tab==='assets')assetLab(content,report);
      if(tab==='blueprint')blueprint(content,report);
      if(tab==='quality')quality(content,report);
      if(tab==='test')testPlan(content,report);
    }
    function assetLab(box,r){
      const report=r.assetAnalysis;if(!report){box.append(el('p','ml-empty','This saved review predates headline and description analysis. Queue a fresh review to assess every asset.'));return;}
      const state=currentEdits(r);if(!state.assetChoices)state.assetChoices={};
      heading(box,'ASSET DIAGNOSIS','Find the exact line that needs work.');box.append(el('p','ml-muted',report.basis));
      const filters=el('div','ml-actions'),type=el('select');type.setAttribute('aria-label','Asset type');[['','Headlines + descriptions'],['headlines','Headlines'],['descriptions','Descriptions']].forEach(([v,l])=>option(type,v,l));type.value=state.assetType||'';type.onchange=()=>{state.assetType=type.value;results();};filters.append(type);box.append(filters);
      const wrap=el('div','ml-table-wrap'),table=el('table','ml-table ml-asset-table'),thead=el('thead'),head=el('tr');['Current copy / role','Asset score','Why / evidence','Your decision'].forEach(t=>head.append(el('th','',t)));thead.append(head);table.append(thead);const body=el('tbody');
      report.assets.filter(a=>!state.assetType||a.field===state.assetType).forEach(a=>{
        const choice=state.assetChoices[a.id]||(state.assetChoices[a.id]={mode:'keep',text:a.replacement?.text||a.text});
        const row=el('tr');row.dataset.assetId=a.id;const copy=el('td'),points=el('td'),why=el('td'),decision=el('td');
        copy.append(el('small','ml-kicker',a.id+' · '+(a.field==='headlines'?'Headline':'Description')),el('strong','',a.text),el('p','ml-muted','Role: '+a.role+' · '+(a.pinnedField?'Pinned: '+a.pinnedField:'Unpinned')));
        points.append(el('strong','ml-asset-score',a.score==null?'Needs evidence':a.score+'/100'));Object.entries(a.ratings).forEach(([k,v])=>points.append(el('small','',k.replaceAll('_',' ')+': '+(v==null?'Unknown':v+'/10'))));
        why.append(el('p','',a.why));const evidenceBox=el('details');evidenceBox.append(el('summary','','Business context & supporting evidence'));evidence(evidenceBox,a);why.append(evidenceBox);
        const select=el('select');select.setAttribute('aria-label',a.id+' decision');option(select,'keep','Keep existing');if(a.replacement)option(select,'suggestion','Use suggested replacement');option(select,'edit','Write my own');select.value=choice.mode;
        const input=el('textarea');input.setAttribute('aria-label',a.id+' replacement');input.value=choice.text;input.rows=a.field==='headlines'?2:4;input.disabled=choice.mode==='keep';
        const reason=el('p','ml-change-reason',a.replacement?'Suggested: '+a.replacement.text+' · '+a.replacement.why:'No replacement proposed. Keep the current line or write your own.');
        select.onchange=()=>{choice.mode=select.value;if(choice.mode==='suggestion')choice.text=a.replacement.text;input.value=choice.text;input.disabled=choice.mode==='keep';state.dirty=true;preview();};
        input.oninput=()=>{choice.text=input.value;choice.mode='edit';select.value='edit';state.dirty=true;preview();};
        decision.append(select,reason,input,el('small','ml-muted','Limit '+a.limit+' Google character units. Existing pin stays unchanged.'));row.append(copy,points,why,decision);body.append(row);
      });table.append(body);wrap.append(table);box.append(wrap);
      const review=el('section','ml-asset-payload');box.append(review);
      function changes(){return report.assets.filter(a=>state.assetChoices[a.id]?.mode!=='keep'&&state.assetChoices[a.id]&&state.assetChoices[a.id].text!==a.text).map(a=>({id:a.id,text:state.assetChoices[a.id].text}));}
      function preview(){review.replaceChildren();const selectedChanges=changes();heading(review,'BEFORE / AFTER','Review the complete ad. Only your selected lines change.');
        try{const merged=window.SeptemberAssetReview.merge(r.ad.assets,r.ad.assets,selectedChanges);review.append(el('p','',selectedChanges.length+' selected changes · '+merged.headlines.length+' headlines · '+merged.descriptions.length+' descriptions. Untouched text, order and pins are preserved.'));
          const list=el('div','ml-asset-diff');report.assets.forEach(a=>{const after=merged[a.field][a.index];const line=el('article',after.text!==a.text?'ml-asset-changed':'');line.append(el('b','',a.id+' · '+(after.text===a.text?'Keep':'Replace')),el('p','','Before: '+a.text),el('p','','After: '+after.text),el('small','','Pin: '+(after.pinnedField||'Unpinned')));list.append(line);});review.append(list);
          const send=button('Review selected changes in ad editor',()=>{document.dispatchEvent(new CustomEvent('message-match:edit-ad',{detail:{...r.ad,assetProposal:{before:JSON.parse(JSON.stringify(r.ad.assets)),changes:selectedChanges}}}));});send.disabled=!selectedChanges.length||!!reviews.get(active)?.stale;review.append(send,el('p','ml-muted','Handoff rereads current assets and refuses a changed snapshot. Nothing is published here. The existing ad editor retains compile, Google validation and write gates. Asset decisions are local until exported or handed to that editor; saving a page draft does not save these decisions.'));
        }catch(e){review.append(el('p','ml-error',e.message));}
      }preview();
      const set=el('div','ml-findings');report.setFindings.forEach(f=>{const article=el('article','ml-finding');article.append(el('small','ml-kicker','WHOLE ASSET SET · '+f.kind.replaceAll('_',' ')),el('h4','',f.asset_ids.join(' + ')));evidence(article,f);set.append(article);});box.append(el('h4','','How the lines work together'),set);
    }

    function findings(box,r){
      const layout=el('div','ml-findings');r.findings.forEach((f,i)=>{const card=el('article','ml-finding');heading(card,'FINDING '+(i+1)+' / '+f.priority+' review priority',f.title);evidence(card,f);const refs=r.sections.filter(s=>s.finding_ids.includes(f.id));const changes=el('div','ml-connected');changes.append(el('small','','CONNECTED PAGE CHANGES'));refs.forEach(s=>changes.append(el('p','',s.name+' → '+s.headline)));changes.append(button('See proposed page →',()=>{tab='blueprint';results();}));card.append(changes);layout.append(card);});box.append(layout);
      box.append(el('p','ml-muted','Priority is editorial review priority. It is not predicted revenue impact. Exact quotes verify source presence, not the correctness of a model’s interpretation.'));
    }
    function currentEdits(r){const held=reviews.get(active)||{},editKey=active+':'+(held.collaborationId||held.runId||r.inputHash||'');if(!edits.has(editKey))edits.set(editKey,{sections:JSON.parse(JSON.stringify(r.sections)),checks:[]});return edits.get(editKey);}
    function blueprint(box,r){
      heading(box,'03 / DESIGN THE CHANGE','A buildable page, with a reason behind every section.');
      box.append(el('p','',r.draftStatus+' Edits stay in this session. Export the brief to retain and share them.'));
      const device=el('div','ml-actions'),layout=el('div','ml-page-comparison');device.append(button('Desktop outline',()=>layout.classList.remove('ml-mobile-outline')),button('Mobile outline',()=>layout.classList.add('ml-mobile-outline')));box.append(device);
      const before=el('div','ml-before');heading(before,'OBSERVED DOCUMENT','Current page evidence');before.append(el('p','ml-url',r.page.url));(r.inventory.headings||[]).slice(0,10).forEach(h=>before.append(el('p','ml-heading-line','H'+h.level+' · '+h.text)));before.append(el('p','',r.page.text.slice(0,1600)),el('small','','Extracted HTML, not a screenshot or a rendered layout.'));
      const after=el('div','ml-after');heading(after,'PROPOSED OUTLINE','The page your team can build');const state=currentEdits(r);
      state.sections.forEach((s,i)=>{const part=el('section','ml-page-section');part.append(el('small','ml-kicker',String(i+1).padStart(2,'0')+' / '+s.name));['headline','body','cta'].forEach(field=>{const label=el('label','',field==='cta'?'Action label':field);const input=el('textarea');input.value=s[field]||'';input.rows=field==='body'?3:2;input.maxLength=field==='cta'?120:2000;input.setAttribute('aria-label',s.name+' '+field);input.oninput=()=>{s[field]=input.value;state.dirty=true;input.style.height='auto';input.style.height=input.scrollHeight+'px';};label.append(input);part.append(label);});part.append(el('p','ml-change-reason','Addresses '+s.finding_ids.join(', ')+': '+r.findings.filter(f=>s.finding_ids.includes(f.id)).map(f=>f.title).join('; ')));if(s.proof_needed)part.append(el('p','ml-proof','Proof to supply: '+s.proof_needed));after.append(part);});layout.append(before,after);box.append(layout);
      requestAnimationFrame(()=>box.querySelectorAll('textarea').forEach(n=>{n.style.height='auto';n.style.height=n.scrollHeight+'px';}));
      box.append(el('p','ml-muted',r.coverage||''));
      box.append(el('p','ml-muted','The mobile outline previews content hierarchy only. It does not test the live page’s mobile experience.'));
    }
    function quality(box,r){
      heading(box,'DIAGNOSTICS / OBSERVED BY GOOGLE','Google’s signal. Your page evidence. Separate questions.');box.append(el('p','',r.account.qualityBasis+' Select a keyword to inspect its query economics, Quality Score history and available auction evidence.'));
      const wrap=el('div','ml-table-wrap'),table=el('table','ml-table'),head=el('tr');['Keyword','Quality Score','Expected CTR','Ad relevance','Landing page experience'].forEach(x=>head.append(el('th','',x)));const thead=el('thead');thead.append(head);table.append(thead);const tbody=el('tbody');r.account.keywords.forEach(k=>{const q=k.quality||{},row=el('tr');const name=el('td');name.append(button(k.keyword,()=>document.dispatchEvent(new CustomEvent('message-match:keyword',{detail:{keywordId:k.id,adGroupId:r.ad.adGroupId}})),'ml-keyword-link'));row.append(name);[q.qualityScore==null?'Not reported':q.qualityScore+'/10',q.searchPredictedCtr||'Not reported',q.creativeQualityScore||'Not reported',q.postClickQualityScore||'Not reported'].forEach(v=>row.append(el('td','',v)));tbody.append(row);});table.append(tbody);wrap.append(table);box.append(wrap);if(r.account.keywordsCapped)box.append(el('p','ml-error','Keyword diagnostics capped at 500.'));
      box.append(el('div','ml-business','A draft does not change Google Quality Score. Implement a reviewed change, measure outcomes, and compare later keyword diagnostics. No numerical uplift is forecast here.'));
      const metrics=el('div','ml-observations');Object.entries(r.account.adMetrics).forEach(([k,v])=>metrics.append(el('div','',k+': '+fmt(v))));box.append(el('h4','','Selected ad performance · chosen date window'),metrics,el('h4','','Search intent · ad-group context'),el('p','',r.account.queryBasis));
      const queries=el('div','ml-query-list');r.account.queries.slice(0,50).forEach(q=>queries.append(el('p','',q.term+' ← '+(q.keyword.text||'Keyword not reported'))));box.append(queries);
      [...(r.account.unavailable||[]),...r.limitations].forEach(x=>box.append(el('p','ml-muted',x)));
    }
    function testPlan(box,r){
      heading(box,'04 / MEASURE THE OUTCOME','A hypothesis your team can challenge.');box.append(el('p','ml-hypothesis',r.experiment.hypothesis));
      const grid=el('div','ml-test-grid');[['Business outcome',r.experiment.goal],['Proposed primary metric',r.experiment.primary_metric],['Guardrails',r.experiment.guardrails.join('\n')]].forEach(([title,value])=>{const c=el('article');c.append(el('small','',title),el('p','',value));grid.append(c);});box.append(grid);
      const state=currentEdits(r),checks=[...r.experiment.required,...r.experiment.implementation_checks];const checklist=el('div','ml-checklist');checklist.append(el('h4','','Handoff readiness · local notes, not proof of execution'));checks.forEach((text,i)=>{const label=el('label'),input=el('input');input.type='checkbox';input.checked=state.checks.includes(i);input.onchange=()=>{state.dirty=true;state.checks=state.checks.filter(x=>x!==i);if(input.checked)state.checks.push(i);};label.append(input,document.createTextNode(text));checklist.append(label);});box.append(checklist);
      box.append(el('p','ml-muted','Export the brief for your designer, developer and analyst. Team approvals and new experiment registration are deferred. Existing results remain available in Delivery & results; channel reporting remains in Measurement. Website publishing happens in your existing deployment process.'));
    }
    bulk();try{const saved=sessionStorage.getItem(batchStorage);if(saved)beginBatch({id:saved});}catch(e){}
    document.addEventListener('turbo:before-cache',()=>{clearTimeout(batchTimer);++batchEpoch;});
    function download(r,row,format){
      const local=currentEdits(r),payload={...r,proposedSections:local.sections,reviewerChecklistIndices:local.checks,exportedAt:new Date().toISOString(),localEdits:true,assetChoices:local.assetChoices||{}};
      let text=JSON.stringify(payload,null,2);
      if(format==='md')text='# Message Match implementation brief\n\n'+row.campaign+' / '+row.name+'\n\n'+r.summary+'\n\nMessage Match: '+(r.messageMatchScore?.value==null?'Needs evidence':r.messageMatchScore.value+'/100')+' · '+(r.messageMatchScore?.band||'Unscored')+'\n\n'+(r.messageMatchScore?.components||[]).map(c=>c.key+': '+c.earned+'/'+c.weight+' · '+c.why).join('\n')+'\n\nSource: '+r.source.start+' to '+r.source.end+'; business context v'+r.contextVersion+'; page captured '+r.page.observed_at+'\n\n'+r.findings.map(f=>'## '+f.id+' · '+f.title+'\n\n'+f.why+'\n\nBusiness context: '+JSON.stringify(f.context)+'\n\n'+f.evidence_quotes.map(q=>'> '+q.quote+' ('+q.id+')').join('\n')).join('\n\n')+'\n\n## Proposed page\n\n'+local.sections.map(s=>'### '+s.name+'\n\n'+s.headline+'\n\n'+s.body+'\n\nCTA: '+s.cta+'\n\nAddresses: '+s.finding_ids.join(', ')+'\n\nProof needed: '+(s.proof_needed||'Verify all claims before publication.')).join('\n\n')+'\n\n## Experiment\n\n'+r.experiment.hypothesis+'\n\nMetric: '+r.experiment.primary_metric+'\n\n'+[...r.experiment.required,...r.experiment.implementation_checks].map((c,i)=>'- ['+(local.checks.includes(i)?'x':' ')+'] '+c).join('\n')+'\n\nGuardrails: '+r.experiment.guardrails.join('; ')+'\n\n## Limits\n\n'+r.limitations.join('\n\n')+'\n\n## Headline and description decisions\n\n'+JSON.stringify(local.assetChoices||{},null,2)+'\n\nAll proposed copy requires review. No publication or ad mutation occurred.';
      const url=URL.createObjectURL(new Blob([text],{type:format==='md'?'text/markdown':'application/json'}));const a=el('a');a.href=url;a.download='september-message-match-'+row.adGroupId+'-'+row.adId+'.'+format;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }
  }
  boot();document.addEventListener('turbo:load',boot);document.addEventListener('turbo:render',boot);document.addEventListener('turbo:frame-load',boot);
})();
