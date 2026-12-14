"""A scoped, evidence-backed page change brief. No ad or website mutations.

Google diagnostics, document observations and model judgement remain separate.
Query evidence is ad-group context, never attributed to a particular RSA.
"""
import datetime as dt
import json
import re

try:
    from . import optimization_engine as engine, optimization_context as contexts, page_audit, message_assets
    from . import findings as F
except ImportError:
    import optimization_engine as engine, optimization_context as contexts, page_audit, message_assets
    import findings as F

# Round 132 (L24): build() reads this client's reviewed findings itself when
# its caller does not pass them (the /optimize/message-review route), from
# the tenant the saved context names (and the route's own slug, which must
# agree). A caller that passes knowledge (delivery_runtime.review) records
# its own citations; build records them only for the knowledge it read.
AUTO = object()
CITED_WHERE = 'optimization_analysis:message_review'

DIMENSIONS = ('promise', 'offer', 'proof', 'action')
SYSTEM = engine.SYSTEM + '''
You are producing a decision brief for a selected responsive search ad and its page.
RSA assets are possible combinations, not a transcript of an impression. Search terms
and keywords are AD GROUP context, not proof this ad served those queries. Compare
meaning, not literal phrase coverage. Multiple URLs and missing exact phrases alone
do not prove a problem. Do not turn correlation or low Quality Score into a cause.
You have raw HTML-derived observations, not a rendered screenshot, device test,
performance test, tracking test or evidence of causality. Do not predict Google Quality Score.
Assess Message Match using the rubric below; the server calculates the total.
Produce an implementable page outline with supporting reasons and a controlled test.
Use only approved claims. If proof is missing, ask for it rather than inventing it.
Return concise JSON within 3500 output tokens using this schema:
{
 "summary": string,
 "dimensions": [{"key":"promise|offer|proof|action", "status":"aligned|gap|unknown", "rating":integer_or_null,
   "why":string,"context_fields":[string],"evidence_ids":[string],
   "evidence_quotes":[{"id":string,"quote":string}]}],
 "findings": [{"id":"f1", "title":string,"priority":"high|medium|low",
   "why":string,"context_fields":[string],"evidence_ids":[string],
   "evidence_quotes":[{"id":string,"quote":string}]}],
 "sections": [{"name":string,"finding_ids":["f1"],"headline":string,
   "body":string,"cta":string,"proof_needed":string}],
 "experiment": {"hypothesis":string,"primary_metric":string,
   "guardrails":[string],"implementation_checks":[string]}
}
For each dimension provide an integer rating 0–10, or null for unknown evidence.
0 = observed contradiction; 1–3 = major mismatch; 4–6 = partial alignment with a
material gap; 7–8 = strong alignment with specific minor improvements; 9–10 =
very strong alignment, with 10 reserved for no observed gap in this dimension.
Use aligned for ratings 7–10, gap for 0–6, unknown only with null. Do not infer a
gap solely from missing excerpt content. Every rating needs exact evidence and
business context in why. Explain deductions and strengths; do not use clicks,
conversions or Google Quality Score to inflate this semantic alignment rating.
Promise (35 points): ad promise and customer intent match the opening page message.
Offer (25): the actual product/service, eligibility and terms fit the approved offer.
Proof (20): claims/objections have relevant, approved supporting evidence.
Action (20): next step/CTA is coherent with the ad and client's conversion goal.
The score assesses captured current content, never the unimplemented draft.
Include all four dimensions, 1 to 5 findings, 3 to 6 ordered sections (hero,
offer details, evidence/objections, action as appropriate). Findings may be strengths
to preserve or questions to test. Label proposed copy as a proposal, not an observed
quote. Each section must refer to a finding. Specify conversion lag, tracking QA,
one primary change, a control, and avoiding concurrent ad edits in test checks.
No promised improvement, significance threshold or test duration without a design.
'''


SCORE_VERSION = 'message-match-1'
SCORE_WEIGHTS = {'promise':35, 'offer':25, 'proof':20, 'action':20}

