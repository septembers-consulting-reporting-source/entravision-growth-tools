"""Round 69 host adapter. Register under the existing /c studio blueprint.

Runs are small synchronous batches (one row) so there is no in-process queue
that falsely survives a container restart. The UI can submit subsequent rows.
"""
import datetime as dt
import hashlib
import re
import uuid
from zoneinfo import ZoneInfo

try:
    from . import optimization_engine as engine, optimization_context as contexts, optimization_provider
except ImportError:
    import optimization_engine as engine, optimization_context as contexts, optimization_provider

def make_blueprint(host, db=None, model=None):
    from flask import Blueprint, jsonify, request, render_template_string
    from werkzeug.exceptions import BadRequest, NotFound, Conflict
    try:
        from .studio_host import _db, _gads_search, _account_id
    except ImportError:
        from studio_host import _db, _gads_search, _account_id
    bp=Blueprint('optimization_engines',__name__)
    model=model or optimization_provider.generate
    @bp.errorhandler(ValueError)
    def invalid(exc):return jsonify({'state':'unavailable','error':str(exc)}),400
    def store():return db if db is not None else _db()
    def auth(slug,write=False):
        actor=host.authorize(slug,write=write)
        if write:host.verify_csrf(request)
        return actor
    def body():
        if request.content_length and request.content_length>100000:raise BadRequest('Request too large.')
        value=request.get_json()
        if not isinstance(value,dict):raise BadRequest('JSON object required.')
        return value
    def base(slug,actor):
        # Both tenant and person isolate analysis outputs.
        person=hashlib.sha256(actor.encode()).hexdigest()
        return store().collection('optimization_runs').document(slug).collection(person)
    def identifier(value):
        value=str(value or '')
        if not value.isdigit() or len(value)>20:raise BadRequest('Numeric Google resource ID required.')
        return value
    def period(client):
        try:
            rows=_gads_search(client,'SELECT customer.time_zone FROM customer LIMIT 1',timeout=(4,20))
            zone=rows[0]['customer']['timeZone']
            end=dt.datetime.now(ZoneInfo(zone)).date()-dt.timedelta(days=1)
        except Exception as exc:
            raise ValueError('Account timezone unavailable; no model call was made.') from exc
        return str(end-dt.timedelta(days=29)),str(end),zone

    def account_negatives(client, group, campaign):
        """Every negative keyword that could block a query in this ad group.

        Round 74. The business context's negatives field is what a person typed
        about the business. This is what Google is actually blocking, which is a
        different thing and the one a proposal has to be measured against.

        Three places hold them: the ad group, its campaign, and the shared lists
        attached to that campaign. If ANY of the three cannot be read the answer
        is None, meaning unknown. An unavailable read is not an empty one, and
        reporting "nothing blocks this" because a query errored is how a person
        is told to add a negative that is already there.
        """
        if not campaign:
            return None
        held=[]
        try:
            for row in _gads_search(client,
                    'SELECT ad_group_criterion.keyword.text, '
                    'ad_group_criterion.keyword.match_type FROM ad_group_criterion '
                    f'WHERE ad_group.id = {group} AND ad_group_criterion.negative = TRUE '
                    "AND ad_group_criterion.type = 'KEYWORD' LIMIT 2000",timeout=(4,20)):
                word=(row.get('adGroupCriterion') or {}).get('keyword') or {}
                held.append({'text':word.get('text'),'matchType':word.get('matchType'),
                             'level':'ad group'})
            for row in _gads_search(client,
                    'SELECT campaign_criterion.keyword.text, '
                    'campaign_criterion.keyword.match_type FROM campaign_criterion '
                    f'WHERE campaign.id = {campaign} AND campaign_criterion.negative = TRUE '
                    "AND campaign_criterion.type = 'KEYWORD' LIMIT 2000",timeout=(4,20)):
                word=(row.get('campaignCriterion') or {}).get('keyword') or {}
                held.append({'text':word.get('text'),'matchType':word.get('matchType'),
                             'level':'campaign'})
            sets=[str((r.get('sharedSet') or {}).get('id') or '')
                  for r in _gads_search(client,'SELECT shared_set.id FROM campaign_shared_set '
                      f'WHERE campaign.id = {campaign} LIMIT 100',timeout=(4,20))]
            sets=[x for x in sets if x.isdigit()]
            if sets:
                for row in _gads_search(client,
                        'SELECT shared_set.name, shared_criterion.keyword.text, '
                        'shared_criterion.keyword.match_type FROM shared_criterion '
                        f"WHERE shared_set.id IN ({','.join(sets)}) LIMIT 5000",timeout=(4,20)):
                    word=(row.get('sharedCriterion') or {}).get('keyword') or {}
                    held.append({'text':word.get('text'),'matchType':word.get('matchType'),
                                 'level':'list',
                                 'list':(row.get('sharedSet') or {}).get('name')})
        except Exception:
            return None
        return [n for n in held if n.get('text')]


    @bp.get('/<slug>/optimize/tools')
    def tools_page(slug):
        actor=auth(slug)
        try:
            from .optimization_ui import HTML
        except ImportError:
            from optimization_ui import HTML
        # Round 132: the Google Ads account's own currency (its rows, else
        # its record); never a hard coded one (plain numbers without it).
        find=getattr(host,'_gads_currency',None)
        try:cur=str(find(slug) if find else '').strip().upper()
        except Exception:cur=''
        return render_template_string(HTML, slug=slug, csrf=host._mark_sign(slug,actor),
                                      currency=cur if re.fullmatch(r'[A-Z]{3}',cur) else '')

    @bp.post('/<slug>/optimize/analyze')
    def run(slug):
        actor=auth(slug,True); payload=body()
        tool=payload.get('tool')
        if tool not in ('search_terms','message_match'):raise BadRequest('Unknown tool.')
        held=contexts.read(store(),slug)
        # Context is always read from server storage, never accepted from POST.
        contexts.run_input('congruence' if tool=='message_match' else tool,held,[{}],
                           {'account':'pending','start':'pending','end':'pending'})
        client=host._client_row(slug)
        if not client:raise NotFound('Client not found.')
        customer=_account_id(client)
        start,end,zone=period(client)
        if tool=='search_terms':
            group=identifier(payload.get('adGroupId'))
            data=host.manage_view(slug,actor,'searchterms',{'dateRange':'LAST_30_DAYS',
                'scope':{'adGroupId':group},'columns':['term','cost','clicks','conversions'],'segment':'none'})
            if data.get('state')!='complete':raise BadRequest(data.get('error') or 'Google read unavailable.')
            matches=[r for r in data.get('rows',[]) if r.get('term')==payload.get('term')]
            if len(matches)!=1:
                raise ValueError('Report reached its row limit; narrow the scope before looking for this term.' if data.get('capped') else 'Term is absent or ambiguous in the returned report.')
            # The whole report travels with the row so a proposed negative can
            # be measured against what else it would block. The model never
            # sees it; the blast radius is counted from Google's own rows.
            campaign=str(matches[0].get('campaignId') or '')
            row={**matches[0],'id':group+':'+payload['term'],
                 'cohort':data.get('rows') or [],
                 'cohort_capped':bool(data.get('capped')),
                 'proposal_level':'ad group',
                 'account_negatives':account_negatives(client,group,campaign)}
        elif payload.get('assetGroupId'):
            group=identifier(payload.get('assetGroupId'))
            assets=_gads_search(client,
                'SELECT asset_group.id, asset_group.final_urls, asset_group_asset.field_type, asset.text_asset.text '
                f'FROM asset_group_asset WHERE asset_group.id = {group} LIMIT 100',timeout=(4,20))
            if not assets:raise BadRequest('Asset group assets not returned.')
            page_id=str(payload.get('pageId') or '')
            if not page_id or '/' in page_id:raise BadRequest('Page evidence ID required.')
            snap=store().collection('optimization_page_evidence').document(slug).collection('items').document(page_id).get()
            if not snap.exists:raise BadRequest('Save landing page evidence first.')
            page=snap.to_dict()
            urls=assets[0].get('assetGroup',{}).get('finalUrls',[])
            if page['url'] not in urls:raise BadRequest('Page URL does not match asset group.')
            row={'id':'assetgroup:'+group,'campaign_type':'PMAX','assets':assets,'page':page,
                 'intent_availability':'Search intent not returned by this asset read; do not invent queries.'}
        else:
            group=identifier(payload.get('adGroupId')); ad=identifier(payload.get('adId'))
            query=("SELECT ad_group_ad.ad.id, ad_group_ad.ad.responsive_search_ad.headlines, "
                   "ad_group_ad.ad.responsive_search_ad.descriptions, ad_group_ad.ad.final_urls "
                   f"FROM ad_group_ad WHERE ad_group.id = {group} AND ad_group_ad.ad.id = {ad}")
            ads=_gads_search(client,query,timeout=(4,20))
            if len(ads)!=1:raise BadRequest('Ad not returned.')
            actual=ads[0]['adGroupAd']['ad']
            if not actual.get('responsiveSearchAd'):raise BadRequest('This live adapter currently requires a responsive Search ad.')
            page_id=str(payload.get('pageId') or '')
            if not page_id or '/' in page_id:raise BadRequest('Page evidence ID required.')
            snapshot=store().collection('optimization_page_evidence').document(slug).collection('items').document(page_id).get()
            if not snapshot.exists:raise BadRequest('Save landing page evidence first.')
            page=snapshot.to_dict()
            if page['url'] not in actual.get('finalUrls',[]):raise BadRequest('Page evidence URL does not match this ad.')
            # Intent comes from the actual ad group's terms, not a browser claim.
            terms=host.manage_view(slug,actor,'searchterms',{'dateRange':'LAST_30_DAYS','scope':{'adGroupId':group},'columns':['term','cost','clicks','conversions']})
            if terms.get('state')!='complete':raise BadRequest('Search intent evidence unavailable.')
            row={'id':group+':'+ad,'campaign_type':'SEARCH','ad':actual,
                 'terms':terms.get('rows',[])[:20],'terms_capped':terms.get('capped',False),'page':page}
        run_id=uuid.uuid4().hex; ref=base(slug,actor).document(run_id)
        ref.set({'state':'running','tool':tool,'created_at':dt.datetime.now(dt.timezone.utc).isoformat()})
        try:
            result=engine.analyze(tool,held,[row],{'account':customer,'start':start,'end':end,'timezone':zone},model)
            result['stale']=contexts.read(store(),slug).get('version')!=held['version']
            # Round 74, from Codex: a run in which every row failed used to be
            # stored as 'partial' and answered 200, so a caller checking
            # response.ok saw success. The engine now calls that run failed and
            # the route answers 502, which is what it did before the per row fix.
            ref.set(result)
            if result.get('state')=='failed':
                first=next((r for r in result.get('results') or [] if r.get('state')=='failed'),{})
                return jsonify({'id':run_id,**result,
                                'error_code':first.get('error_code') or 'validation',
                                'error':first.get('error') or 'No row could be analysed.'}),502
        except Exception as exc:
            import logging
            logging.exception('Optimization run %s failed',run_id)
            code=getattr(exc,'code','validation' if isinstance(exc,ValueError) else 'internal_error')
            message=str(exc) if code!='internal_error' else 'Unexpected analyzer error; inspect server logs with this run ID.'
            ref.set({'state':'failed','tool':tool,'error_code':code,'error':message})
            return jsonify({'id':run_id,'state':'failed','error_code':code,'error':message}),502
        return jsonify({'id':run_id,**result})

    @bp.get('/<slug>/optimize/runs/<run_id>')
    def read(slug,run_id):
        actor=auth(slug)
        snap=base(slug,actor).document(run_id).get()
        if not snap.exists:raise NotFound()
        result=snap.to_dict()
        result['stale']=result.get('context_version')!=contexts.read(store(),slug).get('version')
        return jsonify(result)

    # Round 523 (circles audit Oct 24, rank 12): /optimize/page-evidence
    # ("Save pasted text") moved to optimization_jobs, the blueprint that is
    # registered, beside capture-page; this one never was, so it answered 404.
    return bp
