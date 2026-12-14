"""Meta object inventory and period metrics. IDs, not names, define scope."""
import datetime as dt
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

# Round 381 (Meta 5 F2): the campaign read gains bid_strategy (with Advantage
# campaign budget the campaign carries the strategy the bid rules need).
LEVELS={'campaign':('campaigns','id,name,account_id,status,effective_status,objective,daily_budget,lifetime_budget,bid_strategy,updated_time'),
        # Round 370 (Meta 5 E2): end_time, start_time and bid_strategy ride on
        # the same GET. budget_remaining is left out on purpose: it moves as the
        # ad set spends, so it would change the snapshot digest between prepare
        # and apply and refuse every edit of a delivering ad set.
        # Round 381 (Meta 5 F2): bid_amount and bid_constraints too, so the bid
        # rules read the value they move. Neither moves as the ad set spends.
        'adset':('adsets','id,name,account_id,campaign_id,status,effective_status,optimization_goal,daily_budget,lifetime_budget,end_time,start_time,bid_strategy,bid_amount,bid_constraints,updated_time'),
        'ad':('ads','id,name,account_id,campaign_id,adset_id,status,effective_status,creative{id,name,title,body,thumbnail_url},updated_time')}
BREAKDOWNS={'none':[], 'placement':['publisher_platform','platform_position'], 'age':['age'], 'gender':['gender'], 'device':['impression_device'], 'country':['country']}
LISTING_EXTRA=',campaign{bid_strategy,daily_budget,lifetime_budget}'   # round 382, listing only
METRICS='spend,impressions,inline_link_clicks,reach,frequency,actions,action_values'
class Unavailable(ValueError):pass

def ident(v):
    v=str(v or '')
    if not re.fullmatch(r'\d{1,30}',v):raise ValueError('A numeric Meta object ID is required.')
    return v

def account(client):return ident(str(client.get('meta_ad_account_id','')).removeprefix('act_'))
def digest(v):return hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def num(v):
    if v is None:return None
    try:n=Decimal(str(v))
    except InvalidOperation:raise Unavailable('Invalid metric returned by Meta.')
    if not n.is_finite() or n<0:raise Unavailable('Invalid metric returned by Meta.')
    return float(n)
def ratio(a,b,factor=1):return a/b*factor if a is not None and b is not None and b>0 else None

def metrics(row,event):
    if row is None:return dict(state='no_reported_row',spend=None,results=None,cpr=None,reason='No Insights row returned for this object and period. This is not proof of zero delivery.')
    out={k:num(row.get(k)) for k in ('spend','impressions','inline_link_clicks','reach','frequency')}
    # Only this exact event counts. Never sum overlapping purchase aliases.
    def action(field):
        values=row.get(field)
        if not isinstance(values,list):return None
        matches=[x for x in values if x.get('action_type')==event]
        if len(matches)>1:raise Unavailable('Duplicate action type in Meta response.')
        return num(matches[0].get('value')) if matches else 0.0
    out.update(results=action('actions'),value=action('action_values'),state='reported')
    out.update(cpr=ratio(out['spend'],out['results']),ctr=ratio(out['inline_link_clicks'],out['impressions'],100),cpm=ratio(out['spend'],out['impressions'],1000),roas=ratio(out['value'],out['spend']))
    return out

def dates(start,end,zone,now=None):
    a,b=dt.date.fromisoformat(start),dt.date.fromisoformat(end)
    today=(now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo(zone)).date()
    if not 0<=(b-a).days<93 or b>=today:raise ValueError('Choose 1–93 completed days in the account timezone.')
    n=(b-a).days+1
    return {'since':str(a),'until':str(b)},{'since':str(a-dt.timedelta(days=n)),'until':str(a-dt.timedelta(days=1))}

def page_data(body):
    if not isinstance(body,dict) or not isinstance(body.get('data'),list):raise Unavailable('Meta response did not contain a data list.')
    paging=body.get('paging') or {};cursor=(paging.get('cursors') or {}).get('after') if paging.get('next') else None
    if paging.get('next') and not cursor:raise Unavailable('Meta pagination cursor is missing.')
    return body['data'],cursor