def score_band(value):
    if type(value) is not int or not 0<=value<=100:raise ValueError('Score must be an integer from 0 to 100.')
    return 'Needs optimization' if value<75 else 'Good match' if value<=85 else 'Great match' if value<=95 else 'Excellent match'

def assessment(dimensions):
    """Deterministic total of model-assessed, evidence-validated ordinal ratings.
    Missing ratings on historical reviews do not acquire invented numerical scores.
    """
    if len(dimensions)!=4 or {d.get('key') for d in dimensions}!=set(SCORE_WEIGHTS):
        raise ValueError('Four unique score dimensions required.')
    parts=[];total_tenths=0;known=0
    for d in dimensions:
        weight=SCORE_WEIGHTS[d['key']];rating=d.get('rating')
        if rating is not None:
            if type(rating) is not int or not 0<=rating<=10:raise ValueError('Dimension rating must be an integer 0–10.')
            if d['status']!=('aligned' if rating>=7 else 'gap'):raise ValueError('Dimension rating contradicts its verdict.')
            known+=weight;total_tenths+=weight*rating
        parts.append({'key':d['key'],'weight':weight,'rating':rating,
                      'earned':weight*rating/10 if rating is not None else None,
                      'deduction':weight*(10-rating)/10 if rating is not None else None,
                      'why':d['why'],'context':d.get('context',{}),
                      'evidence_quotes':d.get('evidence_quotes',[])})
    value=(total_tenths+5)//10 if known==100 else None
    return {'version':SCORE_VERSION,'state':'scored' if value is not None else 'needs_evidence',
            'value':value,'outOf':100,'band':score_band(value) if value is not None else 'Needs evidence',
            'coverageWeight':known,'components':parts,
            'basis':'AI-assessed current ad/page alignment against saved business context. Not Google Quality Score or predicted conversion performance.',
            'formula':'Sum(weight × rating / 10), rounded once to the nearest whole point, half up. Unknown dimensions withhold the total.'}


def evidence(read, group, ad, source):
    """Exact IDs are validated before GAQL; each report retains its grain."""
    if not all(re.fullmatch(r'[0-9]{1,20}', str(x)) for x in (group, ad)):
        raise ValueError('Select a valid ad and ad group.')
    start = str(dt.date.fromisoformat(source['start']))
    end = str(dt.date.fromisoformat(source['end']))
    if start > end:
        raise ValueError('Date window is reversed.')
    where = f" WHERE segments.date BETWEEN '{start}' AND '{end}' AND ad_group.id = {group}"
    metrics = read('SELECT metrics.cost_micros, metrics.clicks, metrics.conversions, '
                   'metrics.conversions_value FROM ad_group_ad' + where +
                   f' AND ad_group_ad.ad.id = {ad}')
    if len(metrics) > 1:
        raise ValueError('The ad metrics were not returned at the expected grain.')
    totals = (metrics[0].get('metrics') or {}) if metrics else {}
    def number(key, divisor=1):
        raw = totals.get(key)
        try:n = engine.number(float(raw)) if raw is not None and not isinstance(raw,bool) else None
        except (ValueError,TypeError):n = None
        return n / divisor if n is not None else None
    out = {'adMetrics': {'cost':number('costMicros', 1e6), 'clicks':number('clicks'),
                        'conversions':number('conversions'), 'value':number('conversionsValue')},
           'queries':[], 'keywords':[], 'unavailable':[]}
    try:
        rows = read('SELECT search_term_view.search_term, segments.keyword.info.text, '
                    'segments.keyword.info.match_type, metrics.cost_micros, metrics.clicks, '
                    'metrics.conversions FROM search_term_view' + where +
                    ' ORDER BY metrics.cost_micros DESC LIMIT 51')
        out['queries'] = [{'term':(r.get('searchTermView') or {}).get('searchTerm',''),
            'keyword':((r.get('segments') or {}).get('keyword') or {}).get('info',{}),
            'metrics':r.get('metrics') or {}} for r in rows[:50]]
        out['queriesCapped'] = len(rows) > 50
    except Exception as exc:
        out['unavailable'].append('Query context unavailable: '+type(exc).__name__)
    try:
        rows = read('SELECT ad_group_criterion.criterion_id, ad_group_criterion.keyword.text, '
                    'ad_group_criterion.quality_info.quality_score, '
                    'ad_group_criterion.quality_info.creative_quality_score, '
                    'ad_group_criterion.quality_info.post_click_quality_score, '
                    'ad_group_criterion.quality_info.search_predicted_ctr '
                    'FROM ad_group_criterion '
                    f"WHERE ad_group.id = {group} AND ad_group_criterion.type = KEYWORD "
                    "AND ad_group_criterion.negative = FALSE AND ad_group_criterion.status != REMOVED LIMIT 501")
        out['keywords'] = [{'id':str(r['adGroupCriterion'].get('criterionId','')),
            'keyword':(r['adGroupCriterion'].get('keyword') or {}).get('text',''),
            'quality':r['adGroupCriterion'].get('qualityInfo') or {}} for r in rows[:500]]
        out['keywordsCapped'] = len(rows) > 500
    except Exception as exc:
        out['unavailable'].append('Keyword diagnostics unavailable: '+type(exc).__name__)
    out['queryBasis'] = 'Highest-cost 50 reported query/keyword rows in this ad group and date window. Not ad-level attribution; Google may withhold queries.'
    out['qualityBasis'] = 'Current keyword diagnostics in the selected ad group, read now. Not a page score, not historical for the selected window, and not proof this ad caused the rating.'
    return out


