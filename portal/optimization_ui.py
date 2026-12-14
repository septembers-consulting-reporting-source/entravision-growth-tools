"""The optimization workbench: a surface a person can act on.

Round 74 (Jefe: "do not downgrade my product in any capacity"). The round 72
workbench rendered every answer as a JSON dump in a <pre> and painted itself in
hardcoded light mode colours. A negative keyword proposal carrying a blast
radius is not readable that way, and a proposal nobody can read is a proposal
nobody should approve.

This renders the answer instead: the recommendation, the reason with the context
values it rests on and the exact words it quoted, and, where there is one, the
proposal with what it would block and whether Google is already blocking it.
It uses the product's own tokens, so it follows the theme like every other page.

Nothing here applies anything. Approval runs through the existing review gate.
"""
HTML = '''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Optimization workbench</title>
<link rel="stylesheet" href="/static/base.css">
<style>
.wb{max-width:920px;margin:0 auto;padding:28px 20px 80px;color:var(--text)}
.wb .back{display:inline-block;font-size:12px;color:var(--accent);text-decoration:none;
  padding:6px 0 2px;margin-bottom:6px}
.wb .back:hover{text-decoration:underline}
.wb h1{font-size:30px;font-weight:580;letter-spacing:-1.1px;margin:10px 0 6px}
.wb .lede{color:var(--muted);font-size:13px;max-width:640px;margin-bottom:26px}
.wb section{background:var(--surface);border:1px solid var(--border,#DCE4ED);
  border-radius:12px;padding:22px;margin-bottom:16px}
.wb h2{font-size:15px;font-weight:620;letter-spacing:-.2px;margin:0 0 6px}
.wb section>p{font-size:12px;color:var(--muted);margin:0 0 14px;max-width:620px}
.wb label{display:grid;gap:6px;font-size:11px;color:var(--muted);margin-bottom:14px}
.wb input,.wb select,.wb textarea{font:inherit;box-sizing:border-box;width:100%;
  padding:10px;border:1px solid var(--border,#DCE4ED);border-radius:8px;
  background:var(--bg);color:var(--text);min-height:40px}
.wb textarea{min-height:110px;resize:vertical}
.wb .pair{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.wb button{font:inherit;cursor:pointer;background:var(--accent);color:#fff;border:0;
  border-radius:8px;padding:11px 16px;font-weight:560;min-height:42px}
.wb button:disabled{opacity:.5;cursor:not-allowed}
.wb .note{font-size:11px;color:var(--muted);margin-top:10px}
.wb .status{font-size:12px;margin-top:12px}
.rec{display:inline-block;font-size:10px;letter-spacing:.09em;text-transform:uppercase;
  font-weight:650;padding:5px 10px;border-radius:20px;border:1px solid var(--border,#DCE4ED);color:var(--muted)}
.rec.keep{color:var(--pos);border-color:var(--pos-bd,currentColor)}
.rec.negative{color:var(--neg);border-color:var(--neg-bd,currentColor)}
.rec.review{color:var(--warn);border-color:currentColor}
.res{border:1px solid var(--border,#DCE4ED);border-radius:12px;padding:20px;margin-bottom:14px;background:var(--surface)}
.res header{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;margin-bottom:12px}
.res .term{font-size:17px;font-weight:600;letter-spacing:-.3px;word-break:break-word}
.res .why{font-size:13px;line-height:1.55;margin:0 0 14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:2px;
  background:var(--border,#DCE4ED);border:1px solid var(--border,#DCE4ED);border-radius:9px;overflow:hidden;margin:14px 0}
.grid div{background:var(--surface);padding:12px 14px}
.grid dt{font-size:10px;color:var(--muted);letter-spacing:.05em;margin:0 0 5px}
.grid dd{margin:0;font-size:17px;font-weight:560;font-variant-numeric:tabular-nums;letter-spacing:-.4px}
.cite{font-size:11px;color:var(--muted);border-left:2px solid var(--border,#DCE4ED);padding:2px 0 2px 12px;margin:10px 0}
.cite b{color:var(--text);font-weight:600}
.prop{border:1px solid var(--border,#DCE4ED);border-radius:10px;padding:18px;margin-top:16px;background:var(--bg)}
.prop h3{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:0 0 12px;font-weight:650}
.kw{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:15px;font-weight:600;
  background:var(--surface);border:1px solid var(--border,#DCE4ED);border-radius:7px;padding:7px 11px;display:inline-block}
.mt{font-size:10px;letter-spacing:.08em;color:var(--muted);margin-left:8px}
.blast{margin-top:14px}
.blast .scroll{overflow-x:auto}
.blast table{width:100%;min-width:340px;border-collapse:collapse;font-size:12px;margin-top:9px}
.blast th{text-align:left;font-weight:500;color:var(--muted);font-size:10px;
  padding:7px 8px;border-bottom:1px solid var(--border,#DCE4ED)}
.blast td{padding:8px;border-bottom:1px solid var(--border,#DCE4ED);font-variant-numeric:tabular-nums}
.blast td:first-child{word-break:break-word}
.warnbox{border:1px solid var(--neg-bd,currentColor);color:var(--neg);border-radius:8px;
  padding:11px 13px;font-size:12px;margin-top:12px}
.okbox{border:1px solid var(--pos-bd,currentColor);color:var(--pos);border-radius:8px;
  padding:11px 13px;font-size:12px;margin-top:12px}
.unk{border:1px dashed var(--border,#DCE4ED);color:var(--muted);border-radius:8px;
  padding:11px 13px;font-size:12px;margin-top:12px}
.draft{border-top:1px solid var(--border,#DCE4ED);padding:14px 0 0;margin-top:14px}
.draft b{font-size:10px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}
.draft p{margin:6px 0 0;font-size:13px;white-space:pre-wrap}
.gate{font-size:11px;color:var(--muted);margin-top:14px;padding-top:12px;border-top:1px solid var(--border,#DCE4ED)}
@media(max-width:620px){.wb .pair{grid-template-columns:1fr}}
</style></head><body><div class="wb">
<a class="back" href="/c/{{slug}}/optimize">Back to Optimization</a>
<h1>Turn evidence into better messages.</h1>
<p class="lede">Two analyses over one saved business context. Every suggestion
stays a draft, and every negative keyword stays a proposal until a person
approves it.</p>

<section><h2>Landing page evidence</h2>
<p>Message Match needs the visible text from the ad's final URL. This is
recorded as text a person supplied, not as a verified capture of the page.</p>
<label>Exact ad final URL<input id="url" placeholder="https://"></label>
<label>Visible landing page text<textarea id="page"></textarea></label>
<button id="save">Save page evidence</button>
<p class="status" id="pageStatus" role="status"></p></section>

<section><h2>Run an analysis</h2>
<p>Thirty completed days in the account's own timezone. Nothing here changes
the account.</p>
<div class="pair">
<label>Tool<select id="tool">
<option value="search_terms">Search Term Analysis</option>
<option value="message_match">Message Match</option></select></label>
<label>Ad group ID<input id="group" inputmode="numeric"></label>
<label>Search term<input id="term"></label>
<label>Ad ID<input id="ad" inputmode="numeric"></label>
<label>PMax asset group ID<input id="assetgroup" inputmode="numeric"></label>
</div>
<button id="run">Analyze evidence</button>
<p class="status" id="status" role="status"></p></section>
<div id="results"></div></div>
<script>
const base='/c/'+{{slug|tojson}}+'/optimize',csrf={{csrf|tojson}};
const el=i=>document.getElementById(i);let pageId;
const cur={{currency|tojson}};
const money=v=>typeof v==='number'?v.toLocaleString(undefined,/^[A-Z]{3}$/.test(cur)?{style:'currency',currency:cur}:{maximumFractionDigits:2}):'--';
const num=v=>typeof v==='number'?v.toLocaleString(undefined,{maximumFractionDigits:2}):'--';
function node(tag,cls,txt){const n=document.createElement(tag);if(cls)n.className=cls;
  if(txt!==undefined&&txt!==null)n.textContent=txt;return n}
async function post(path,data){
  const r=await fetch(base+path,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:JSON.stringify(data)});
  /* Round 927: an answer that is not JSON (an error page, or the sign in page after a session ends) never claims the request did not complete. */
  let d;try{d=await r.json()}catch{d=undefined}
  if(!d||typeof d!=='object')throw Error('The answer could not be read. Reload the page to check before you try again.');
  if(!r.ok)throw Error(d.error||'The request did not complete.');return d}
el('save').onclick=async()=>{try{
  const d=await post('/page-evidence',{url:el('url').value,text:el('page').value});
  pageId=d.id;el('pageStatus').textContent='Saved. This page is now the evidence for Message Match.'}
  catch(e){el('pageStatus').textContent=e.message}};
function checkText(c){
  const pct=v=>typeof v==='number'?(v*100).toLocaleString(undefined,{maximumFractionDigits:1})+'%':'--';
  if(c.metric==='SPEND_NO_CONV')return 'Spent '+money(c.actual)+' with no conversions, at or over the '+money(c.target)+' target cost per conversion.';
  if(c.metric==='CPA')return 'Cost per conversion '+money(c.actual)+' is over the '+money(c.target)+' target.';
  if(c.metric==='CPC')return 'Average cost per click '+money(c.actual)+' is over the '+money(c.target)+' maximum.';
  if(c.metric==='CVR')return 'Conversion rate '+pct(c.actual)+' is under the '+pct(c.target)+' minimum.';
  return 'Outside a saved target.'}
function stat(label,value){const d=node('div');d.append(node('dt',null,label),node('dd',null,value));return d}
function blastPanel(blast){
  const box=node('div','blast');
  box.append(node('h3',null,'What else this would block'));
  const g=node('div','grid');
  g.append(stat('Other terms',num(blast.termsBlocked)),stat('Their cost',money(blast.cost)),
           stat('Their clicks',num(blast.clicks)),stat('Their conversions',num(blast.conversions)));
  box.append(g);
  if(blast.conversions>0)box.append(node('div','warnbox',
    'Those terms converted '+num(blast.conversions)+(blast.conversions===1?' time':' times')
    +' in this window. Adding this negative would have blocked them too.'));
  if(blast.examples&&blast.examples.length){
    const t=node('table'),head=t.insertRow();
    ['Term also blocked','Cost','Clicks','Conversions'].forEach(h=>{const th=document.createElement('th');th.textContent=h;head.append(th)});
    blast.examples.forEach(e=>{const r=t.insertRow();
      [e.term,money(e.cost),num(e.clicks),num(e.conversions)].forEach(v=>r.insertCell().textContent=v)});
    const wrap=node('div','scroll');wrap.append(t);box.append(wrap)}
  box.append(node('p','note',blast.scope));
  return box}
function proposalPanel(p){
  const box=node('div','prop');
  box.append(node('h3',null,'Proposed negative keyword'));
  const line=node('div');
  line.append(node('span','kw',p.negative.text),node('span','mt',p.negative.matchType+' at '+p.level));
  box.append(line);
  const basis=node('p','cite');
  basis.append(node('b',null,'Because '+p.basis.field+' says: '),document.createTextNode('"'+p.basis.quote+'"'));
  box.append(basis);
  const trig=node('p','cite');
  trig.append(node('b',null,'Conflicting words in the query: '),document.createTextNode('"'+p.trigger+'"'));
  box.append(trig);
  box.append(blastPanel(p.blastRadius));
  const s=p.accountState;
  box.append(node('div',s.state==='already_blocked'?'warnbox':s.state==='unknown'?'unk':'okbox',s.note));
  box.append(node('p','gate',p.note));
  return box}
function resultCard(row){
  const card=node('div','res'),head=node('header');
  const rec=row.recommendation||row.finding||row.reason||row.error||row.state;
  head.append(node('div','term',row.id||''),
              node('span','rec '+(rec==='Keep'?'keep':rec==='Propose negative'?'negative':'review'),rec));
  card.append(head);
  if(row.why)card.append(node('p','why',row.why));
  if(row.intent)card.append(node('p','cite','Read as: '+row.intent));
  const e=row.efficiency;
  if(e){const g=node('div','grid');
    g.append(stat('Cost',money(e.cost)),stat('Clicks',num(e.clicks)),
             stat('Conversions',num(e.conversions)),stat('Cost / conv.',e.cpa===null?'--':money(e.cpa)));
    card.append(g);
    /* Round 998 (O4): a row outside a saved target says so, including spend with no conversion. */
    (e.checks||[]).filter(c=>c&&c.outside_target).forEach(c=>card.append(node('div','warnbox',checkText(c))));
    if(e.cvr_waiting)card.append(node('p','note','Conversion rate is judged once a row has '
      +num(e.cvr_waiting.clicks_needed)+' clicks; this one has '+num(e.cvr_waiting.clicks)+'.'));
    if(e.state==='targets_not_configured')card.append(node('p','note',
      'No target CPA, max CPC or minimum conversion rate is saved, so these figures are not measured against anything yet.'));
    card.append(node('p','note',e.caution))}
  (row.evidence_quotes||[]).forEach(q=>{const c=node('p','cite');
    c.append(node('b',null,'Quoted from '+q.id+': '),document.createTextNode('"'+q.quote+'"'));card.append(c)});
  Object.entries(row.context||{}).forEach(([k,v])=>{const c=node('p','cite');
    c.append(node('b',null,k+': '),document.createTextNode(String(v)));card.append(c)});
  if(row.exclusion_check)card.append(node('div','unk',row.exclusion_check));
  if(row.negativeProposal)card.append(proposalPanel(row.negativeProposal));
  (row.drafts||[]).forEach(d=>{const box=node('div','draft');
    box.append(node('b',null,d.kind.replace('_',' ')),node('p',null,d.text),
               node('p','cite',d.why));card.append(box)});
  if(row.claim_review)card.append(node('p','gate',row.claim_review));
  return card}
el('run').onclick=async()=>{
  el('run').disabled=true;el('status').textContent='Reading the account and analyzing.';
  el('results').replaceChildren();
  try{
    const d=await post('/analyze',{tool:el('tool').value,adGroupId:el('group').value,
      adId:el('ad').value,assetGroupId:el('assetgroup').value,term:el('term').value,pageId});
    el('status').textContent=d.stale
      ? 'The business context changed after this ran. Run it again before acting on it.'
      : d.source?('Analysed '+d.source.start+' to '+d.source.end+', '+d.source.timezone+'.'):'';
    (d.results||[]).forEach(r=>el('results').append(resultCard(r)))}
  catch(e){el('status').textContent=e.message}
  finally{el('run').disabled=false}};
</script></body></html>'''
