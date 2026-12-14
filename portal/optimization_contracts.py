"""Pure orchestration for two separate tools. Caller owns auth, jobs and storage.

Injected model callbacks must return parsed JSON. This module never calls Ads
mutations, fetches a URL, or treats model output as an authorized decision.
"""
from difflib import SequenceMatcher
from math import isfinite

def generation_needed(score, green=80, yellow=69, generate_yellow=False):
    if isinstance(score,bool) or not isinstance(score,(int,float)) or not isfinite(score) or not 0<=score<=100:
        raise ValueError('Score must be a finite number from 0 to 100')
    if not 0<=yellow<green<=100:
        raise ValueError('Thresholds must satisfy 0 <= yellow < green <= 100')
    return score<yellow or (score<green and generate_yellow)

def validate_copy(items, campaign_type, current=()):
    allowed={'headline':30,'description':90,'landing_page':None}
    if campaign_type=='PMAX': allowed['long_headline']=90
    seen=set();out=[]
    for item in items:
        kind=item.get('type');text=item.get('text');why=item.get('rationale')
        text=text.strip() if isinstance(text,str) else ''
        issues=[]
        if kind not in allowed: issues.append('Unsupported recommendation type')
        if not text or not isinstance(why,str) or not why.strip(): issues.append('Text and rationale are required')
        limit=allowed.get(kind)
        if limit and len(text)>limit: issues.append(f'Exceeds {limit} characters')
        norm=text.casefold()
        if norm in seen: issues.append('Duplicate recommendation')
        seen.add(norm)
        if any(SequenceMatcher(None,norm,str(x).casefold()).ratio()>=.8 for x in current): issues.append('Insufficient novelty; review similarity')
        if any(x in norm for x in ('insert headline','your text','placeholder')): issues.append('Placeholder text')
        out.append({**item,'text':text,'validation':'Invalid' if issues else 'Valid','issues':issues})
    return out

def run_congruence(inputs, score_call, generate_call, emit=lambda stage:None):
    if not inputs.get('context_version') or not inputs.get('context'):
        raise ValueError('Versioned business context is required')
    page=inputs.get('landing_page') or {}
    if not page.get('snapshot_id') or page.get('render_status')!='Success' or not page.get('visible_text','').strip():
        raise ValueError('A linked successful rendered landing-page snapshot is required')
    if inputs.get('campaign_type') not in ('SEARCH','PMAX','CALL'):
        raise ValueError('Unsupported campaign type')
    emit('SCORING');diagnosis=score_call(inputs)
    score=diagnosis.get('congruence_score')
    policy=inputs.get('policy',{})
    generate=generation_needed(score,policy.get('green',80),policy.get('yellow',69),policy.get('generate_yellow',False))
    if not diagnosis.get('primary_finding') or not isinstance(diagnosis.get('supporting_signals'),list):
        raise ValueError('Diagnostic finding and supporting signals are required')
    items=[]
    if generate:
        cap=policy.get('attempts',3)
        if not isinstance(cap,int) or isinstance(cap,bool) or not 1<=cap<=5: raise ValueError('Attempts must be 1–5')
        failures=[]
        accepted=[]
        for attempt in range(cap):
            emit('GENERATING');candidates=generate_call(inputs,diagnosis,failures)
            if not isinstance(candidates,list) or not candidates: raise ValueError('Generation returned no recommendations')
            emit('VALIDATING')
            items=validate_copy(accepted+candidates,inputs['campaign_type'],inputs.get('current_copy',[]))
            accepted=[x for x in items if x['validation']=='Valid']
            failures=[x for x in items if x['validation']=='Invalid']
            if not failures: break
    emit('COMPLETED')
    return {'tool':'congruence','diagnosis':diagnosis,'recommendations':items,
            'generation_skipped':not generate,'context_version':inputs['context_version'],
            'snapshot_id':page['snapshot_id'],'requires_review':True}

def validate_search_term(result):
    if result.get('action') not in ('Keep','Negate'): raise ValueError('Action must be Keep or Negate')
    if not isinstance(result.get('reasoning'),str) or not result['reasoning'].strip(): raise ValueError('Reasoning required')
    for field in ('is_inefficient','expansion_opportunity','triggered_by_broad'):
        if result.get(field) not in ('Yes','No'): raise ValueError(f'Invalid {field}')
    if result.get('query_type') not in ('Brand','Competitor','Generic'): raise ValueError('Invalid query type')
    if result.get('search_intent') not in ('Navigational','Informational','Commercial','Transactional'): raise ValueError('Invalid intent')
    score=result.get('search_intent_score')
    if isinstance(score,bool) or not isinstance(score,(int,float)) or not isfinite(score) or not 1<=score<=10: raise ValueError('Intent score must be 1–10')
    if result.get('suggested_negative') is not None and not isinstance(result['suggested_negative'],str): raise ValueError('Invalid negative')
    return {**result,'tool':'search_terms','inference_fields':['query_type','search_intent','search_intent_score','triggered_by_broad'],'requires_review':True}