def _tenant(held):
    """The client this review is for: the slug the saved context names, and
    the route's own slug when there is a request (they must agree, or no
    knowledge is read at all)."""
    slug = str((held or {}).get('slug') or '')
    try:
        from flask import has_request_context, request
        if has_request_context():
            viewed = str((request.view_args or {}).get('slug') or '')
            if slug and viewed and viewed != slug:
                return ''
            slug = slug or viewed
    except ImportError:  # pragma: no cover - flask is always there in the portal
        pass
    return slug


def _scoped(items, groups, campaigns):
    """A finding scoped to campaigns alone is left out when this ad's campaign
    is not known (findings.for_prompt passes it when the request names no
    campaign, which could be another campaign's finding)."""
    out = []
    for i in items or []:
        mine = i.get('applies_to') or {}
        if not campaigns and mine.get('campaign_ids') and not mine.get('ad_group_ids'):
            continue
        out.append(i)
    return out


def knowledge_for(db, slug, held, source, ad):
    """Round 132 (L24): the reviewed findings a Message Match review reads:
    this client's, usable now (status, expiry, contest, premises), scoped to
    the ad's ad group and campaign (findings.context_for)."""
    groups = [str(ad.get('adGroupId'))] if ad.get('adGroupId') else []
    campaigns = [str(ad.get('campaignId'))] if ad.get('campaignId') else []
    try:
        from zoneinfo import ZoneInfo
        today = dt.datetime.now(ZoneInfo(source['timezone'])).date()
    except Exception:
        today = dt.date.today()
    scope = {}
    if groups:
        scope['ad_group_ids'] = groups
    if campaigns:
        scope['campaign_ids'] = campaigns
    got = F.context_for(db, slug, tool='message_match', scope=scope, today=today, premises=F.premises_of(held))
    if got.get('state') == 'complete':
        kept = _scoped(got.get('items'), groups, campaigns)
        if len(kept) != len(got.get('items') or []):
            got = dict(got, items=kept, fingerprint=F.fingerprint(kept))
    return got