class Service:
    def __init__(self,graph,account_id):self.graph=graph;self.account=ident(account_id)
    def node(self,level,id):
        if level not in LEVELS:raise ValueError('Unsupported level.')
        r=self.graph('GET',ident(id),{'fields':LEVELS[level][1]})
        if str(r.get('account_id'))!=self.account:raise ValueError('Object does not belong to this connected ad account.')
        if level=='adset' and not r.get('campaign_id'):raise ValueError('Ad set parent unavailable.')
        if level=='ad' and not r.get('adset_id'):raise ValueError('Ad parent unavailable.')
        if level=='campaign' and ('adset_id' in r or 'campaign_id' in r):raise ValueError('Wrong resource level.')
        return r
    def insights(self,level,ids,window,event,breakdown='none'):
        if breakdown not in BREAKDOWNS:raise ValueError('Unsupported breakdown.')
        if not ids:return []
        params={'level':level,'fields':level+'_id,date_start,date_stop,'+METRICS,'time_range':window,'use_account_attribution_setting':True,'action_report_time':'impression',
                'filtering':[{'field':level+'.id','operator':'IN','value':ids}],'limit':500}
        if BREAKDOWNS[breakdown]:params['breakdowns']=BREAKDOWNS[breakdown]
        rows=[];seen=set()
        for _ in range(12):
            values,cursor=page_data(self.graph('GET','act_'+self.account+'/insights',params))
            for r in values:
                if str(r.get(level+'_id')) not in ids or r.get('date_start')!=window['since'] or r.get('date_stop')!=window['until']:raise Unavailable('Insights scope or dates did not match the request.')
                key=(str(r[level+'_id']),*[r.get(k) for k in BREAKDOWNS[breakdown]])
                if key in seen:raise Unavailable('Duplicate Insights row.')
                seen.add(key);rows.append(r)
            if not cursor:return rows
            params['after']=cursor
        raise Unavailable('Insights exceeded the bounded page limit; narrow the scope or dates.')
    def listing(self,level,start,end,event,campaign='',adset='',after='',meta=None):
        if level not in LEVELS:raise ValueError('Unsupported level.')
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',event or ''):raise ValueError('Choose an exact result event.')
        # Round 127: the caller may pass the account record it already read
        # (the route reads it for the default window), so it is read once.
        meta=meta or self.graph('GET','act_'+self.account,{'fields':'id,name,currency,timezone_name'})
        if not meta.get('currency') or not meta.get('timezone_name'):raise Unavailable('Account currency or timezone missing.')
        window,previous=dates(start,end,meta['timezone_name'])
        parent='act_'+self.account
        if campaign:self.node('campaign',campaign)
        if adset:
            a=self.node('adset',adset)
            if campaign and str(a['campaign_id'])!=campaign:raise ValueError('Ad set is outside the selected campaign.')
        if level=='adset' and campaign:parent=campaign
        if level=='ad':parent=adset or campaign or parent
        # Round 382 (Meta 5 F3): the ad set listing also reads its campaign's
        # bid strategy and budgets by field expansion (same request, no read
        # per row), so the page can tell which strategy an ad set's bid follows.
        # node() is unchanged, so the snapshot digests are too.
        params={'fields':LEVELS[level][1]+(LISTING_EXTRA if level=='adset' else ''),'limit':50}
        if after:params['after']=after
        objects,next_cursor=page_data(self.graph('GET',parent+'/'+LEVELS[level][0],params))
        for r in objects:
            ident(r.get('id'))
            if str(r.get('account_id'))!=self.account:raise Unavailable('Inventory account mismatch.')
            if level!='campaign' and campaign and str(r.get('campaign_id'))!=campaign:raise Unavailable('Inventory campaign mismatch.')
            if level=='ad' and adset and str(r.get('adset_id'))!=adset:raise Unavailable('Inventory ad set mismatch.')
        ids=[str(r['id']) for r in objects]
        if len(set(ids))!=len(ids):raise Unavailable('Duplicate inventory objects.')
        out={'state':'complete_page','rows':[],'next':next_cursor,'account':meta,'window':window,'previousWindow':previous,'event':event,
             'attribution':'Meta account attribution settings; actions reported on impression date','observedAt':dt.datetime.now(dt.timezone.utc).isoformat()}
        # Round 112 (Codex R10): fatigue reads a TRUE trailing 7 day frequency
        # and that week's click rate against the week before, fetched as their
        # own two windows; a longer window's frequency is never divided down.
        today=dt.datetime.now(ZoneInfo(meta['timezone_name'])).date()
        week={'since':str(today-dt.timedelta(days=7)),'until':str(today-dt.timedelta(days=1))}
        prior_week={'since':str(today-dt.timedelta(days=14)),'until':str(today-dt.timedelta(days=8))}
        # Round 127 (Jefe: the campaigns "took a while" to show): the four
        # Insights reads are independent, so they run at the same time instead
        # of one after another. Each keeps its own answer and its own failure.
        def read(w):
            try:return {str(r[level+'_id']):r for r in self.insights(level,ids,w,event)},None
            except (Unavailable,ValueError) as e:return None,e
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            got=list(pool.map(read,[window,previous,week,prior_week]))
        errors=[];periods=[]
        for label,(held,err) in zip(('current','previous'),got[:2]):
            periods.append(held)
            if err is not None:errors.append(label+': '+str(err))
        weeks=[held for held,_err in got[2:]]
        for r in objects:
            row=dict(r,level=level)
            for label,records in zip(('metrics','previous'),periods):
                row[label]=metrics(records.get(str(r['id'])),event) if records is not None else {'state':'unavailable','reason':'Insights request failed. See report errors.'}
            row['evidence']=diagnose(row)
            # Round 111: why the cost moved (creative, audience, landing page)
            # and the fatigue rule. Round 112: fatigue on the trailing week.
            wk=[metrics(p_.get(str(r['id'])),event) if p_ is not None else None for p_ in weeks]
            row['week']=wk[0]
            row['diagnosis'],row['fatigue']=why(row,window,wk[0],wk[1])
            if row['fatigue'].get('state') in ('alarm','fatigue'):
                row['evidence'].append({'kind':'fatigue','title':row['fatigue']['label'],'why':row['fatigue'].get('why',''),'action':'Rotate creative or cap frequency'})
            out['rows'].append(row)
        out['errors']=errors
        return out

def why(row,window,week=None,prior_week=None):
    try:
        import diagnose as _dg
    except ImportError:
        from portal import diagnose as _dg
    m,p=row.get('metrics') or {},row.get('previous') or {}
    def shape(x):
        return {'spend':x.get('spend'),'impressions':x.get('impressions'),'clicks':x.get('inline_link_clicks'),'results':x.get('results')}
    diag=_dg.decompose(shape(m),shape(p)) if m.get('state')=='reported' and p.get('state')=='reported' else {'state':'unavailable','reason':'Both periods need reported metrics.'}
    if week and week.get('state')=='reported':
        fat=_dg.fatigue(week.get('frequency'),7,week.get('ctr'),(prior_week or {}).get('ctr'),row.get('name',''))
    else:
        fat={'state':'unknown','label':'','why':'The trailing 7 day read did not come back, so fatigue is not judged.'}
    return diag,fat

def diagnose(row):
    m,p=row.get('metrics',{}),row.get('previous',{});findings=[]
    if row.get('status')!=row.get('effective_status'):findings.append({'kind':'delivery','title':'Configured state differs from delivery','why':f"Configured {row.get('status')}; Meta reports {row.get('effective_status')}. Inspect parent state and delivery issues before changing this object.",'action':'Inspect delivery'})
    if m.get('state')!='reported':findings.append({'kind':'coverage','title':'Performance is not established','why':m.get('reason','Metrics unavailable.'),'action':'Refresh evidence'})
    elif m.get('spend',0) and m.get('results')==0:findings.append({'kind':'review','title':'Spend with no selected result recorded','why':'This exact result event returned zero. Verify the campaign goal and conversion delay before proposing a pause.','action':'Review event and intent'})
    if m.get('cpr') is not None and p.get('cpr') and m['cpr']>p['cpr']*1.2:findings.append({'kind':'cost','title':'Cost per selected result increased','why':f"{(m['cpr']/p['cpr']-1)*100:.1f}% versus the preceding equal-length period. Compare CPM, link CTR and results per link click. These are diagnostic ratios, not causal attribution.",'action':'Inspect cost drivers'})
    return findings

