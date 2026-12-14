/* Flightdeck's pacing plan (round 144): the budget form's exact previews, under Flightdeck's own root
   (data-adflow-plan), so the client level's budget script never handles this form and this
   script never handles that one. Money is BigInt minor units; the server owns saves. */
(() => {
  if(window.SeptemberAdflow) return;
  window.SeptemberAdflow=true;
  let scales={};
  let state=null;
  function announce(root,message){const out=root.querySelector('.budget-live');if(out)out.textContent=message;}
  function amount(raw,currency){
    const scale=scales[currency]; if(!Number.isInteger(scale) || scale<0 || scale>3) return null;
    const text=String(raw||'').trim();
    if(!/^\d+(?:\.\d+)?$/.test(text) || text.length>32) return null;
    const [whole,part='']=text.split('.');
    if(part.slice(scale).replace(/0/g,'')!=='') return null;
    const result=BigInt(whole)*10n**BigInt(scale)+BigInt(part.slice(0,scale).padEnd(scale,'0')||'0');
    return result<=1000000000000n*10n**BigInt(scale)?result:null;
  }
  function money(minor,currency){
    if(minor===null || !Number.isInteger(scales[currency])) return 'Not calculated';
    const scale=scales[currency], factor=10n**BigInt(scale), negative=minor<0n;
    const n=negative?-minor:minor;
    const whole=String(n/factor).replace(/\B(?=(\d{3})+(?!\d))/g,',');
    return `${currency} ${negative?'−':''}${whole}${scale?'.'+String(n%factor).padStart(scale,'0'):''}`;
  }
  function day(raw){
    if(!/^\d{4}-\d{2}-\d{2}$/.test(raw||'')) return null;
    const result=Date.parse(raw+'T00:00:00Z');
    return Number.isFinite(result) && new Date(result).toISOString().slice(0,10)===raw?Math.floor(result/86400000):null;
  }
  function days(start,end){const a=day(start),b=day(end);return a!==null && b!==null && b>=a?b-a+1:null;}
  function errorFor(root,key,message){
    const out=Array.from(root.querySelectorAll('[data-budget-error]')).find(el=>el.dataset.budgetError===key);
    if(out){out.textContent=message;if(message){const fold=out.closest('details');if(fold)fold.open=true;}const input=out.closest('label')?.querySelector('input,select'); if(input){input.setCustomValidity(message);message?input.setAttribute('aria-invalid','true'):input.removeAttribute('aria-invalid');}}
  }
  function field(form,name){return form.elements.namedItem(name)?.value||'';}
  // Every campaign line is a slot. A card's first line uses the
  // card's own attributes; another line of the same campaign, and the blank
  // line that adds one, sit inside the card with flight attributes.
  function slots(root){
    const out=[];
    root.querySelectorAll('[data-budget-campaign]').forEach(card=>{
      out.push({card,flight:false,index:card.dataset.budgetIndex,enable:card.querySelector('[data-budget-enable]'),
        amount:card.querySelector('[data-budget-allocation-amount]'),mode:card.querySelector('[data-budget-mode]'),
        from:card.querySelector('[data-budget-campaign-start]'),to:card.querySelector('[data-budget-campaign-end]'),
        output:card.querySelector('[data-budget-campaign-total]')});
      card.querySelectorAll('[data-budget-flight]').forEach(el=>out.push({card,flight:true,index:el.dataset.budgetIndex,
        enable:el.querySelector('[data-budget-flight-enable]'),amount:el.querySelector('[data-budget-flight-amount]'),
        mode:el.querySelector('[data-budget-flight-mode]'),from:el.querySelector('[data-budget-flight-start]'),
        to:el.querySelector('[data-budget-flight-end]'),output:el.querySelector('[data-budget-flight-total]')}));
    });
    return out;
  }
  function byCampaign(root){return root.dataset.budgetPacing==='campaign';}
  const NOTES={account:{account:'This is a September plan. Actual spend is read separately from the ad platform.',dates:'Keep campaign dates inside the account period.',title:'Account allocation',lines:'A daily amount is multiplied by the selected calendar days. A period amount is allocated once.'},
    campaign:{account:'Not used for campaign pacing: every line carries its own budget and dates.',dates:'Each line has its own dates.',title:'Campaign lines',lines:'Each line is paced inside its own dates. A daily amount is multiplied by the line\u2019s calendar days; a period amount is the line\u2019s budget.'}};
  function applyMode(root){
    const campaign=byCampaign(root),notes=NOTES[campaign?'campaign':'account'];
    root.querySelectorAll('[data-budget-account-field]').forEach(input=>{input.disabled=campaign;input.required=!campaign;if(campaign){input.setCustomValidity('');input.removeAttribute('aria-invalid');}});
    const set=(sel,text)=>root.querySelectorAll(sel).forEach(el=>{el.textContent=text;});
    set('[data-budget-account-note]',notes.account);set('[data-budget-date-note]',notes.dates);
    set('[data-budget-summary-title]',notes.title);set('[data-budget-campaign-note]',notes.lines);
  }
  function update(current,{validate=false}={}){
    const {root,form}=current;
    const campaign=byCampaign(root);
    const currency=field(form,'currency').trim().toUpperCase(), typed=amount(field(form,'account_amount'),currency);
    const start=field(form,'account_start'),end=field(form,'account_end'), countDays=days(start,end);
    let allocated=0n,selected=0,valid=campaign || (typed!==null && countDays!==null),first=null,last=null;
    if(validate && !campaign){
      errorFor(root,'account.amount',typed===null?'Enter a nonnegative amount with the currency\u2019s supported decimal places.':'');
      errorFor(root,'account.start',day(start)===null?'Choose a valid start date.':'');
      errorFor(root,'account.end',countDays===null?'Choose an end date on or after the start date.':'');
    }
    const cards=new Map();
    slots(root).forEach(s=>{
      const enabled=Boolean(s.enable?.checked);
      if(!cards.has(s.card))cards.set(s.card,false);
      if(enabled)cards.set(s.card,true);
      const raw=s.amount?.value.trim()||'';
      const value=amount(raw,currency);
      const mode=s.mode?.value;
      const from=s.from?.value||(campaign||s.flight?'':start);
      const to=s.to?.value||(campaign||s.flight?'':end);
      const n=days(from,to);
      const ordered=day(from)!==null && day(to)!==null && day(to)>=day(from);
      const inside=campaign?ordered:(ordered && day(start)!==null && day(end)!==null && day(from)>=day(start) && day(to)<=day(end));
      const selectedValue=enabled && raw!=='';
      const rowValid=!selectedValue || (value!==null && n!==null && inside && ['daily','period'].includes(mode));
      const projected=selectedValue && rowValid?value*(mode==='daily'?BigInt(n):1n):null;
      if(selectedValue){selected++; if(projected===null)valid=false;else{allocated+=projected;if(first===null||day(from)<day(first))first=from;if(last===null||day(to)>day(last))last=to;}}
      // Only enabled nonblank allocations are saved. Blank is an explicit removal.
      if(validate){
        const where=campaign?'Choose this line\u2019s own start and end, in order.':'Campaign dates must be inside the account period.';
        errorFor(root,`allocations.${s.index}.amount`,selectedValue && value===null?'Use a nonnegative amount with valid currency precision.':'');
        errorFor(root,`allocations.${s.index}.start`,selectedValue && (day(from)===null || !inside)?where:'');
        errorFor(root,`allocations.${s.index}.end`,selectedValue && (n===null || !inside)?(campaign?where:'Choose a valid campaign date range inside the account period.'):'');
      }
      if(s.output){
        s.output.replaceChildren(document.createTextNode(!enabled?'Not allocated':raw===''?'Remove allocation':money(projected,currency)));
        if(!s.flight){const note=document.createElement('span');note.textContent=mode==='daily' && projected!==null?`${n} days \u00b7 planning estimate`:'Planning estimate';s.output.append(note);}
      }
    });
    cards.forEach((on,card)=>{card.dataset.budgetSelected=String(on);});
    if(campaign && selected===0)valid=false;
    const summary=root.querySelector('[data-budget-summary]');
    const total=campaign?allocated:typed;
    const unallocated=!campaign && valid?typed-allocated:null,over=unallocated!==null && unallocated<0n;
    summary.dataset.budgetOver=String(over);
    root.querySelector('[data-budget-account-total]').textContent=money(campaign?(selected?allocated:null):typed,currency);
    const periodStart=campaign?first:start,periodEnd=campaign?last:end,periodDays=days(periodStart,periodEnd);
    root.querySelector('[data-budget-period]').textContent=periodDays===null?(campaign?'Add a line with its own dates':'Choose a valid account period'):`${periodStart} to ${periodEnd} \u00b7 ${periodDays} calendar days`;
    root.querySelector('[data-budget-allocated]').textContent=valid?money(allocated,currency):'Not calculated';
    root.querySelector('[data-budget-unallocated]').textContent=campaign?'Not used':money(unallocated,currency);
    root.querySelector('[data-budget-remaining-label]').textContent=campaign?'Account envelope':over?'Overallocated':'Unallocated';
    root.querySelector('[data-budget-selected-count]').textContent=String(selected);
    const progress=campaign?(valid?10000n:0n):(valid && typed>0n?allocated*10000n/typed:0n);
    root.querySelector('[data-budget-progress]').style.width=String(Number(progress>10000n?10000n:progress)/100)+'%';
    root.querySelector('[data-budget-preview-message]').textContent=!valid?(campaign?'Add at least one campaign line with its own dates and a valid amount.':'Complete valid amounts and dates to calculate this planning preview.'):over?'Campaign allocations exceed the account envelope. Reduce allocations or increase the account budget before saving.':'Planning estimate only. Actual spend may differ from the saved allocation.';
    current.preview={currency,total,allocated,unallocated,start:periodStart,end:periodEnd,selected,campaign,valid:valid&&!over};
    if(current.changed){
      const button=root.querySelector('.budget-platform-change-form button');if(button)button.disabled=true;
      const note=root.querySelector('[data-budget-save-note]');if(note)note.textContent='Unsaved plan edits. Review and save before preparing a platform change.';
    }
    return current.preview.valid;
  }
  function closeReview(current){
    const dialog=current.root.querySelector('[data-budget-review]');if(dialog?.open){dialog.close();current.form.querySelector('[data-budget-submit]')?.focus({preventScroll:true});}
  }
  function initialize(){
    if(state)closeReview(state);
    const root=document.querySelector('[data-adflow-plan]');state=null;if(!root)return;
    try{scales=JSON.parse(root.dataset.budgetCurrencyScales||'{}');}catch(error){scales={};}
    root.classList.add('budget-enhanced');
    const form=root.querySelector('[data-budget-form]');if(!form)return;
    state={root,form,approved:false,changed:Boolean(window.September?.isDirty()),preview:null};
    form.querySelector('[data-budget-submit]').textContent='Review pacing plan';
    applyMode(root);
    update(state);
    const errors=root.querySelector('.budget-errors');if(errors)errors.focus({preventScroll:false});
  }
  document.addEventListener('input',e=>{
    if(!state || !state.root.contains(e.target))return;
    const search=e.target.closest('[data-budget-search-input]');
    if(search){
      // This search filters campaign choices and never edits the saved plan.
      window.September?.dirty(state.changed);
      const term=search.value.trim().toLocaleLowerCase();let shown=0;
      state.root.querySelectorAll('[data-budget-campaign]').forEach(row=>{const match=row.dataset.budgetSearch.includes(term);row.hidden=!match;if(match)shown++;});
      state.root.querySelector('[data-budget-search-count]').textContent=`${shown} campaigns`;
      announce(state.root,`${shown} campaigns match the search. Selected allocations are preserved.`);return;
    }
    if(e.target.matches('[data-budget-flight-amount]') && e.target.value.trim()){
      const box=e.target.closest('[data-budget-flight]')?.querySelector('[data-budget-flight-enable]');if(box)box.checked=true;
    }
    if(e.target.closest('[data-budget-form]')){state.changed=true;update(state,{validate:true});}
  });
  document.addEventListener('change',e=>{
    if(!state || e.target.closest('[data-budget-form]')!==state.form)return;
    if(e.target.matches('[data-budget-pacing-choice]')){state.root.dataset.budgetPacing=e.target.value;applyMode(state.root);
      announce(state.root,e.target.value==='campaign'?'Campaign pacing: each line keeps its own budget and dates.':'Account pacing: one budget, one start and one end date.');}
    state.changed=true;update(state,{validate:true});
  });
  document.addEventListener('submit',e=>{
    if(!state || e.target!==state.form)return;
    if(state.approved){state.approved=false;return;}
    if(!update(state,{validate:true}) || !state.form.reportValidity()){
      e.preventDefault();e.stopImmediatePropagation();announce(state.root,'Review the highlighted fields and allocation total before saving.');
      if(state.preview.unallocated!==null && state.preview.unallocated<0n)state.root.querySelector('[data-budget-account-amount]').focus();
      return;
    }
    const dialog=state.root.querySelector('[data-budget-review]');
    if(!dialog?.showModal)return;
    e.preventDefault();e.stopImmediatePropagation();
    const p=state.preview;
    const accountLabel=dialog.querySelector('[data-budget-review-account-label]');if(accountLabel)accountLabel.textContent=p.campaign?'Campaign pacing':'Account budget';
    const restLabel=dialog.querySelector('[data-budget-review-remaining-label]');if(restLabel)restLabel.textContent=p.campaign?'Account envelope':'Unallocated';
    dialog.querySelector('[data-budget-review-account]').textContent=p.campaign?`${p.selected} lines \u00b7 ${money(p.total,p.currency)}`:money(p.total,p.currency);
    dialog.querySelector('[data-budget-review-period]').textContent=`${p.start} to ${p.end}`;
    dialog.querySelector('[data-budget-review-allocated]').textContent=`${money(p.allocated,p.currency)} · ${p.selected} campaigns`;
    dialog.querySelector('[data-budget-review-remaining]').textContent=p.campaign?'Not used':money(p.unallocated,p.currency);
    dialog.showModal();dialog.querySelector('[data-budget-review-confirm]').focus();
  },true);
  document.addEventListener('click',e=>{
    if(!state || !state.root.contains(e.target))return;
    const use=e.target.closest('[data-budget-use-google]');
    if(use){
      const box=use.closest('[data-budget-google]'),form=state.form;
      const radio=form.querySelector('[data-budget-pacing-choice][value=account]');
      if(box && radio && !radio.disabled){
        e.preventDefault();radio.checked=true;state.root.dataset.budgetPacing='account';applyMode(state.root);
        for(const [name,key] of [['account_amount','amount'],['account_start','start'],['account_end','end']]){const input=form.elements.namedItem(name);if(input)input.value=box.dataset[key]||'';}
        state.changed=true;window.September?.dirty(true);update(state,{validate:true});
        announce(state.root,'Filled in from the Google Ads account budget. Review it and save the plan.');
      }
      return;
    }
    if(e.target.closest('[data-budget-review-cancel]')){closeReview(state);return;}
    if(e.target.closest('[data-budget-review-confirm]')){
      const current=state;closeReview(current);current.approved=true;
      current.form.requestSubmit(current.form.querySelector('[data-budget-submit]'));
    }
  });
  document.addEventListener('cancel',e=>{if(state && e.target.matches('[data-budget-review]')){e.preventDefault();closeReview(state);}},true);
  document.addEventListener('turbo:before-render',()=>{if(state)closeReview(state);state=null;});
  document.addEventListener('DOMContentLoaded',initialize);
  document.addEventListener('turbo:load',initialize);
  // Round 5a: this file is loaded only on the pages that need it and may arrive after turbo:load.
  if(document.readyState!=='loading') initialize();
  document.addEventListener('turbo:frame-load',e=>{if(e.target.id==='ws-content')initialize();});
  if(document.readyState!=='loading')initialize();
})();
