"""Read-only extensions for September Manage. No credentials or mutations."""
import hashlib
import json

# One dimension per request. Google still validates resource/field combinations.
SEGMENTS = [
    ('device','Device','Delivery','segments.device'),
    ('network','Network (with search partners)','Delivery','segments.ad_network_type'),
    ('click_type','Click type','Delivery','segments.click_type'),
    ('slot','Top vs. other','Delivery','segments.slot'),
    ('destination','Ad destination','Delivery','segments.ad_destination_type'),
    ('date','Day','Time','segments.date'),
    ('week','Week','Time','segments.week'),
    ('month','Month','Time','segments.month'),
    ('quarter','Quarter','Time','segments.quarter'),
    ('year','Year','Time','segments.year'),
    ('day_of_week','Day of week','Time','segments.day_of_week'),
    ('hour','Hour of day','Time','segments.hour'),
    ('conversion_action','Conversion action','Conversions','segments.conversion_action_name'),
    ('conversion_category','Conversion category','Conversions','segments.conversion_action_category'),
    ('conversion_source','Conversion source','Conversions','segments.external_conversion_source'),
    ('conversion_event','Ad event type','Conversions','segments.conversion_attribution_event_type'),
    ('conversion_adjustment','Conversion adjustment','Conversions','segments.conversion_adjustment'),
    ('conversion_lag','Days to conversion','Conversions','segments.conversion_lag_bucket'),
    ('adjustment_lag','Days to conversion or adjustment','Conversions','segments.conversion_or_adjustment_lag_bucket'),
    ('new_returning','New vs. returning customers','Conversions','segments.new_versus_returning_customers'),
    ('search_match','Search terms match type','Delivery','segments.search_term_match_type'),
]

def segment_options(view):
    if view not in ('campaigns','adgroups','keywords','searchterms'):
        return []
    return [dict(key=k,label=l,group=g) for k,l,g,f in SEGMENTS
            if not (view in ('keywords','searchterms') and k=='hour')
            and not (k=='search_match' and view not in ('keywords','searchterms'))]

def install(mc):
    """Extend a fresh manage_campaign module once, retaining existing APIs."""
    if getattr(mc,'_workspace_v2',False):
        return
    mc._workspace_v2=True
    # Round 57 (Jefe): round 55 injected six competitive columns here under
    # its own key names while the registry carried five under different keys
    # for the same Google fields. Every one of those fields now lives in
    # manage_campaign's own groups, keyed once, so the picker shows each
    # metric exactly once. This function no longer adds metric columns; it
    # only removes the ones that do not mean anything at a given scope.
    #
    # Budget loss is a property of the campaign budget, not of a keyword, so
    # keyword scope drops it rather than repeating a campaign number on every
    # row as if the keyword caused it.
    mc.VIEWS['keywords']['columns']=[c for c in mc.VIEWS['keywords']['columns']
                                     if not c[0].endswith('_budget')]
    mc.VIEWS['campaigns']['scopes']=('campaignId',)
    mc._IDENTITY['campaigns']+=(('channel','campaign.advertising_channel_type'),)
    mc.VIEWS['assetgroups']={
        'from':'asset_group','identity':('asset_group.id','asset_group.name','asset_group.status','campaign.id','campaign.name'),
        'lead':('name','Asset group','asset_group.name'),
        'columns':mc._cols('Attributes',[('status','Status','asset_group.status'),('campaign','Campaign','campaign.name')]),
        'where':("asset_group.status != 'REMOVED'",),'order':'asset_group.name',
        'scopes':('campaignId',),'dated':False,'limit':1000,
        'note':'Performance Max uses asset groups and search themes, not traditional ad-group keywords.'}
    mc._IDENTITY['assetgroups']=(('id','asset_group.id'),('name','asset_group.name'),('status','asset_group.status'),('campaignId','campaign.id'),('campaign','campaign.name'))

    mc.VIEWS['ads']={'from':'ad_group_ad','identity':('ad_group_ad.ad.id','ad_group_ad.ad.type','ad_group_ad.status','ad_group.id','campaign.id','ad_group.name','campaign.name','ad_group_ad.ad.final_urls','ad_group_ad.ad.responsive_search_ad.headlines','ad_group_ad.ad.responsive_search_ad.descriptions'),
        'lead':('name','Ad','ad_group_ad.ad.id'),
        'columns':mc._cols('Attributes',[('status','Status','ad_group_ad.status'),('type','Ad type','ad_group_ad.ad.type'),('campaign','Campaign','campaign.name'),('adgroup','Ad group','ad_group.name')])+mc._cols('Performance',mc._PERFORMANCE)+mc._cols('Conversions',mc._CONVERSIONS)+mc._cols('Competitive metrics',mc._POSITION_SHARE),
        'where':("ad_group_ad.status != 'REMOVED'",),'order':'ad_group_ad.ad.id','scopes':('campaignId','adGroupId'),'dated':True,'limit':1000}
    mc._IDENTITY['ads']=(('id','ad_group_ad.ad.id'),('name','ad_group_ad.ad.id'),('type','ad_group_ad.ad.type'),('status','ad_group_ad.status'),('adGroupId','ad_group.id'),('campaignId','campaign.id'),('campaign','campaign.name'),('adgroup','ad_group.name'),('finalUrls','ad_group_ad.ad.final_urls'),('headlines','ad_group_ad.ad.responsive_search_ad.headlines'),('descriptions','ad_group_ad.ad.responsive_search_ad.descriptions'))
    def _name_the_ad(row):
        """Google returns an ad id where a person needs an ad. The first
        headline is what the ad actually says, so lead with it and keep the id
        on the evidence panel. Nothing here changes what was read."""
        heads = row.get('headlines') or []
        first = next((h.get('text') for h in heads
                      if isinstance(h, dict) and h.get('text')), None)
        row['name'] = first or ('Ad ' + str(row.get('id') or ''))
    mc.ROW_REFINERS['ads'] = _name_the_ad