def _auto_knowledge(held, source, ad):
    """(slug, db, knowledge) for a caller that passed none; knowledge is None
    when the tenant is not known (then the payload is exactly as before)."""
    slug = _tenant(held)
    if not slug:
        return '', None, None
    try:
        try:
            from . import studio_host as sh
        except ImportError:
            import studio_host as sh
        db = sh._db()
    except Exception:
        return slug, None, {'items': [], 'fingerprint': 'unavailable', 'state': 'unavailable',
                            'tool': 'message_match'}
    return slug, db, knowledge_for(db, slug, held, source, ad)


def _cited(*groups):
    out = []
    for group in groups:
        for item in group or []:
            for obj in (item, (item or {}).get('replacement') or {}):
                for kid in (obj or {}).get('knowledge_ids') or []:
                    if kid not in out:
                        out.append(kid)
    return out


def build(held, source, ad, page, account, model, knowledge=AUTO):
    """Round 132 (L24): knowledge is findings.context_for(...) for this
    client and ad (delivery_runtime.review passes it); left out, build reads
    it for the tenant the saved context names and records what it cites.
    The findings travel beside the context and the evidence; a reasoning
    object may cite them (knowledge_ids, checked against what was supplied);
    the result keeps knowledgeUsed and knowledgeCited, and its inputHash
    includes the knowledge fingerprint. A finding is never evidence, never
    business context and never a score."""
    tenant, tenant_db = '', None
    if knowledge is AUTO:
        tenant, tenant_db, knowledge = _auto_knowledge(held, source, ad)
    supplied_knowledge = engine._knowledge(knowledge) if knowledge is not None else None
    knowledge_ids = [k['id'] for k in supplied_knowledge or []]
    if not page.get('html') or not page.get('text') or page.get('truncated'):
        raise ValueError('A complete server-captured HTML page is required. The fetch may not contain client-rendered content.')
    if not page.get('observed_at') and not page.get('fetched_at'):
        raise ValueError('The page capture needs a timestamp.')
    frozen = contexts.run_input('congruence', held, [ad, page, account], source)
    ctx = frozen['context']
    inventory = page_audit.inventory(page['html'], page['url'])
    # Compact inputs limit per-run cost and keep quotations auditable.
    compact_inventory = {k:(v[:60] if isinstance(v,list) else v) for k,v in inventory.items()}
    supplied = {'ad':ad, 'page': {'url':page['url'], 'text':page['text'][:48000],
                'final_url':page.get('final_url',page['url']), 'hash':page.get('hash'),
                'redirects':page.get('redirects',[]), 'status':page.get('status'),
                'excerpt':len(page['text'])>48000,
                'observed_at':page.get('observed_at') or page['fetched_at']},
                'queries':account['queries'], 'keywords':account['keywords'][:50],
                'inventory':compact_inventory}
    supplied['coverage'] = 'Page text capped at 48,000 characters; inventory lists at 60; keyword model context at 50. Absence from an excerpt is not absence from the page.'
    if len(json.dumps(supplied)) > 180000:
        raise ValueError('This page exceeds the review evidence budget. Review a focused destination.')
    def grounded(item):
        reason = engine.reasoning(item,ctx,supplied,knowledge=knowledge_ids)
        # Preserve references and exact quotes without duplicating large page
        # snapshots in every finding and exceeding Firestore document limits.
        reason['evidenceIds'] = list(reason.pop('evidence'))
        return reason
    request = {'analysis_kind':'message_match_build', 'context':ctx, 'source':source, 'evidence':supplied}
    if supplied_knowledge is not None:
        # Beside the context and the evidence, never inside either.
        request['knowledge'] = [dict(k) for k in supplied_knowledge]
    raw = model(SYSTEM, request)
    if not isinstance(raw, dict):
        raise ValueError('The model did not return a review object.')
    dimensions = raw.get('dimensions')
    if not isinstance(dimensions,list) or len(dimensions)!=4 or {d.get('key') for d in dimensions if isinstance(d,dict)} != set(DIMENSIONS):
        raise ValueError('The review must evaluate all four dimensions.')
    dims=[]
    for d in dimensions:
        if d.get('status') not in ('aligned','gap','unknown'):
            raise ValueError('Unknown dimension verdict.')
        if 'rating' not in d:raise ValueError('Every new dimension needs a rating or explicit null.')
        rating=d['rating']
        if d['status']=='unknown' and rating is not None:raise ValueError('Unknown evidence cannot have a numeric rating.')
        if d['status']!='unknown' and rating is None:raise ValueError('Known alignment needs a rubric rating.')
        dims.append(dict(key=d['key'], status=d['status'], rating=rating, **grounded(d)))
    score=assessment(dims)
    findings=raw.get('findings')
    if not isinstance(findings,list) or not 1<=len(findings)<=5:
        raise ValueError('A review needs 1 to 5 grounded findings.')
    clean=[]; ids=set()
    for f in findings:
        key=f.get('id') if isinstance(f,dict) else None
        if not isinstance(key,str) or not re.fullmatch(r'f[1-9][0-9]?',key) or key in ids:
            raise ValueError('Findings need unique IDs.')
        ids.add(key)
        if f.get('priority') not in ('high','medium','low'):
            raise ValueError('Unknown review priority.')
        clean.append(dict(id=key,title=engine.text(f.get('title'),200),priority=f['priority'],
                          **grounded(f)))
    sections=raw.get('sections')
    if not isinstance(sections,list) or not 3<=len(sections)<=6:
        raise ValueError('The page proposal needs 3 to 6 ordered sections.')
    outline=[]
    for s in sections:
        refs=s.get('finding_ids') if isinstance(s,dict) else None
        if not isinstance(refs,list) or not refs or any(x not in ids for x in refs):
            raise ValueError('Every proposed section must trace to a finding.')
        outline.append({**{k:engine.text(s.get(k),2000) for k in ('name','headline','body')},
                        'finding_ids':list(dict.fromkeys(refs)),
                        'cta':engine.text(s['cta'],120) if s.get('cta') else '',
                        'proof_needed':engine.text(s['proof_needed'],1200) if s.get('proof_needed') else ''})
    experiment=raw.get('experiment') or {}
    test={k:engine.text(experiment.get(k),1200) for k in ('hypothesis','primary_metric')}
    for key in ('guardrails','implementation_checks'):
        items=experiment.get(key)
        if not isinstance(items,list) or not 2<=len(items)<=8:
            raise ValueError('Test design requires checks and guardrails.')
        test[key]=[engine.text(x,600) for x in items]
    # Fixed requirements cannot be omitted by a model response.
    test.update(goal=ctx['conversion_goal'],state='proposal_requires_measurement_design',
        required=['Keep the current page as control; change one primary hypothesis.',
                  'Verify conversion tracking and consent on both versions before launch.',
                  'Define primary metric, minimum detectable effect and required sample with an analyst.',
                  'Allow conversion lag; avoid concurrent ad or bid changes.',
                  'Do not stop early because one variant temporarily leads.'])
    asset_analysis=message_assets.analyze(ctx,supplied,model,knowledge=supplied_knowledge)
    out = {'assetAnalysis':asset_analysis,'state':'complete','summary':engine.text(raw.get('summary'),2000),
        'messageMatchScore':score,'dimensions':dims,'findings':clean,'sections':outline,'experiment':test,
        'account':account,'ad':ad,'page':supplied['page'],'inventory':compact_inventory,
        'coverage':supplied['coverage'],
        'contextVersion':held['version'],'source':source,'inputHash':frozen['input_hash'],
        'draftStatus':'Proposed copy. Verify facts and claims before implementation.',
        'limitations':['HTML evidence only. Mobile layout, interaction, speed and conversion tracking were not tested.',
                      'Query context belongs to the ad group, not a served RSA combination.',
                      'No uplift or future Google Quality Score is predicted.'],
        'writes':[]}
    if supplied_knowledge is not None:
        fp = str((knowledge or {}).get('fingerprint') or '')
        out['knowledgeUsed'] = [{k: item[k] for k in ('id', 'claim', 'status', 'revision')}
                                for item in supplied_knowledge]
        out['knowledgeCited'] = _cited(dims, clean, asset_analysis.get('assets'), asset_analysis.get('setFindings'))
        out['knowledgeFingerprint'] = fp
        out['knowledgeState'] = str((knowledge or {}).get('state') or 'complete')
        # The same ad and page with other knowledge is another input.
        out['inputHash'] = engine.digest([frozen['input_hash'], 'knowledge', fp])
        if tenant and tenant_db is not None:
            at = dt.datetime.now(dt.timezone.utc).isoformat()
            for fid in out['knowledgeCited']:
                F.record_citation(tenant_db, tenant, fid, where=CITED_WHERE,
                                  rec_id=f"journey:{ad.get('adGroupId')}:{ad.get('adId')}", at=at)
    return out


