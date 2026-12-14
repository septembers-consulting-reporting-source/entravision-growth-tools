(() => {
  if (window.septemberPacing) return;
  window.septemberPacing = true;
  const root = () => document.querySelector('.pc-workspace');
  function filter() {
    const r=root(); if(!r) return;
    const value=(s)=>(r.querySelector(s)?.value||'').toLowerCase();
    const q=value('[data-pc-search]'), p=value('[data-pc-platform]'), tone=value('[data-pc-tone]'), owner=value('[data-pc-owner]'), status=value('[data-pc-status]');
    let visible=0,total=0;
    r.querySelectorAll('[data-pc-platform-section]').forEach(section=>{
      section.hidden=!!p&&section.dataset.pcPlatformSection!==p;
      section.querySelectorAll('[data-pc-row]').forEach(row=>{
        const t=row.dataset.tone,s=row.dataset.status;
        const matchesStatus=!status||(status==='active'?['active','enabled'].includes(s):s===status);
        row.hidden=!(row.textContent.toLowerCase().includes(q)&&row.dataset.owner.toLowerCase().includes(owner)&&matchesStatus&&(!tone||(tone==='attention'?['warn','neg','muted'].includes(t):t===tone)));
        total++;if(!row.hidden&&!section.hidden)visible++;
      });
    });
    r.querySelectorAll('[data-pc-client]').forEach(client=>{
      // Search a loaded client's campaigns as well as its name; retain unopened clients.
      client.hidden=!!q&&!client.textContent.toLowerCase().includes(q)&&!!client.querySelector('[data-pc-row]');
    });
    const result=r.querySelector('[data-pc-results]');if(result)result.textContent=`${visible} of ${total} loaded pacing lines shown. ${r.querySelector('[data-pc-client]')?'Open a client to include its lines.':''}`;
  }
  document.addEventListener('input',e=>{if(e.target.closest('.pc-filters'))filter();});
  document.addEventListener('change',e=>{if(e.target.closest('.pc-filters'))filter();});
  document.addEventListener('toggle',e=>{
    if(!e.target.matches?.('[data-pc-client]')||!e.target.open)return;
    const frame=e.target.querySelector('[data-pc-src]');
    if(frame&&!frame.hasAttribute('src'))frame.setAttribute('src',frame.dataset.pcSrc);
  },true);
  let opener;
  document.addEventListener('click',e=>{
    const link=e.target.closest('[data-pc-budget]');
    if(link&&!e.metaKey&&!e.ctrlKey&&!e.shiftKey&&!e.altKey){
      const d=document.querySelector('[data-pc-dialog]');if(!d?.showModal)return;
      e.preventDefault();opener=link;d.querySelector('iframe').src=link.href;d.showModal();
    }
    if(e.target.closest('[data-pc-close]'))document.querySelector('[data-pc-dialog]')?.close();
  });
  document.addEventListener('close',e=>{
    if(!e.target.matches?.('[data-pc-dialog]'))return;
    e.target.querySelector('iframe').removeAttribute('src');opener?.focus();
    document.querySelectorAll('turbo-frame[id^="pace-"][src]').forEach(frame=>frame.reload?.());
  },true);
  document.addEventListener('turbo:before-cache',()=>document.querySelector('[data-pc-dialog][open]')?.close());
  document.addEventListener('turbo:load',filter);
  document.addEventListener('turbo:frame-load',filter);
  filter();
})();