def compile_change(level,current,change,*,campaign=None,now=None,remaining=None):
    if level not in LEVELS:raise ValueError('Unsupported level.')
    # Round 381 (Meta 5 F2): an ad set's bid cap, cost per result goal or
    # minimum return goes through the round 380 rules, on its own (never with
    # status, name, budgets or the end time). The prepared form of a minimum
    # return ({'bid_constraints': ...}) is read back into the rules' own form,
    # so apply and a resend run the same rules on it again.
    if is_bid(change):
        if level!='adset':raise ValueError('Bids are changed here on ad sets only.')
        if set(change)-set(BID_FIELDS)-{'bid_constraints'}:
            raise ValueError('Change the bid on its own, not with status, name, budgets or the end time.')
        return compile_adset_bid(current,campaign,bid_ask(change))
    # Round 370 (Meta 5 E2): an ad set's own budget or end time goes through
    # the round 369 rules, on its own (never mixed with status or name, so one
    # plan has one kind, one write_log action and one read back).
    if is_schedule(change):
        if level!='adset':raise ValueError('Budgets and end times are changed here on ad sets only. A campaign budget is changed on Budgets.')
        if set(change)-set(SCHEDULE_FIELDS):raise ValueError('Change the budget or end time on its own, not with status or name.')
        return compile_adset_schedule(current,campaign,change,now=now if now is not None else dt.datetime.now(dt.timezone.utc),remaining=remaining)
    if not isinstance(change,dict) or not change or set(change)-{'status','name'}:raise ValueError('This release supports status and name edits only.')
    if 'status' in change and change['status'] not in ('ACTIVE','PAUSED','ARCHIVED'):raise ValueError('Choose Active, Paused or Archived. Permanent deletion is not included.')
    if 'name' in change and (not isinstance(change['name'],str) or not 1<=len(change['name'].strip())<=200):raise ValueError('Name must be 1–200 characters.')
    if current.get('status')=='DELETED':raise ValueError('Deleted objects cannot be edited.')
    return {k:v.strip() if k=='name' else v for k,v in change.items()}

# Meta 5 slice E1 (round 369): an ad set's own budget and end time, as pure
# rules. Dormant: nothing calls it yet; compile_change above still refuses
# every field but status and name, so Meta Manage cannot send these until
# slice E2 wires them behind their own send flag. Budgets are Meta's minor
# units (cents for USD), sent as whole number strings; times are sent in UTC.
SCHEDULE_FIELDS=('daily_budget','lifetime_budget','end_time')
# Round 394 (decisions Oct 17 section 9, Jefe): no step limit on a budget.
# A person may move it by any amount; the preview shows the change in percent.
END_LEAD_HOURS=1     # an end time must be at least this far ahead
END_MAX_DAYS=366     # round 370 (review R370-S1): and at most about a year ahead
_WHOLE=re.compile(r'[0-9]{1,15}')

def _minor(v):
    """A stored or given budget in minor units, or None when absent or zero."""
    if v is None or v=='':return None
    t=str(v).strip()
    if isinstance(v,bool) or not _WHOLE.fullmatch(t):raise ValueError('A budget must be a whole number of the smallest unit of the currency.')
    n=int(t)
    return n or None

_STAMP=re.compile(r'([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,6})?(Z|[+-][0-9]{2}:?[0-9]{2})')

def _when(v):
    """An aware time from Meta's form (2026-11-01T00:00:00-0700) or ISO
    (with Z or +07:00), the same on every Python version (review R369-1);
    None for anything else, a time without its zone included."""
    m=_STAMP.fullmatch(str(v or '').strip())
    if not m:return None
    zone=m.group(7)
    if zone=='Z':off=dt.timedelta(0)
    else:
        hh,mm=int(zone[1:3]),int(zone[-2:])
        if hh>23 or mm>59:return None
        off=(1 if zone[0]=='+' else -1)*dt.timedelta(hours=hh,minutes=mm)
    try:return dt.datetime(*(int(m.group(i)) for i in range(1,7)),tzinfo=dt.timezone(off))
    except ValueError:return None

def _stored(v):
    """A budget Meta returned: minor units, None, or 'unread' (review R369-2)."""
    try:return _minor(v)
    except ValueError:return 'unread'

def _left(v):
    """Meta's budget_remaining in minor units (zero allowed), or None."""
    t=str(v if v is not None else '').strip()
    if isinstance(v,bool) or not _WHOLE.fullmatch(t):return None
    return int(t)

def compile_adset_schedule(current,campaign,change,*,now,remaining=None):
    """The checked change for one ad set's own budget and end time, or a
    ValueError in plain words. current is the ad set's node read, campaign
    its campaign's node read (None when it was not read). now is aware.
    Rules: only these three fields; an ad set whose campaign carries the
    budget (Advantage campaign budget) has no budget of its own here;
    daily stays daily and lifetime stays lifetime; a budget moves by any
    amount (round 394, no step limit) but stays above zero and above what a
    lifetime budget has already spent; a lifetime budget keeps an end time;
    an end time is at least END_LEAD_HOURS ahead."""
    if not isinstance(change,dict) or not change or set(change)-set(SCHEDULE_FIELDS):
        raise ValueError('Only the daily budget, lifetime budget and end time of an ad set can be changed here.')
    current=current if isinstance(current,dict) else {}
    if current.get('status')=='DELETED':raise ValueError('Deleted objects cannot be edited.')
    if not isinstance(now,dt.datetime) or now.tzinfo is None:raise ValueError('The time now is needed with its zone.')
    out={}
    budgets=[k for k in ('daily_budget','lifetime_budget') if k in change]
    if len(budgets)>1:raise ValueError('Change the daily or the lifetime budget, not both.')
    has_daily,has_life=_stored(current.get('daily_budget')),_stored(current.get('lifetime_budget'))
    if budgets:
        if not isinstance(campaign,dict):raise ValueError('The campaign was not read, so its budget setting is unknown. Nothing was prepared.')
        held=(has_daily,has_life,_stored(campaign.get('daily_budget')),_stored(campaign.get('lifetime_budget')))
        if 'unread' in held:raise ValueError('Meta returned a budget for this ad set or its campaign that could not be read. Nothing was prepared.')
        if held[2] or held[3]:
            raise ValueError('The campaign of this ad set holds the budget (Advantage campaign budget). Change it on Budgets.')
        key=budgets[0];old=has_daily if key=='daily_budget' else has_life
        if not (has_daily or has_life):raise ValueError('This ad set has no budget of its own to change.')
        if not old:raise ValueError('This ad set uses a '+('lifetime' if has_life else 'daily')+' budget; switching between daily and lifetime is not offered.')
        new=_minor(change[key])
        if not new:raise ValueError('A budget must be more than zero.')
        if key=='lifetime_budget' and new!=old:
            # Round 370 (review R370-S1): Meta spends what is left of a
            # lifetime budget over the time left. Round 394: there is no step
            # limit on it any more, but the new total must still be more than
            # what is already spent.
            if 'end_time' in change:raise ValueError('Change a lifetime budget and its end time one at a time.')
            if not _when(current.get('end_time')):raise ValueError('A lifetime budget needs an end time. Set the end time first.')
            left=_left(remaining)
            if left is None or left>old:raise ValueError('Meta did not say how much of the lifetime budget is left, so nothing was prepared.')
            left_new=new-(old-left)
            if left_new<=0:raise ValueError('The new lifetime budget is not more than what has already been spent.')
        if new!=old:out[key]=str(new)
    if 'end_time' in change:
        when=_when(change['end_time'])
        if when is None:raise ValueError('Give the end time as a date and time with its zone.')
        if when<now+dt.timedelta(hours=END_LEAD_HOURS):raise ValueError(f'An end time must be at least {END_LEAD_HOURS} hour ahead.')
        if when>now+dt.timedelta(days=END_MAX_DAYS):raise ValueError('An end time can be at most a year ahead.')
        old_end=_when(current.get('end_time'))
        if has_life and has_life!='unread' and old_end is not None and old_end!=when:
            # Round 370 (review R370-S1): on a lifetime budget a nearer end
            # time spends what is left faster. Round 394: that is no longer
            # limited (no step limit, Jefe); an end time already past is
            # still not reopened here.
            if old_end<=now:raise ValueError('This ad set has already ended. Restart it in Meta Ads Manager if it should spend again.')
        if old_end is None or old_end!=when:out['end_time']=when.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S+0000')
    if has_life and has_life!='unread' and not _when(current.get('end_time')) and 'end_time' not in out:
        raise ValueError('A lifetime budget needs an end time.')
    if not out:raise ValueError('Nothing changes: the values are the ones the ad set has.')
    return out


