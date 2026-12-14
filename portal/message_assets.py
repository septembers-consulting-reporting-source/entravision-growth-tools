"""Evidence-backed asset diagnostics. Scores judge each line's role, not every role."""
import unicodedata
try:
    from . import optimization_engine as engine
except ImportError:
    import optimization_engine as engine

AXES=('business_fit','page_support','clarity','contribution')
ROLES={'offer','benefit','proof','action','brand','eligibility'}
SYSTEM=engine.SYSTEM+'''
Analyze EVERY supplied headline/description by its stable slot ID, without combining
or dropping duplicate copy. Score its own intended role, not whether each line does
all jobs. A brand headline need not contain proof or a CTA. Evaluate fit with saved
business context, support for this line's claims on the captured destination, clarity
and accuracy, and contribution to the asset set. Other assets may supply missing
roles but cannot repair a false claim. Pins constrain possible combinations; do not
claim a particular RSA combination was served or infer performance from semantics.
Return JSON within 9000 tokens:
{"assets":[{"id":"H1 or D1","role":"offer|benefit|proof|action|brand|eligibility",
"ratings":{"business_fit":0,"page_support":0,"clarity":0,"contribution":0},
"why":string,"context_fields":[string],"evidence_ids":[string],
"evidence_quotes":[{"id":"page","quote":string}],
"replacement":null OR {"text":string,"why":string,"context_fields":[string],
"evidence_ids":[string],"evidence_quotes":[{"id":"page","quote":string}]}}],
"set_findings":[{"kind":"missing_role|repetition|conflict|strength","asset_ids":["H1"],
"why":string,"context_fields":[string],"evidence_ids":[string],
"evidence_quotes":[{"id":"page","quote":string}]}]}
Ratings are whole numbers 0–10 or null for insufficient evidence. 0 contradicts;
1–3 major weakness; 4–6 material improvement; 7–8 strong; 9–10 no or minor observed
weakness. Explain all material deductions in why, naming the relevant axes. Do not
invent a numerical result for unknowns. One exact quoted page or ad excerpt is
required per reasoning object, alongside populated business context. Return 1–6
set_findings (strengths are acceptable when there is no gap), referencing the exact
slots involved. For a missing role, cite the relevant existing slots, not invented
assets. Avoid repetitions and unsupported claims in proposed replacements. Never
require every asset to cover every role. Headlines <=30 and descriptions <=90 Google
character units (wide CJK/fullwidth characters count twice); retain original intent
and pin compatibility. Replacement is an optional draft, not an observed fact and
not a guaranteed higher score. No publication instructions or performance claims.
'''

def units(text):return sum(2 if unicodedata.east_asian_width(c) in ('W','F') else 1 for c in text)

def slots(assets):
    out=[]
    for field,prefix,limit in [('headlines','H',30),('descriptions','D',90)]:
        values=assets.get(field,[])
        if not isinstance(values,list) or len(values)>(15 if field=='headlines' else 4):raise ValueError('Unexpected RSA asset count.')
        for i,a in enumerate(values):
            if not isinstance(a,dict) or not isinstance(a.get('text'),str) or not a['text'].strip():raise ValueError('Asset text is unavailable.')
            out.append({'id':prefix+str(i+1),'field':field,'index':i,'text':a['text'],'pinnedField':a.get('pinnedField') or '', 'limit':limit})
    if not out:raise ValueError('No ad assets to assess.')
    return out

def score(ratings):
    if not isinstance(ratings,dict) or set(ratings)!=set(AXES):raise ValueError('All four asset ratings required.')
    for n in ratings.values():
        if n is not None and (type(n) is not int or not 0<=n<=10):raise ValueError('Asset rating must be an integer 0–10 or null.')
    return (sum(ratings.values())*25+5)//10 if all(n is not None for n in ratings.values()) else None

def analyze(ctx,supplied,model,knowledge=None):
    """Round 132 (L24): knowledge is the reviewed findings message_match.build
    supplies (engine._knowledge shape); they travel beside the context and
    the evidence, and a reasoning object may cite them by knowledge_ids."""
    source=slots(supplied['ad'].get('assets') or {})
    payload={'analysis_kind':'message_match_assets','context':ctx,'assets':source,'evidence':supplied}
    if knowledge is not None:payload['knowledge']=[dict(k) for k in knowledge]
    knowledge_ids=[k['id'] for k in knowledge or []]
    raw=model(SYSTEM,payload)
    if not isinstance(raw,dict) or not isinstance(raw.get('assets'),list):raise ValueError('Asset analysis not returned.')
    items=raw['assets'];slot_ids={a['id'] for a in source}
    if len(items)!=len(source) or any(not isinstance(a,dict) for a in items) or {a.get('id') for a in items}!=slot_ids:raise ValueError('Every exact asset slot must be analyzed once.')
    by_id={a['id']:a for a in items}
    def grounded(a):
        d=engine.reasoning(a,ctx,supplied,knowledge=knowledge_ids);d['evidenceIds']=list(d.pop('evidence'));return d
    output=[]
    for a in source:
        item=by_id[a['id']]
        if item.get('role') not in ROLES:raise ValueError('Unknown asset role.')
        value=score(item.get('ratings'));replacement=item.get('replacement')
        if replacement is not None:
            if not isinstance(replacement,dict):raise ValueError('Replacement must be a draft object.')
            text=engine.text(replacement.get('text'),180)
            if units(text)>a['limit'] or '\n' in text or '\r' in text:raise ValueError('Replacement exceeds asset limits or contains line breaks.')
            if text==a['text']:raise ValueError('A replacement must differ from the original.')
            replacement={'text':text,**grounded(replacement)}
        output.append({**a,'role':item['role'],'ratings':item['ratings'],'score':value,**grounded(item),'replacement':replacement})
    findings=raw.get('set_findings')
    if not isinstance(findings,list) or not 1<=len(findings)<=6:raise ValueError('Provide 1–6 asset-set findings.')
    clean=[]
    for f in findings:
        if not isinstance(f,dict) or f.get('kind') not in ('missing_role','repetition','conflict','strength'):raise ValueError('Unknown asset-set finding.')
        refs=f.get('asset_ids')
        if not isinstance(refs,list) or not refs or any(x not in slot_ids for x in refs):raise ValueError('Asset-set finding references unknown slots.')
        clean.append({'kind':f['kind'],'asset_ids':list(dict.fromkeys(refs)),**grounded(f)})
    return {'version':'message-assets-1','assets':output,'setFindings':clean,
            'basis':'Role-aware message alignment, not observed asset performance. Four equally weighted dimensions, 25 points each. Unknown evidence withholds the total. The ad-level score is a separate journey assessment, not an average of these asset scores.'}