def prepare(mc,view,keys,scope,chips,date_range,customer_id,segment='none',status='ACTIVE'):
    install(mc)
    segment=segment or 'none'
    option=next((x for x in SEGMENTS if x[0]==segment),None)
    if segment!='none' and segment not in {o['key'] for o in segment_options(view)}:
        raise mc.ManageError('This segment is not supported for this view.')
    note=mc.VIEWS[view].get('note','')
    keys=mc.clean_columns(view,keys)
    if option:
        # Never query cost/CTR alongside conversion-action segmentation, or
        # aggregate impression-share ratios over arbitrary dimensions.
        fields={k:(f,g) for k,l,f,g in mc.VIEWS[view]['columns']}
        # A derived column (roas) is made of cost, so it goes with cost
        # under a conversion action segment.
        keys=[k for k in keys if fields[k][1]!='Competitive metrics'
              and (option[2]!='Conversions'
                   or not (k in mc.DERIVED or str(fields[k][0] or '').startswith('metrics.'))
                   or k in ('conversions','conv_value','all_conversions','all_conv_value','view_through'))]
        if option[2]=='Conversions':
            keys=list(dict.fromkeys(keys+['conversions','conv_value']))
        note+=' Segment applied. Incompatible metric columns are omitted for this read; saved column sets are unchanged.'
    query=mc.build_query(view,keys,scope=scope,chips=chips,date_range=date_range,customer_id=customer_id)
    # Round 66 (Jefe): "if it's enabled, if it's paused". The asset link
    # views carry a real serving status of their own, on the link rather than
    # on the asset, so they take the same filter every other view takes.
    STATUS_FIELD={'campaigns':'campaign.status','adgroups':'ad_group.status',
                  'ads':'ad_group_ad.status','keywords':'ad_group_criterion.status',
                  'accountassets':'customer_asset.status',
                  'campaignassets':'campaign_asset.status',
                  'adgroupassets':'ad_group_asset.status'}
    if view in STATUS_FIELD:
        if status not in ('ACTIVE','ALL','ENABLED','PAUSED','REMOVED'): raise mc.ManageError('Invalid status filter.')
        field=STATUS_FIELD[view]
        predicate = f"{field} != 'REMOVED'" if status=='ACTIVE' else (f"{field} IN ('ENABLED','PAUSED','REMOVED')" if status=='ALL' else f"{field} = '{status}'")
        # 2026-09-14 (Jefe): an ad group whose campaign was removed kept
        # appearing under "Enabled and paused", where it read as live. It can
        # neither serve nor be changed, and Google refuses any operation on it.
        # Under a filter that means "still in play" a child of a removed
        # campaign is not in play, so it is excluded. Ask for All statuses or
        # Removed and it is still there: this narrows what "active" means, it
        # does not hide the row from anyone looking for it.
        # An asset linked to a removed campaign is in the same position as an
        # ad group under one: it cannot serve and cannot be changed.
        if view in ('adgroups','ads','keywords','campaignassets','adgroupassets') \
                and status in ('ACTIVE','ENABLED','PAUSED'):
            predicate += " AND campaign.status != 'REMOVED'"
        query=query.replace(f"{field} != 'REMOVED'",predicate)
    columns=mc.header_columns(view,keys)
    if option:
        query=query.replace(' FROM ',f', {option[3]} FROM ',1)
        columns.insert(1,{'key':'segment','label':option[1]})
    return query,keys,columns,note,option

def normalize(mc,view,raw,keys,option):
    rows=mc.normalize(view,raw,keys)
    for r,source in zip(rows,raw or []):
        if option:
            r['segment']=mc._dig(source,option[3])
        # The same criterion/term can occur in multiple groups and segments.
        identity=[view,r.get('campaignId'),r.get('adGroupId'),r.get('id'),r.get('term'),r.get('field_type'),r.get('segment')]
        r['rowKey']=hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()[:24]
    return rows