# Round 370 (Meta 5 slice E2): the send flag, the write_log action names and
# the read back comparison for the schedule fields.
SEND_FLAG='meta_budget_send'   # a client setting, off unless set
SEND_OFF=('Sending ad set budget and end time changes is not switched on for this client. '
          'The plan was checked with Meta; nothing was sent.')

def is_schedule(change):
    """True when a change touches an ad set's budget or end time."""
    return isinstance(change,dict) and bool(set(change)&set(SCHEDULE_FIELDS))

def write_action(fields):
    """The write_log action for a change's fields (a dict or a list)."""
    f=set(fields or ())
    if f&{'daily_budget','lifetime_budget'}:return 'meta_manage_budget'
    if 'end_time' in f:return 'meta_manage_end_time'
    if f&{'bid_amount','bid_constraints','roas_average_floor'}:return 'meta_manage_bid'   # round 381
    return 'meta_manage_status' if 'status' in f else 'meta_manage_name'

def read_value(field,v):
    """A value as Meta shows it, made comparable: budgets and the bid as
    whole minor units (absent and zero are None), the end time as a UTC
    instant (absent is None), bid_constraints as its roas_average_floor
    (round 381), anything else as it is. A value that cannot be read
    stays as its text, so it never equals a value that can."""
    if field in ('daily_budget','lifetime_budget'):
        try:return _minor(v)
        except ValueError:return ('unread',str(v))
    if field=='end_time':
        if v in (None,''):return None
        w=_when(v)
        return w.astimezone(dt.timezone.utc) if w else ('unread',str(v))
    # Round 381: a bid as whole minor units, a minimum return as its scaled
    # roas_average_floor (absent is None).
    if field=='bid_amount':
        try:return _minor(v)
        except ValueError:return ('unread',str(v))
    if field=='bid_constraints':
        if v is None or v=='':return None
        if not isinstance(v,dict):return ('unread',str(v))
        f=_floor(v.get('roas_average_floor'))
        return ('unread',str(v)) if f=='unread' else f
    return v

def same_value(field,a,b):
    return read_value(field,a)==read_value(field,b)


# Meta 5 slice F1 (round 380): an ad set's bid cap, cost cap and minimum
# return on ad spend, as pure rules. Round 381 (slice F2) wired them:
# compile_change routes a bid change here, ad sets only and on its own, and
# Meta Manage sends it only while the client's meta_bid_send is on.
# Bids are Meta's minor units (cents for USD), sent as whole number
# strings. Meta keeps the minimum return as roas_average_floor inside
# bid_constraints, scaled by 10000 (1.5 times is 15000).
BID_FIELDS=('bid_amount','roas_average_floor')
# Round 394 (decisions Oct 17 section 9, Jefe): no step limit on a bid or a
# minimum return either; the preview shows the change in percent.
ROAS_SCALE=10000     # Meta's scale for roas_average_floor
ROAS_MIN=100         # 0.01 times, Meta's smallest floor
ROAS_MAX=10000000    # 1000 times, Meta's largest floor
BID_MAX=10**9        # a sanity ceiling in minor units; Meta's own answer is the real limit
CAPPED=('LOWEST_COST_WITH_BID_CAP','COST_CAP')
ROAS_GOAL='LOWEST_COST_WITH_MIN_ROAS'
STRATEGIES=CAPPED+(ROAS_GOAL,'LOWEST_COST_WITHOUT_CAP')
_STRATEGY_WORDS={'LOWEST_COST_WITH_BID_CAP':'a bid cap','COST_CAP':'a cost per result goal',
                 'LOWEST_COST_WITH_MIN_ROAS':'a minimum return on ad spend','LOWEST_COST_WITHOUT_CAP':'highest volume, with no cap'}

def _floor(v):
    """roas_average_floor from Meta's bid_constraints: the scaled whole
    number, None when absent, or 'unread'."""
    if v is None or v=='':return None
    t=str(v).strip()
    if isinstance(v,bool) or not _WHOLE.fullmatch(t):return 'unread'
    return int(t) or None

def roas_scaled(v):
    """A minimum return given as times (1.5, '1.5', '2') in Meta's scale, or
    a ValueError in plain words. At most two decimals, like Meta's own field."""
    if isinstance(v,bool):raise ValueError('Give the minimum return on ad spend as a number of times, for example 1.5.')
    t=str(v if v is not None else '').strip()
    if not re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,2})?',t):
        raise ValueError('Give the minimum return on ad spend as a number of times with at most two decimals, for example 1.5.')
    return int(Decimal(t)*ROAS_SCALE)

