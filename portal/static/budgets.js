/* Exact planning previews. Money is BigInt minor units; the server owns saves. */
(() => {
  if(window.SeptemberBudgets) return;
  window.SeptemberBudgets=true;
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
    return `${currency} ${negative?'-':''}${whole}${scale?'.'+String(n%factor).padStart(scale,'0'):''}`;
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
  function update(current,{validate=false}={}){
    const {root,form}=current;
    const currency=field(form,'currency').trim().toUpperCase(), total=amount(field(form,'account_amount'),currency);
    const start=field(form,'account_start'),end=field(form,'account_end'), countDays=days(start,end);
    let allocated=0n,selected=0,valid=total!==null && countDays!==null;
    if(validate){
      errorFor(root,'account.amount',total===null?'Enter a nonnegative amount with the currency’s supported decimal places.':'');
      errorFor(root,'account.start',day(start)===null?'Choose a valid start date.':'');
      errorFor(root,'account.end',countDays===null?'Choose an end date on or after the start date.':'');
    }
    root.querySelectorAll('[data-budget-campaign]').forEach(row=>{
      const enabled=Boolean(row.querySelector('[data-budget-enable]')?.checked);
      row.dataset.budgetSelected=String(enabled);
      const output=row.querySelector('[data-budget-campaign-total]');
      const index=row.dataset.budgetIndex;
      const input=row.querySelector('[data-budget-allocation-amount]');
      const raw=input?.value.trim()||'';
      const value=amount(raw,currency);
      const mode=row.querySelector('[data-budget-mode]')?.value;
      /* Round 433: campaign dates are optional. Both blank uses the account plan's dates; a row's own dates may sit outside them. */
      const ownStart=row.querySelector('[data-budget-campaign-start]')?.value||'',ownEnd=row.querySelector('[data-budget-campaign-end]')?.value||'';
      const from=ownStart||start,to=ownEnd||end;
      /* Round 441 (T433-7): one date alone is refused, as the save refuses it. */
      const oneDate=Boolean(ownStart)!==Boolean(ownEnd),both='Enter both campaign dates, or leave both blank to use the account plan\'s dates.';
      const n=days(from,to);
      row.querySelectorAll('.budget-campaign-dates small[id$="-help"]').forEach(h=>{h.textContent=ownStart||ownEnd?'':'Uses the account plan\'s dates';});
      const selectedValue=enabled && raw!=='';
      const rowValid=!selectedValue || (value!==null && n!==null && !oneDate && ['daily','period'].includes(mode));
      let projected=selectedValue && rowValid?value*(mode==='daily'?BigInt(n):1n):null;
      if(selectedValue){selected++; if(projected===null)valid=false;else allocated+=projected;}
      // Only enabled nonblank allocations are saved. Blank is an explicit removal.
      if(validate){
        errorFor(root,`allocations.${index}.amount`,selectedValue && value===null?'Use a nonnegative amount with valid currency precision.':'');
        errorFor(root,`allocations.${index}.start`,selectedValue && oneDate && !ownStart?both:selectedValue && day(from)===null?'Choose a valid campaign start date.':'');
        errorFor(root,`allocations.${index}.end`,selectedValue && oneDate?(!ownEnd?both:''):selectedValue && day(from)!==null && n===null?'Choose a campaign end on or after its start.':'');
      }
      if(output){
        output.replaceChildren(document.createTextNode(!enabled?'Not allocated':raw===''?'Remove allocation':money(projected,currency)));
        const note=document.createElement('span');note.textContent=mode==='daily' && projected!==null?`${n} days · planning estimate`:'Planning estimate';output.append(note);
      }
    });
    const summary=root.querySelector('[data-budget-summary]');
    const unallocated=valid?total-allocated:null,over=unallocated!==null && unallocated<0n;
    summary.dataset.budgetOver=String(over);
    root.querySelector('[data-budget-account-total]').textContent=money(total,currency);
    root.querySelector('[data-budget-period]').textContent=countDays===null?'Choose a valid account period':`${start} to ${end} · ${countDays} calendar days`;
    root.querySelector('[data-budget-allocated]').textContent=valid?money(allocated,currency):'Not calculated';
    root.querySelector('[data-budget-unallocated]').textContent=money(unallocated,currency);
    root.querySelector('[data-budget-remaining-label]').textContent=over?'Overallocated':'Unallocated';
    root.querySelector('[data-budget-selected-count]').textContent=String(selected);
    const progress=valid && total>0n?allocated*10000n/total:0n;
    root.querySelector('[data-budget-progress]').style.width=String(Number(progress>10000n?10000n:progress)/100)+'%';
    root.querySelector('[data-budget-preview-message]').textContent=!valid?'Complete valid amounts and dates to calculate this planning preview.':over?'Campaign allocations total more than the account plan.'+(root.dataset.budgetPlatform==='gads'?' Google Ads stops the campaigns when the account budget runs out.':''):'Planning estimate only. Actual spend may differ from the saved allocation.';
    current.preview={currency,total,allocated,unallocated,start,end,selected,over,valid};
    if(current.changed){
      const button=root.querySelector('.budget-platform-change-form button');if(button)button.disabled=true;
      const note=root.querySelector('[data-budget-save-note]');if(note)note.textContent='Unsaved plan edits. Review and save before preparing a platform change.';
    }
    return current.preview.valid;
  }
  function closeReview(current){
    const dialog=current.root.querySelector('[data-budget-review]');if(dialog?.open){dialog.close();current.form.querySelector('[data-budget-submit]')?.focus({preventScroll:true});}
  }
  /* Round 406: the differs dialog arrives open (it works without JavaScript); here it becomes a modal once per page. */
  function differs(root){
    const d=root.querySelector('[data-budget-differs-dialog]');
    if(!d || !d.showModal || d.dataset.ready)return;
    d.dataset.ready='1';
    if(d.open)d.close();
    try{d.showModal();}catch(error){d.setAttribute('open','');}
  }
  document.addEventListener('click',e=>{
    const open=e.target.closest('[data-budget-differs-open]');if(!open)return;
    const d=document.querySelector('[data-budget-differs-dialog]');
    if(d && d.showModal && !d.open){d.showModal();}
  });
  document.addEventListener('submit',e=>{
    const b=e.target.closest?.('[data-budget-differs-dialog] form[method=post]')?.querySelector('[data-budget-use-google]');
    if(b){if(b.dataset.sent){e.preventDefault();return;}b.dataset.sent='1';b.setAttribute('aria-disabled','true');}
  });
  // Round 457 (T432-5): Refresh from Google Ads posts once. A second click
  // before the page answers sends nothing; the button says it is reading.
  document.addEventListener('submit',e=>{
    const f=e.target.closest?.('form[data-google-refresh]');if(!f)return;
    if(f.dataset.sent){e.preventDefault();return;}
    f.dataset.sent='1';f.setAttribute('aria-busy','true');
    const b=f.querySelector('button[type=submit]');
    if(b){b.setAttribute('aria-disabled','true');b.textContent='Reading from Google Ads';}
  });
  // A page restored from the back and forward cache gets its button back.
  window.addEventListener('pageshow',e=>{
    if(!e.persisted)return;
    document.querySelectorAll('form[data-google-refresh][data-sent]').forEach(f=>{
      delete f.dataset.sent;f.removeAttribute('aria-busy');
      const b=f.querySelector('button[type=submit]');
      if(b){b.removeAttribute('aria-disabled');b.textContent='Refresh from Google Ads';}
    });
  });
  function initialize(){
    if(state)closeReview(state);
    const root=document.querySelector('[data-budget-workspace]');state=null;if(!root)return;
    try{scales=JSON.parse(root.dataset.budgetCurrencyScales||'{}');}catch(error){scales={};}
    root.classList.add('budget-enhanced');
    differs(root);
    const form=root.querySelector('[data-budget-form]');if(!form)return;
    state={root,form,approved:false,changed:Boolean(window.September?.isDirty()),preview:null};
    form.querySelector('[data-budget-submit]').textContent='Review budget plan';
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
    if(e.target.closest('[data-budget-form]')){state.changed=true;update(state,{validate:true});}
  });
  document.addEventListener('change',e=>{if(state && e.target.closest('[data-budget-form]')===state.form){state.changed=true;update(state,{validate:true});}});
  document.addEventListener('submit',e=>{
    if(!state || e.target!==state.form)return;
    if(state.approved){state.approved=false;return;}
    if(!update(state,{validate:true}) || !state.form.reportValidity()){
      e.preventDefault();e.stopImmediatePropagation();announce(state.root,'Review the highlighted fields before saving.');
      return;
    }
    const dialog=state.root.querySelector('[data-budget-review]');
    if(!dialog?.showModal)return;
    e.preventDefault();e.stopImmediatePropagation();
    const p=state.preview;
    dialog.querySelector('[data-budget-review-account]').textContent=money(p.total,p.currency);
    dialog.querySelector('[data-budget-review-period]').textContent=`${p.start} to ${p.end}`;
    dialog.querySelector('[data-budget-review-allocated]').textContent=`${money(p.allocated,p.currency)} · ${p.selected} campaigns`;
    dialog.querySelector('[data-budget-review-remaining]').textContent=money(p.unallocated,p.currency);
    const label=dialog.querySelector('[data-budget-review-remaining-label]');if(label)label.textContent=p.over?'Overallocated':'Unallocated';
    dialog.showModal();dialog.querySelector('[data-budget-review-confirm]').focus();
  },true);
  document.addEventListener('click',e=>{
    if(!state || !state.root.contains(e.target))return;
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
  // Round 1035: the plan may arrive in the Budgets page's own frame; initialize starts over each time, so it binds once.
  document.addEventListener('turbo:frame-load',e=>{if(e.target.id==='ws-content'||e.target.id==='budgets-main')initialize();});
  if(document.readyState!=='loading')initialize();
})();