def worker_note() -> str:
    """Round 124 (Codex's full circle build, L40): queued reviews and outcome
    measurements run on the portal's ten minute tick only when the worker is
    switched on (SEPT_MESSAGE_WORKER_ENABLED in deploy.env). Off, the page
    says so before anyone queues work that would not run."""
    import os
    if os.environ.get("SEPT_MESSAGE_WORKER_ENABLED") == "1":
        return ""
    return ('<p class="ml-setup" role="note"><b>Setup incomplete:</b> queued reviews and outcome measurements run '
            'on the platform\'s scheduled worker, which is switched off (SEPT_MESSAGE_WORKER_ENABLED), so queueing '
            'is refused until it is on.</p>')


def markup():
    return worker_note() + '''<section class="message-lab" id="message-lab" aria-label="Message Match workspace">
    <div class="ml-hero"><div><div class="eyebrow">MESSAGE MATCH / CONVERSION DESIGN</div>
    <h2>The promise gets the click.<br>The page has to deliver.</h2>
    <p>Connect intent, ad and experience. Turn each finding into a page your team can build and a hypothesis you can test.</p></div>
    <div class="ml-loop"><span>01 &nbsp; Understand intent</span><span>02 &nbsp; Find the disconnect</span><span>03 &nbsp; Design the change</span><span>04 &nbsp; Test the outcome</span></div></div>
    <div class="ml-scope"><div class="ml-heading"><div><small>01 / CHOOSE YOUR SCOPE</small><h3>All campaigns. Or just the ads that matter.</h3></div><div class="ml-actions"><button id="ml-saved" class="button">Open saved work</button><button id="ml-load" class="button">Load ads</button></div><button id="ml-more" class="button" hidden>Load next inventory page</button></div>
    <div class="ml-filters"><label>Campaign<select id="ml-campaign"><option value="">All campaigns</option></select></label>
    <label>Ad group<select id="ml-group"><option value="">All ad groups</option></select></label>
    <label>Ad status<select id="ml-status"><option value="">Enabled + paused</option><option>ENABLED</option><option>PAUSED</option></select></label>
    <label>Find an ad<input id="ml-search" type="search" placeholder="Ad name or destination"></label></div>
    <div id="ml-inventory"><p>Load the account to select your ads. Search responsive ads are supported here; PMax stays in the asset-group copy workspace below.</p></div>
    <div class="ml-selection"><span id="ml-count">0 selected</span><button class="button" id="ml-all">Select visible ads</button><button class="button" id="ml-clear">Clear</button><button class="button primary" id="ml-run" disabled>Queue selected reviews →</button><button class="button" id="ml-stop" hidden>Stop after current ad</button></div>
    <p id="ml-status-line" role="status" aria-live="polite">Reviews use the dashboard date window and your saved business context. Up to 5,000 ads per durable batch. Processing continues after this browser closes.</p></div>
    <section id="ml-bulk" class="ml-bulk" aria-label="Scored Message Match results"></section><section id="delivery-center" aria-label="Delivery workspace"></section><div id="ml-results"></div></section>'''