def compile_adset_bid(current,campaign,change):
    """The checked change for one ad set's bid cap, cost per result goal or
    minimum return on ad spend, or a ValueError in plain words. current is
    the ad set's node read with bid_strategy, bid_amount and bid_constraints;
    campaign is its campaign's node read with bid_strategy and its budgets
    (None when it was not read). change holds bid_amount (minor units) or
    roas_average_floor (times, for example 1.5), not both.
    Rules: the strategy is never switched here, only the value it already
    has is moved; the strategy must be read and known; a campaign that
    holds the budget and the bid strategy (Advantage campaign budget) is
    read for its strategy, and the two must agree; the value moves by any
    amount (round 394, no step limit); a bid is a whole number above zero
    and not above the daily budget it spends from (on a lifetime budget
    there is no daily figure, so Meta's own check is the only one); a
    minimum return stays within Meta's 0.01 to 1000 times; the same value is
    no change."""
    if not isinstance(change,dict) or not change or set(change)-set(BID_FIELDS):
        raise ValueError('Only the bid cap, the cost per result goal and the minimum return on ad spend of an ad set can be changed here.')
    if len(change)>1:raise ValueError('Change the bid or the minimum return on ad spend, not both.')
    current=current if isinstance(current,dict) else {}
    if current.get('status')=='DELETED':raise ValueError('Deleted objects cannot be edited.')
    if not isinstance(campaign,dict):raise ValueError('The campaign was not read, so its bid strategy is unknown. Nothing was prepared.')
    held=(_stored(current.get('daily_budget')),_stored(campaign.get('daily_budget')),_stored(campaign.get('lifetime_budget')))
    if 'unread' in held:raise ValueError('Meta returned a budget for this ad set or its campaign that could not be read. Nothing was prepared.')
    pooled=bool(held[1] or held[2])
    if pooled and held[0]:raise ValueError('Meta reports a budget on both this ad set and its campaign, so it is unclear which one it spends from. Nothing was prepared.')
    strategy=current.get('bid_strategy') or None
    if pooled:
        # With Advantage campaign budget the campaign carries the strategy;
        # an ad set that says something else is not guessed between.
        top=campaign.get('bid_strategy') or None
        if top is None:raise ValueError('This ad set spends from its campaign budget, and the campaign bid strategy was not read. Nothing was prepared.')
        if strategy is not None and strategy!=top:raise ValueError('The ad set and its campaign report different bid strategies. Check the campaign in Meta Ads Manager first. Nothing was prepared.')
        strategy=top
    if strategy is None:raise ValueError('Meta did not say which bid strategy this ad set uses. Nothing was prepared.')
    if strategy not in STRATEGIES:raise ValueError('This ad set uses a bid strategy that is not offered here. Change it in Meta Ads Manager.')
    key=next(iter(change))
    if key=='bid_amount':
        if strategy not in CAPPED:
            raise ValueError('This ad set uses '+_STRATEGY_WORDS[strategy]+'; it has no bid to change, and switching the bid strategy is not offered.')
        old=_stored(current.get('bid_amount'))
        if old=='unread':raise ValueError('Meta returned a bid for this ad set that could not be read. Nothing was prepared.')
        if not old:raise ValueError('Meta did not return the current bid for this ad set. Nothing was prepared.')
        try:new=_minor(change[key])
        except ValueError:raise ValueError('A bid must be a whole number of the smallest unit of the currency.') from None
        if not new:raise ValueError('A bid must be more than zero.')
        if new>BID_MAX:raise ValueError('That bid is far above any normal bid. Check the number; bids are in the smallest unit of the currency.')
        daily=held[1] if pooled else held[0]
        if daily and new>daily:raise ValueError('A bid above the daily budget it spends from leaves Meta no room to deliver. Raise the budget first or choose a lower bid.')
    else:
        if strategy!=ROAS_GOAL:
            raise ValueError('This ad set uses '+_STRATEGY_WORDS[strategy]+'; it has no minimum return on ad spend to change, and switching the bid strategy is not offered.')
        bc=current.get('bid_constraints')
        if bc is not None and not isinstance(bc,dict):raise ValueError('Meta returned bid settings for this ad set that could not be read. Nothing was prepared.')
        old=_floor((bc or {}).get('roas_average_floor'))
        if old=='unread':raise ValueError('Meta returned a minimum return on ad spend that could not be read. Nothing was prepared.')
        if not old:raise ValueError('Meta did not return the current minimum return on ad spend for this ad set. Nothing was prepared.')
        new=roas_scaled(change[key])
        if not ROAS_MIN<=new<=ROAS_MAX:raise ValueError('A minimum return on ad spend must be between 0.01 and 1000 times.')
    if new==old:raise ValueError('Nothing changes: the value is the one the ad set has.')
    if key=='bid_amount':return {'bid_amount':str(new)}
    return {'bid_constraints':{'roas_average_floor':new}}


# Round 381 (Meta 5 slice F2): the bid send flag, and the prepared form of a
# minimum return read back into the rules' own form.
BID_SEND_FLAG='meta_bid_send'   # a client setting, off unless set
BID_SEND_OFF=('Sending ad set bid changes is not switched on for this client. '
              'The plan was checked with Meta; nothing was sent.')

def is_bid(change):
    """True when a change touches an ad set's bid or minimum return: the
    rules' own form (bid_amount, roas_average_floor) or the prepared form
    (bid_constraints)."""
    return isinstance(change,dict) and bool(set(change)&(set(BID_FIELDS)|{'bid_constraints'}))

