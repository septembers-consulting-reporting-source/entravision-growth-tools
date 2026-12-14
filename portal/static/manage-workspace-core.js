/* Pure presentation helpers. No provider calls and no ad-account mutations. */
(function(g){'use strict';
  const escape = v => String(v == null ? '' : v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function matches(row, rule) {
    const v=row[rule.field], q=rule.value;
    if(rule.op==='missing') return v==null || v==='';
    if(v==null || v==='') return false;
    if(rule.op==='contains')return String(v).toLowerCase().includes(String(q).toLowerCase());
    if(rule.op==='is')return String(v)===String(q);
    if(!Number.isFinite(Number(v)) || q==='' || !Number.isFinite(Number(q)))return false;
    return ({gt:(a,b)=>a>b,gte:(a,b)=>a>=b,eq:(a,b)=>a===b,lt:(a,b)=>a<b,lte:(a,b)=>a<=b})[rule.op]?.(Number(v),Number(q)) || false;
  }
  function filter(rows, rules=[], query='', mode='all') {
    return rows.filter(r=>(!query || Object.values(r).some(v=>typeof v!=='object' && String(v??'').toLowerCase().includes(query.toLowerCase()))) && (!rules.length || (mode==='any'?rules.some(x=>matches(r,x)):rules.every(x=>matches(r,x)))));
  }
  function sort(rows,key,dir=1){return rows.slice().sort((a,b)=>{if(a[key]==null)return b[key]==null?0:1;if(b[key]==null)return -1;return dir*(typeof a[key]==='number'&&typeof b[key]==='number'?a[key]-b[key]:String(a[key]).localeCompare(String(b[key]),undefined,{numeric:true}));});}
  function totals(rows){const sum=k=>rows.length && rows.every(r=>typeof r[k]==='number'&&Number.isFinite(r[k]))?rows.reduce((a,r)=>a+r[k],0):null;const cost=sum('cost'),conv=sum('conversions'),value=sum('conv_value');return {cost,conversions:conv,conv_value:value,cpa:cost!=null&&conv>0?cost/conv:null,roas:cost>0&&value!=null?value/cost:null};}
  function csv(rows,columns){const cell=v=>{let s=String(v??'');if(/^[\s]*[=+@-]/.test(s))s="'"+s;return '"'+s.replace(/"/g,'""')+'"';};return [columns.map(c=>cell(c.label)).join(','),...rows.map(r=>columns.map(c=>cell(r[c.key])).join(','))].join('\r\n');}
  function scenario(cost,conv,delta,efficiency){if(!(cost>0&&conv>0))return null;const nextCost=cost*(1+delta/100), nextCPA=cost/conv*(1+efficiency/100);return {cost:nextCost,cpa:nextCPA,conversions:nextCost/nextCPA};}
  const core={escape,matches,filter,sort,totals,csv,scenario};g.SeptemberWorkspaceCore=core;if(typeof module!=='undefined')module.exports=core;
})(typeof window!=='undefined'?window:globalThis);