def bid_ask(change):
    """The change in the form compile_adset_bid takes. A prepared minimum
    return, {'bid_constraints': {'roas_average_floor': 16000}}, becomes
    {'roas_average_floor': '1.6'}; anything else is returned as it is."""
    if not isinstance(change,dict) or 'bid_constraints' not in change:return change
    if len(change)>1:raise ValueError('Change the bid or the minimum return on ad spend, not both.')
    bc=change['bid_constraints']
    v=bc.get('roas_average_floor') if isinstance(bc,dict) and set(bc)=={'roas_average_floor'} else None
    if isinstance(v,bool) or not isinstance(v,int) or v<=0 or v%100:
        raise ValueError('Give the minimum return on ad spend as a number of times, for example 1.5.')
    whole,part=divmod(v,ROAS_SCALE)
    return {'roas_average_floor':str(whole)+(('.%02d'%(part//100)).rstrip('0') if part else '')}


# Meta 5 slice G1 (round 383): swapping two ads of one ad set as pure rules.
# Dormant: nothing calls compile_swap yet, and compile_change above still
# refuses a swap, so Meta Manage cannot send one until slice G2 wires it
# behind its own send flag. A swap is two halves in a fixed order: the paused
# ad is turned on first, then the active one is paused, so if the second half
# fails the ad set still delivers (both ads run for a while inside the same
# ad set budget) and it never goes dark.
SWAP_SEND_FLAG='meta_swap_send'   # a client setting, off unless set (slice G2)
SWAP_ACTIONS=('meta_manage_swap_activate','meta_manage_swap_pause')
# Round 384 (slice G2): what prepare and apply say while the flag is off.
SWAP_SEND_OFF=('Sending ad swaps is not switched on for this client. '
               'The plan was checked with Meta; nothing was sent.')
# Delivery states of the paused ad that a swap may turn on. Anything else
# (deleted, archived, disapproved, with issues, in review, billing) is refused
# with its reason. In review is refused too: a pending ad does not deliver, so
# the swap would not do what the person expects (survey question 4; Jefe
# decides when slice G2 is ready, and the setting below is the one switch).
SWAP_READY=('PAUSED','ADSET_PAUSED','CAMPAIGN_PAUSED')
SWAP_ALLOW_PENDING=False
_SWAP_GONE=('DELETED','ARCHIVED')
_SWAP_WHY={'DELETED':'was deleted','ARCHIVED':'is archived','DISAPPROVED':'was not approved by Meta',
           'WITH_ISSUES':'has delivery issues in Meta','PENDING_REVIEW':'is still in review at Meta, so it would not deliver yet',
           'IN_PROCESS':'is still being processed at Meta','PENDING_BILLING_INFO':'waits on billing details in Meta',
           'PREAPPROVED':'is not yet fully approved by Meta'}

def swap_replacement_ready(pause,activate):
    """Round 386 (Codex C384-1): before the pause half is sent (or sent
    again), fresh reads of both ads must show the ad just turned on can take
    over. pause and activate are node reads (LEVELS['ad'] fields). Passes
    when the replacement is on (configured ACTIVE) and Meta reports it ACTIVE,
    or when Meta holds both ads by the same paused ad set or campaign (pausing
    the old ad then takes nothing away). Anything else (in review, not
    approved, with issues, processing, unknown, unreadable) is a ValueError in
    plain words, and the ad that was running is left on."""
    if not isinstance(pause,dict) or not isinstance(activate,dict):
        raise ValueError('The ads could not be read again, so the running ad was left on. Nothing was paused.')
    lb=_swap_label(activate,'ad '+str(activate.get('id') or ''))
    la=_swap_label(pause,'ad '+str(pause.get('id') or ''))
    keep=' '+la+' was left on. Pause it once '+lb+' delivers, or prepare a fresh swap.'
    if activate.get('status')!='ACTIVE':
        raise ValueError('Meta does not show '+lb+' as on.'+keep)
    state=activate.get('effective_status')
    if not isinstance(state,str) or not state:
        raise ValueError('Meta did not say whether '+lb+' is delivering.'+keep)
    if state=='ACTIVE':return True
    if state in ('ADSET_PAUSED','CAMPAIGN_PAUSED') and pause.get('effective_status')==state:return True
    why=_SWAP_WHY.get(state,'has a delivery state that is not offered here')
    raise ValueError('Meta reports that '+lb+' '+why+'.'+keep)

def is_swap(change):
    """True when a change asks for a swap ({'swap': {...}})."""
    return isinstance(change,dict) and 'swap' in change

def _swap_label(node,fallback):
    n=str((node or {}).get('name') or '').strip()
    return n[:80] if n else fallback

def compile_swap(account_id,pause,activate,*,adset=None,campaign=None,uncertain=()):
    """The two checked halves of one swap, or a ValueError in plain words.
    pause and activate are the node reads of the two ads (LEVELS['ad'] fields);
    adset and campaign are the node reads of their ad set and campaign (None
    when not read); uncertain holds the ids of objects with a lost answer
    waiting (loop_meta.uncertain_items). The result:
      {'kind':'swap','words':'Turn on B, then pause A',
       'items':[{'half':'activate','id':B,'change':{'status':'ACTIVE'},'action':...},
                {'half':'pause','id':A,'change':{'status':'PAUSED'},'action':...}]}
    Rules: two different ads of this account in the same ad set and campaign;
    the ad to pause is on (configured and not gone); the ad to turn on is
    paused and ready to deliver; the ad set and campaign were read, are the
    ones both ads name, and are not deleted or archived; neither ad has a lost
    answer waiting, and neither has their ad set or campaign. One swap per plan.
    Ad names are client data and go into words as Meta returned them."""
    acct=ident(str(account_id or '').removeprefix('act_'))
    if not isinstance(pause,dict) or not isinstance(activate,dict):
        raise ValueError('Both ads must be read before a swap is prepared. Nothing was prepared.')
    a,b=ident(pause.get('id')),ident(activate.get('id'))
    if a==b:raise ValueError('Choose two different ads to swap.')
    for node in (pause,activate):
        if str(node.get('account_id') or '').removeprefix('act_')!=acct:
            raise ValueError('Both ads must belong to this connected ad account.')
    def _id(v,words):
        try:return ident(v)
        except ValueError:raise ValueError(words) from None
    sa=_id(pause.get('adset_id'),'Meta did not say which ad set an ad is in. Nothing was prepared.')
    sb=_id(activate.get('adset_id'),'Meta did not say which ad set an ad is in. Nothing was prepared.')
    if sa!=sb:raise ValueError('Both ads must be in the same ad set, so the swap stays inside one budget.')
    ca=_id(pause.get('campaign_id'),'Meta did not say which campaign an ad is in. Nothing was prepared.')
    cb=_id(activate.get('campaign_id'),'Meta did not say which campaign an ad is in. Nothing was prepared.')
    if ca!=cb:raise ValueError('Both ads must be in the same campaign. Nothing was prepared.')
    if not isinstance(adset,dict):raise ValueError('The ad set of these ads was not read, so the swap cannot be checked. Nothing was prepared.')
    if str(adset.get('id') or '')!=sa:raise ValueError('The ad set that was read is not the one these ads are in. Nothing was prepared.')
    if str(adset.get('campaign_id') or '')!=ca:raise ValueError('Meta did not confirm that the ad set is in the campaign of these ads. Nothing was prepared.')
    if not isinstance(campaign,dict):raise ValueError('The campaign of these ads was not read, so the swap cannot be checked. Nothing was prepared.')
    if str(campaign.get('id') or '')!=ca:raise ValueError('The campaign that was read is not the one these ads are in. Nothing was prepared.')
    for parent,word in ((adset,'ad set'),(campaign,'campaign')):
        if str(parent.get('account_id') or '').removeprefix('act_')!=acct:
            raise ValueError('The '+word+' must belong to this connected ad account.')
        for field in ('status','effective_status'):
            v=parent.get(field)
            if not isinstance(v,str) or not v:
                raise ValueError('Meta did not say whether the '+word+' of these ads is on. Nothing was prepared.')
            if v in _SWAP_GONE:
                raise ValueError('The '+word+' of these ads '+_SWAP_WHY[v]+', so its ads cannot be swapped.')
    if isinstance(uncertain,(str,bytes)):raise ValueError('The waiting answers must be given as a list of ids.')
    held={str(x) for x in (uncertain or ())}
    if held&{a,b,sa,ca}:
        raise ValueError('A change to one of these ads, their ad set or their campaign has an answer from Meta still waiting. Read it again before a swap.')
    la,lb=_swap_label(pause,'ad '+a),_swap_label(activate,'ad '+b)
    if pause.get('status')!='ACTIVE':
        raise ValueError(la+' is not on, so there is nothing to swap out. Choose the ad that is running.')
    if not isinstance(pause.get('effective_status'),str) or not pause.get('effective_status'):
        raise ValueError('Meta did not say whether '+la+' is delivering. Nothing was prepared.')
    if pause['effective_status'] in _SWAP_GONE:
        raise ValueError(la+' '+_SWAP_WHY[pause['effective_status']]+', so it cannot be swapped.')
    if activate.get('status')!='PAUSED':
        raise ValueError(lb+' is not paused, so it cannot be the ad turned on. Choose a paused ad in this ad set.')
    state=activate.get('effective_status')
    ready=SWAP_READY+(('PENDING_REVIEW',) if SWAP_ALLOW_PENDING else ())
    if state in ('ADSET_PAUSED','CAMPAIGN_PAUSED') and adset['effective_status']=='ACTIVE' and pause['effective_status']=='ACTIVE':
        raise ValueError('Meta reports '+lb+' as held by its ad set or campaign while the ad set delivers. Read the ads again. Nothing was prepared.')
    if state not in ready:
        why=_SWAP_WHY.get(state,'has a delivery state that was not read' if not state else 'has a delivery state that is not offered here')
        raise ValueError(lb+' '+why+'. Nothing was prepared.')
    return {'kind':'swap','words':'Turn on '+lb+', then pause '+la,
            'items':[{'half':'activate','id':b,'change':{'status':'ACTIVE'},'action':SWAP_ACTIONS[0]},
                     {'half':'pause','id':a,'change':{'status':'PAUSED'},'action':SWAP_ACTIONS[1]}]}


# Round 395 (decisions Oct 17 2026 section 9, Meta round A): the test client
# guard and the create permission read, as pure rules. On a client marked as
# the Meta test account (its own setting, off unless set), a send reaches
# only objects inside a paused campaign whose name starts with TEST and a
# space (round 411), and the TEST campaign itself is never turned on from here.
TEST_FLAG='meta_test_client'   # a client setting, off unless set
TEST_PREFIX='TEST '   # round 411: uppercase TEST and one space, then the name
TEST_NAME_REFUSED=('This client is the Meta test account: changes go only to objects inside a campaign whose name '
                   'starts with TEST and a space, then the name, like TEST spring sale. Nothing was sent.')

def is_test_name(name):
    """Round 411 (decisions Oct 18 2026): 'TEST spring sale' passes;
    'TESTIMONIAL sale', 'TEST2 x', 'test spring', ' TEST x' and a bare
    'TEST ' with no name after it do not. The same rule as
    meta_create.is_test_name."""
    return isinstance(name,str) and name.startswith(TEST_PREFIX) and name[len(TEST_PREFIX):].strip()!=''
TEST_NOT_PAUSED='The TEST campaign is not paused, so nothing inside it is changed from here. Nothing was sent.'
TEST_NO_ACTIVATE='The TEST campaign itself is never turned on from here. Nothing was sent.'

def test_refusal(campaign,level=None,change=None):
    """'' when a change may go to an object under this campaign node on the
    test client, else the reason in plain words. The node must be a fresh
    read of the campaign (its name and its own status)."""
    c=campaign if isinstance(campaign,dict) else {}
    if not is_test_name(c.get('name')):return TEST_NAME_REFUSED
    if str(c.get('status') or '')!='PAUSED':return TEST_NOT_PAUSED
    if level=='campaign' and isinstance(change,dict) and change.get('status')=='ACTIVE':return TEST_NO_ACTIVATE
    return ''

CREATE_TASKS=('ADVERTISE','MANAGE')   # Meta's tasks on an ad account that allow creating ads
CREATE_SCOPE='ads_management'          # the sign in's permission Meta needs to create anything
NO_ADVERTISE=('This sign in can view this ad account but cannot create ads in it. '
              'Ask the account owner for advertiser access.')
READ_ONLY_SIGN_IN=('This Meta connection was made for reading only, so it cannot create ads. '
                   'Connect Meta again with permission to manage ads.')
PERMISSION_UNREAD=('Meta did not say what this sign in may do on this ad account, so Create campaign is not offered. '
                   'Nothing was sent.')

def create_permission(tasks,scopes):
    """'' when the connected sign in may create ads on the ad account, else
    the reason in plain words. tasks: the sign in's tasks on the ad account
    (Meta's user_tasks, a list), None when unread. scopes: the token's
    granted permissions (a list), None when unread. Anything unread or
    malformed is a refusal, never a guess."""
    if not isinstance(scopes,(list,tuple)) or not all(isinstance(x,str) for x in scopes):return PERMISSION_UNREAD
    if CREATE_SCOPE not in scopes:return READ_ONLY_SIGN_IN
    if not isinstance(tasks,(list,tuple)) or not all(isinstance(x,str) for x in tasks):return PERMISSION_UNREAD
    if not set(t.strip().upper() for t in tasks)&set(CREATE_TASKS):return NO_ADVERTISE
    return ''


# Round 451 (Meta 5 slice H, round A): a creative fatigue suggestion whose
# replacement ad has been entered becomes a prepared swap in Meta Manage:
# turn the replacement on, then pause the tired ad, the round 383 order.
# Offered on the Meta test account only (the client's meta_test_client
# setting). This only names the pair; prepare checks every swap rule and the
# TEST guard again on fresh reads from Meta, and nothing is sent without the
# person's confirm and the swap send setting (meta_swap_send).
SUGGEST_STATES=('open','deferred','blocked','acting','watching')

def _id_or_blank(v):
    v=str(v if v is not None else '').strip()
    return v if re.fullmatch(r'\d{1,30}',v) else ''

def _spell_start(rec):
    """Review R451-1: when this fatigue flag's current spell began, the same
    rule as loop_creative.cycle_start (kept in step by a test): after the
    last time a read resolved it, "" for the first spell."""
    hist=rec.get('history')
    for h in reversed(hist if isinstance(hist,list) else []):   # review R453-4
        if isinstance(h,dict) and str(h.get('what') or '').startswith('resolved:'):
            return str(h.get('at') or '')
    return ''

def suggested_swap(rec,test_client,now=None):
    """The swap a fatigue follow up asks for, {'pause', 'activate',
    'campaign', 'adset', 'origin'}, or None: not the test client, not a
    fatigue follow up, a resolved or closed one, no replacement entered in
    this spell, the replacement is the tired ad itself, or a Meta Manage
    change has been recorded on it since the replacement was entered (sent,
    or its answer is being read back).
    Reviews R451-1 and R451-3: the replacement is the one the fatigue
    producer shows (loop_creative._replacement): the last entered, from the
    flag's current spell only."""
    if test_client is not True or not isinstance(rec,dict) or rec.get('kind')!='fatigue':return None
    if rec.get('state') not in SUGGEST_STATES:return None
    key=rec.get('key')
    if not isinstance(key,str) or not key.strip() or len(key)>200:return None
    sc=rec.get('scope') if isinstance(rec.get('scope'),dict) else {}
    a,adset,camp=_id_or_blank(sc.get('ad_id')),_id_or_blank(sc.get('adset_id')),_id_or_blank(sc.get('campaign_id'))
    if not (a and adset and camp):return None
    raw=rec.get('changes')   # review R453-4: only a list of changes is read
    changes=[c for c in (raw if isinstance(raw,list) else []) if isinstance(c,dict)]
    start=_spell_start(rec);at=None
    for n in range(len(changes)-1,-1,-1):
        c=changes[n]
        if isinstance(c.get('scope'),dict) and c['scope'].get('role')=='replacement' and str(c.get('applied_at') or '')>start:
            at=n;break
    if at is None:return None
    b=_id_or_blank(changes[at]['scope'].get('replacement_ad_id'))
    if not b or b==a:return None
    if any(c.get('path')=='meta_manage' for c in changes[at+1:]):return None
    if replacement_live(changes[at],b,now):return None   # review R451-4, R453-2
    return {'pause':a,'activate':b,'campaign':camp,'adset':adset,'origin':{'kind':'fatigue','key':key}}

# Review R453-2 (round 469): how long a read back of the replacement that saw
# it switched on keeps the swap offer hidden. The read is not repeated once
# verified, so after this the offer shows again and prepare reads both ads
# fresh (a replacement still on is refused there in plain words).
LIVE_READ_FRESH=dt.timedelta(hours=24)

def _read_age_ok(rb,now=None):
    """True when the stored observation was taken within LIVE_READ_FRESH of
    now: its observed_at (round 470, review R469-2), else for a read stored
    before round 470 its last_at, else at. No time, an unreadable time, or
    one more than five minutes ahead of now: not fresh."""
    raw=rb.get('observed_at') if 'observed_at' in rb else (rb.get('last_at') or rb.get('at'))
    if not isinstance(raw,str) or not raw or len(raw)>40:return False
    try:
        when=dt.datetime.fromisoformat(raw.replace('Z','+00:00'))
    except ValueError:
        return False
    if when.tzinfo is None:when=when.replace(tzinfo=dt.timezone.utc)
    clock=now if isinstance(now,dt.datetime) else dt.datetime.now(dt.timezone.utc)
    if clock.tzinfo is None:clock=clock.replace(tzinfo=dt.timezone.utc)
    try:
        age=clock-when
    except (OverflowError,ValueError):
        return False
    return -dt.timedelta(minutes=5)<=age<=LIVE_READ_FRESH

def replacement_live(change,ad_id=None,now=None):
    """Review R451-4: True when the follow up's own read back of the
    replacement ad last saw it switched on in Meta (its status ACTIVE, or for
    a read stored before round 453 its effective_status ACTIVE; the same ad).
    A swap turns a paused replacement on, so one already on has nothing to
    prepare and the offer is not shown. Only a read of Meta counts: a person's
    attestation stores no status, and a read that saw the ad paused keeps the
    offer (prepare checks it fresh again). The read is the last one stored;
    a verified read is not repeated, so it counts only while it is fresh
    (review R453-2, round 469: LIVE_READ_FRESH)."""
    if not isinstance(change,dict):return False
    rb=change.get('readback')
    obs=rb.get('observed') if isinstance(rb,dict) else None
    if not isinstance(obs,dict):return False
    if not _read_age_ok(rb,now):return False
    # Review R453-1: the ad's own status decides, as compile_swap reads it
    # (an ad switched on in the paused TEST campaign reads CAMPAIGN_PAUSED);
    # a read stored before round 453 has no status, so its delivery decides.
    on=obs.get('status')=='ACTIVE' if 'status' in obs else obs.get('effective_status')=='ACTIVE'
    if not on:return False
    if ad_id is None:
        sc=change.get('scope') if isinstance(change.get('scope'),dict) else {}
        ad_id=sc.get('replacement_ad_id')
    want=_id_or_blank(ad_id)
    seen=_id_or_blank(obs.get('id'))
    return bool(want) and seen==want

def live_replacement(rec,test_client,now=None):
    """Review R451-4: the replacement ad id when the only reason a fatigue
    follow up offers no swap is that its replacement was last read on in
    Meta, else ''. Used for the plain sentence when prepare is asked anyway."""
    if not isinstance(rec,dict) or suggested_swap(rec,test_client,now) is not None:return ''
    raw=rec.get('changes')
    if not isinstance(raw,list):return ''
    start=_spell_start(rec)
    for n in range(len(raw)-1,-1,-1):
        c=raw[n]
        if isinstance(c,dict) and isinstance(c.get('scope'),dict) and c['scope'].get('role')=='replacement' and str(c.get('applied_at') or '')>start:
            b=_id_or_blank(c['scope'].get('replacement_ad_id'))
            if not b or not replacement_live(c,b,now):return ''
            trial=dict(rec,changes=raw[:n]+[dict(c,readback=None)]+raw[n+1:])
            return b if suggested_swap(trial,test_client,now) is not None else ''
    return ''
