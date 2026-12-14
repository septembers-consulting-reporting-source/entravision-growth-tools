"""Authenticated Meta management routes, using the existing Studio identity rails."""
import datetime as dt
import html
import json
import re
import secrets
import time
import requests
import hashlib
try:
    from . import meta_manage as core, studio_host as sh, date_control as _dc, write_land as W
except ImportError:
    import meta_manage as core, studio_host as sh, date_control as _dc, write_land as W

class MetaRefused(core.Unavailable):
    """Round 149 corrections: Meta answered and refused (an HTTP 4xx with
    an error body Meta does not mark transient, other than its unknown or
    temporarily unavailable codes). The same message as before for every
    existing caller, plus Meta's own words (`sentence`), so a write path
    can say it was refused as Meta said it (round 148 rule) instead of
    "did not answer"."""
    def __init__(self,message,sentence,code=None,subcode=None):
        super().__init__(message);self.sentence=sentence;self.code=code;self.subcode=subcode

# Meta's own error codes that mean it could not process the request, not
# that it refused it: unknown error, service temporarily unavailable.
UNANSWERED_CODES=frozenset((1,2))

def _leads(client):
    """Round 414 (section 8 round 4): the client's effective measurement mode is Leads."""
    try:
        import measurement_mode as module
    except ImportError:
        from portal import measurement_mode as module
    return module.effective((client or {}).get('measurement_mode'))==module.LEADS
def meta_sentence(e):
    """Meta's words for a refusal: the message it shows a person when it
    gives one, else its error message, with its code."""
    words=str(e.get('error_user_msg') or e.get('message') or '').strip()
    title=str(e.get('error_user_title') or '').strip()
    if title and words and not words.startswith(title):words=title+': '+words
    return (words[:400] or 'Meta refused the request.')+' (code '+str(e.get('code','?'))+(', subcode '+str(e.get('error_subcode')) if e.get('error_subcode') else '')+')'

class Graph:
    def __init__(self,client):
        from src import auth,config
        self.token=auth.meta_token(client);self.version=config.META_API_VERSION
        if not re.fullmatch(r'v\d+\.\d+',self.version):raise ValueError('Configure a supported Meta API version.')
    def __call__(self,method,path,params):
        # Round 398: the two read edges with an underscore (promote_pages,
        # leadgen_forms) and debug_token, read only, for the Meta create reads
        # (review S398-O3: named, not any edge of that shape).
        if not re.fullmatch(r'(act_)?\d+(/([a-z]+|promote_pages|leadgen_forms))?|debug_token',path):raise ValueError('Invalid Graph resource.')
        if method!='GET' and ('_' in path.split('/',1)[-1] if '/' in path else path=='debug_token'):raise ValueError('Invalid Graph resource.')
        p={k:json.dumps(v) if isinstance(v,(list,dict,bool)) else v for k,v in params.items()}
        try:
            r=requests.request(method,'https://graph.facebook.com/'+self.version+'/'+path,headers={'Authorization':'Bearer '+self.token},params=p if method=='GET' else None,data=p if method=='POST' else None,timeout=(4,25))
            body=r.json()
        except (requests.RequestException,ValueError):raise core.Unavailable('Meta request failed or timed out. Refresh to retry reads; reconcile uncertain writes before retrying.') from None
        if not r.ok or body.get('error'):
            e=body.get('error') or {}
            msg='Meta refused the request (code '+str(e.get('code',r.status_code))+', subcode '+str(e.get('error_subcode','unknown'))+'). Check account permissions, fields, breakdown compatibility or rate limits.'
            status=getattr(r,'status_code',None)
            if isinstance(e,dict) and e and isinstance(status,int) and 400<=status<500 and status not in (408,499) and e.get('is_transient') is not True and e.get('code') not in UNANSWERED_CODES:
                raise MetaRefused(msg,meta_sentence(e),e.get('code'),e.get('error_subcode'))
            raise core.Unavailable('Meta refused the request (code '+str(e.get('code',r.status_code))+', subcode '+str(e.get('error_subcode','unknown'))+'). Check account permissions, fields, breakdown compatibility or rate limits.')
        return body

def gate(client):
    from src import accounts,config
    if not config.WRITE_ENABLED or not sh._truthy(client.get('write_enabled')):raise ValueError('Writes are disabled for the service or this client.')
    # Round 130: the whole account fence (src/accounts.write_refusal).
    why=accounts.write_refusal(client,'meta')
    if why:raise ValueError(why)

def schedule_gate(client,change):
    """Round 370 (Meta 5 E2): an ad set budget or end time change is sent
    only when the client's meta_budget_send setting is on (off unless set).
    Status and name edits are not affected."""
    if core.is_schedule(change) and not sh._truthy((client or {}).get(core.SEND_FLAG)):
        raise ValueError(core.SEND_OFF)

def bid_gate(client,change):
    """Round 381 (Meta 5 F2): an ad set bid or minimum return change is
    sent only when the client's meta_bid_send setting is on (off unless
    set). Status, name, budgets and end times are not affected."""
    if core.is_bid(change) and not sh._truthy((client or {}).get(core.BID_SEND_FLAG)):
        raise ValueError(core.BID_SEND_OFF)

def test_gate(s,client,camp_id,level=None,change=None):
    """Round 395 (decisions Oct 17 section 9): on the client marked as the
    Meta test account (meta_test_client, off unless set), a change goes only
    to objects inside a paused campaign named TEST..., read fresh from Meta
    each time. Every other client is not affected."""
    if not sh._truthy((client or {}).get(core.TEST_FLAG)):return
    cid=str(camp_id or '')
    if not re.fullmatch(r'\d{1,30}',cid):raise ValueError('The campaign of this object is unknown, so nothing was sent to the Meta test account.')
    why=core.test_refusal(s.node('campaign',cid),level,change)
    if why:raise ValueError(why)

def swap_gate(client,change,item=None):
    """Round 384 (Meta 5 G2): an ad swap is sent only when the client's
    swap send setting (core.SWAP_SEND_FLAG) is on (off unless set). A stored half of a swap
    plan is a status change on an ad, so it is known by its half (item)."""
    swap=core.is_swap(change) or bool((item or {}).get('half')) or (item or {}).get('action') in core.SWAP_ACTIONS
    if swap and not sh._truthy((client or {}).get(core.SWAP_SEND_FLAG)):
        raise ValueError(core.SWAP_SEND_OFF)

SWAP_HALF=('half','id','change','action')

def swap_ask(change,ids):
    """The two ads of a swap ask, (pause, activate), or a ValueError. The
    selection must be exactly [pause, activate] as the change names them."""
    sw=change.get('swap') if isinstance(change,dict) and set(change)=={'swap'} else None
    if not isinstance(sw,dict) or set(sw)!={'pause','activate'}:
        raise ValueError('Ask for a swap as the ad to pause and the ad to turn on, and nothing else.')
    a,b=core.ident(sw['pause']),core.ident(sw['activate'])
    if a==b:raise ValueError('Choose two different ads to swap.')
    if [str(x) for x in ids]!=[a,b]:
        raise ValueError('The ads selected do not match the swap. Select the ad to pause, then the ad to turn on.')
    return a,b

def swap_reads(s,pause_id,activate_id):
    """Both ads, then their ad set and campaign (None when the ads do not
    name the same numeric parent; compile_swap then says why)."""
    pa,ac=s.node('ad',pause_id),s.node('ad',activate_id)
    sa,ca=str(pa.get('adset_id') or ''),str(pa.get('campaign_id') or '')
    adset=s.node('adset',sa) if re.fullmatch(r'\d{1,30}',sa) and sa==str(ac.get('adset_id') or '') else None
    camp=s.node('campaign',ca) if re.fullmatch(r'\d{1,30}',ca) and ca==str(ac.get('campaign_id') or '') else None
    return pa,ac,adset,camp,[x for x in (sa,ca) if re.fullmatch(r'\d{1,30}',x)]

# Review R469-1 (round 469): under a fatigue suggestion the replacement is
# named by the suggestion, so one Meta now shows on is said plainly instead of
# asking for another paused ad.
FATIGUE_ON_NOW='Ad {ad} is on in Meta now, so there is nothing to swap. To pause the tired ad, open Meta Manage without the suggestion.'

def swap_compile(s,db,slug,pause_id,activate_id,fatigue=False):
    """The rules on fresh reads: (compiled swap, pause read, activate read,
    campaign id). Lost answers waiting on either ad, their ad set or their
    campaign are passed to the rules, which refuse. fatigue: the pair comes
    from a creative fatigue suggestion (review R469-1)."""
    _LO,_LH,LM=_loops()
    pa,ac,adset,camp,parents=swap_reads(s,pause_id,activate_id)
    if fatigue is True and isinstance(ac,dict) and ac.get('status')=='ACTIVE':
        raise ValueError(FATIGUE_ON_NOW.format(ad=activate_id))
    waiting=LM.uncertain_items(db,slug,[pause_id,activate_id]+parents)
    out=core.compile_swap(s.account,pa,ac,adset=adset,campaign=camp,uncertain=list(waiting))
    return out,pa,ac,str(pa.get('campaign_id') or '')

def is_swap_plan(held):
    """A swap plan by its kind, its stored swap or words (round 384, S1),
    or any item that is a half of a swap."""
    h=held or {}
    if h.get('kind')=='swap' or h.get('swap') or h.get('words'):return True
    return any(isinstance(i,dict) and (i.get('half') or i.get('action') in core.SWAP_ACTIONS) for i in (held or {}).get('items') or [])

def ruled(change):
    """True for a change the round 369 or round 380 rules check again on
    fresh reads at apply and before a resend (budget, end time or bid)."""
    return core.is_schedule(change) or core.is_bid(change)

def same_check(level,current,change,item=None,fresh=None):
    """Round 381 (review R381-S1): a stored status or name item still
    compiles to itself; anything else (an altered plan) is False.
    Round 384: a stored half of a swap must equal the half the swap rules
    gave again on fresh reads (fresh), field for field."""
    if item is not None:
        if not isinstance(fresh,dict) or item.get('change')!=change:return False
        return {k:item.get(k) for k in SWAP_HALF}=={k:fresh.get(k) for k in SWAP_HALF}
    try:return core.compile_change(level,current,change)==change
    except ValueError:return False

def remaining_of(s,node,change):
    """Round 370 (review R370-S1): what is left of a lifetime budget, read
    on its own (budget_remaining moves as the ad set spends, so it is kept
    out of the snapshot read). Only read for a lifetime budget change."""
    if 'lifetime_budget' not in (change or {}):return None
    got=s.graph('GET',core.ident(node.get('id')),{'fields':'id,account_id,budget_remaining'}) or {}
    if str(got.get('account_id'))!=s.account or str(got.get('id'))!=str(node.get('id')):raise ValueError('Object does not belong to this connected ad account.')
    return got.get('budget_remaining')

def recheck(s,level,current,change,now,cache=None):
    """The rules again on today's reads for a prepared budget, end time or
    bid change (round 381): the checked change, or a ValueError
    (Unavailable for a read)."""
    camp=campaign_of(s,current,cache)
    return core.compile_change(level,current,change,campaign=camp,now=now,remaining=remaining_of(s,current,change))

def campaign_of(s,node,cache=None):
    """The ad set's campaign node read (once per campaign in a plan). The
    campaign must belong to the same account (Service.node checks it)."""
    cid=str((node or {}).get('campaign_id') or '')
    if not cid:raise ValueError('Ad set parent unavailable.')
    if cache is not None and cid in cache:return cache[cid]
    got=s.node('campaign',cid)
    if cache is not None:cache[cid]=got
    return got

# Round 132 (pass 3, L11 and L33): a Meta Manage change carries the follow up
# it came from (an origin, a pointer the server checks again) and the result
# lens it is measured under; apply writes one audit row per item, with the
# plan's nonce as its run id, and records each change it sent on its follow
# up. An item whose write answer was lost is not prepared again until the
# follow up's node read reconciles it.
LEVEL_PATHS={'campaign':'campaigns','adset':'adsets','ad':'ads'}
EVENT=re.compile(r'[A-Za-z0-9_.:-]{1,160}')

def _loops():
    try:
        import loops as LO,loop_hooks as LH,loop_meta as LM
    except ImportError:
        from portal import loops as LO,loop_hooks as LH,loop_meta as LM
    return LO,LH,LM

def lens_of(v,client):
    """The result event a change is measured under: the one the person had
    chosen on the page, else the client's pinned one ("" when neither)."""
    ev=v.get('event')
    if ev in (None,''):ev=client.get('meta_primary_action') or ''
    if ev and not EVENT.fullmatch(str(ev)):raise ValueError('Choose an exact result event.')
    return str(ev or '')

def origin_scope(db,slug,where,lens):
    """The scope of the follow up a change comes from ({} without one). A
    change sent from a follow up must fit it: the same result lens (checked
    here) and campaigns inside its scope (checked per object before Meta
    validates anything). The engine refuses it again when it is recorded."""
    if not where:return {}
    LO,_LH,_LM=_loops()
    try:rec=LO.get(db,slug,LO.loop_id(slug,where['kind'],where['key']))
    except Exception:rec=None  # an unread follow up is checked again when the change is recorded
    scope=(rec or {}).get('scope') or {}
    held=str(scope.get('lens') or '')
    if held and lens!=held:
        raise ValueError('This change comes from a follow up read under the result event '+held+'; it cannot be measured under '+(lens or 'no event')+'. Switch the result event back to '+held+', or open Meta Manage from a follow up for '+(lens or 'that event')+'.')
    return scope

def check_campaign(scope,campaign):
    camps={str(x) for x in (scope or {}).get('campaign_ids') or []}
    if camps and campaign and str(campaign) not in camps:
        raise ValueError('This object is in a campaign outside the follow up it came from. Prepare it from Meta Manage without the follow up.')

def _land_payload(land):
    land=land or {}
    return {k:land.get(k) for k in ('resent','resent_at','basis','reason') if k in land}

def audit_item(slug,actor,held,item,state,error='',land=None,row_id=''):
    """One write_log row per item, run id the plan nonce (never raises)."""
    try:
        from src.write import audit as _audit
        change=item.get('change') or {}
        _audit.record(run_id=held.get('nonce') or '',client_slug=slug,customer_id='act_'+str(held.get('account') or ''),
                      action=item['action'] if item.get('action') in core.SWAP_ACTIONS else core.write_action(change),
                      status={'applied':'APPLIED','unknown':'UNKNOWN','failed':'FAILED'}.get(state,'REFUSED'),
                      resource_names=['act_'+str(held.get('account'))+'/'+LEVEL_PATHS.get(held.get('level'),'objects')+'/'+str(item.get('id'))] if state=='applied' else [],
                      payload={'level':held.get('level'),'id':item.get('id'),'before':item.get('before'),'change':change,
                               'event':held.get('event') or '','origin':held.get('origin'),**({'land':_land_payload(land)} if land else {})},
                      message=((item.get('name') or str(item.get('id')))+': '+', '.join(k+' '+str(v) for k,v in sorted(change.items()))+(' ('+error+')' if error else ''))[:500],
                      actor=actor,row_id=row_id)
    except Exception:  # noqa: BLE001 - an audit failure never masks the write result
        pass

def record_item(db,slug,actor,held,item,state,land=None):
    """The change on its follow up: the origin's, else a Meta change follow
    up keyed by the object and its lens. Never raises into the route."""
    try:
        LO,LH,LM=_loops()
        level,acct,lens=held.get('level'),str(held.get('account') or ''),str(held.get('event') or '')
        scope={'platform':'meta','account':acct,'timezone':held.get('tz') or '','level':level,'entity_id':str(item['id']),
               'campaign_ids':[str(item['campaign_id'])] if item.get('campaign_id') else [],'currency':held.get('currency') or ''}
        if lens:scope['lens']=lens
        measure=dict(LM.RESULT_SPEC,label='cost per '+lens,currency=held.get('currency') or '') if lens else None
        res='act_'+acct+'/'+LEVEL_PATHS.get(level,'objects')+'/'+str(item['id'])
        where=held.get('origin') or None
        change={'kind':'meta','path':'meta_manage','run_id':held.get('nonce') or '',
                'receipt':{'approval_id':held.get('nonce') or '','resource_names':[res],'platform_answer':('read back' if str((land or {}).get('basis') or '').startswith('read back') else 'success') if state=='applied' else 'unknown'},
                'by':actor,'scope':scope,'before':dict(item.get('before') or {}),
                'after':dict(item.get('change') or {},delivery=state,id=str(item['id']),level=level,object_name=item.get('name'),fields=sorted(item.get('change') or {})),
                'cites':list((where or {}).get('cites') or []),'measure':measure}
        if where:
            kind,key,sighting=where['kind'],where['key'],None
        else:
            kind,key='meta_change',(str(level)+':'+str(item['id'])+'|'+lens)[:200]
            words=', '.join(k+' '+str(v) for k,v in sorted((item.get('change') or {}).items()))
            sighting={'kind':kind,'key':key,'read':'change','severity':'low',
                      'title':('Meta '+str(level)+' '+str(item.get('name') or item['id'])+': '+words)[:200],
                      'sentence':'A change applied through Meta Manage, followed until Meta shows it'+(' and its result is measured under '+lens+'.' if lens else '.'),
                      'lines':['Run '+str(held.get('nonce') or '')[:12]+': '+words+('; the write answer was lost, so it is read back before anything is sent again.' if state=='unknown' else '.')],
                      'facts':{'level':level,'id':str(item['id']),'change':item.get('change'),'delivery':state},
                      'premise':{'level':level,'id':str(item['id'])},'scope':scope,'measure':measure}
        return LH.record_change(db,slug,kind=kind,key=key,change=change,actor=actor,sighting=sighting)
    except Exception:  # noqa: BLE001 - the write already happened; the audit row keeps it
        return None

# Round 221 (every write must land, slice 3a): an item whose answer from Meta
# was lost is read on the object at once; proven absent, it is sent once more
# (within write_land.UPDATE_RESEND_WINDOW, under an atomic claim) and read
# again. APPLIED is recorded as applied; FAILED gets a FAILED audit row, one
# alert and no follow up; a read that cannot tell stays unknown, so the
# follow up's readback and uncertain_items keep working as before.
CLAIMS='write_land_claims'

def _now():return dt.datetime.now(dt.timezone.utc)

def _exists(e):return type(e).__name__ in ('Exists','AlreadyExists','Conflict') or getattr(e,'code',None)==409

def meta_claimer(db,nonce,item_id,now):
    """claim() -> True for exactly one caller per plan and object, ever."""
    key='meta_'+hashlib.sha256((str(nonce)+'|'+str(item_id)).encode()).hexdigest()[:40]
    def claim():
        try:
            db.collection(CLAIMS).document(key).create({'run_id':str(nonce)[:120],'id':str(item_id),'at':now.isoformat(timespec='seconds')})
            return True
        except Exception as e:  # noqa: BLE001
            if _exists(e):return False
            raise   # write_land: an unclaimed resend never runs
    return claim

def meta_resender(s,c,item,fresh_client=None,swap_ready=None):
    """resend() -> the same edit through the same Graph and switches. Meta's
    refusal is write_land.Refused with Meta's words; anything else is a lost
    answer, and the rule reads again. Round 375 (Codex C370-2): when our own
    switches or checks stop the resend, it is write_land.RetryProhibited:
    nothing is sent again, but the first send is still read back."""
    def resend():
        c_now=c
        if fresh_client is not None:
            # Round 384 (N1) for swap halves; round 385 (Codex C381-1) for
            # every item: the client row is read again right before a resend,
            # so a flag switched off since the first send stops it. A read
            # that fails or comes back empty sends nothing.
            try:c_now=fresh_client()
            except Exception as e:raise W.RetryProhibited('Not sent again: the client settings could not be read.') from e
            if not isinstance(c_now,dict) or not c_now:raise W.RetryProhibited('Not sent again: the client settings could not be read.')
            # Round 385: the account the first send went to must still be
            # the client's connected ad account.
            try:same_account=core.account(c_now)==core.ident(str(getattr(s,'account','') or ''))
            except ValueError:same_account=False
            if not same_account:raise W.RetryProhibited('Not sent again: the connected ad account changed since the first send.')
        try:gate(c_now);schedule_gate(c_now,item.get('change'));bid_gate(c_now,item.get('change'));swap_gate(c_now,item.get('change'),item)
        except ValueError as e:raise W.RetryProhibited(str(e)) from e
        # Round 395 (review B1): the Meta test account guard again before a
        # resend, on a fresh campaign read; a read that fails sends nothing.
        try:test_gate(core.Service(s.graph,s.account),c_now,item.get('campaign_id'),None,item.get('change'))
        except core.Unavailable as e:raise W.RetryProhibited('Not sent again: the TEST campaign could not be read again.') from e
        except ValueError as e:raise W.RetryProhibited('Not sent again: '+str(e)) from e
        if item.get('half')=='pause':
            # Round 386 (Codex C384-1): the pause half is sent again only when
            # a fresh read shows the ad turned on can take over.
            if swap_ready is None:raise W.RetryProhibited('Not sent again: the ad turned on was not read again, so the running ad was left on.')
            try:swap_ready()
            except core.Unavailable as e:raise W.RetryProhibited('Not sent again: the ads could not be read again, so the running ad was left on.') from e
            except ValueError as e:raise W.RetryProhibited('Not sent again: '+str(e)) from e
        if item.get('half') or item.get('action') in core.SWAP_ACTIONS:
            # Round 384: a half of a swap is resent only as itself.
            want={'activate':({'status':'ACTIVE'},core.SWAP_ACTIONS[0]),'pause':({'status':'PAUSED'},core.SWAP_ACTIONS[1])}.get(item.get('half'))
            if want is None or (item.get('change'),item.get('action'))!=want:
                raise W.RetryProhibited('Not sent again: this plan no longer matches what was checked.')
        elif ruled(item.get('change')):
            # Round 370 (review R370-S2): a resend runs the rules again on
            # fresh reads; anything that no longer passes, or a read that
            # fails, is a refusal of ours and nothing is sent again. Round
            # 381: bids the same way, behind meta_bid_send.
            try:
                svc=core.Service(s.graph,s.account);cur=svc.node('adset',item['id'])
                again=recheck(svc,'adset',cur,item['change'],_now())
            except ValueError as e:raise W.RetryProhibited('Not sent again: '+str(e)) from e
            if again!=item['change']:raise W.RetryProhibited('Not sent again: the ad set or its campaign changed since the first send.')
        else:
            # Round 381 (technical review, S1 on the resend): a status or
            # name item is checked again too; the check does not depend on
            # the level.
            try:same=core.compile_change('campaign',{},item.get('change'))==item.get('change')
            except ValueError:same=False
            if not same:raise W.RetryProhibited('Not sent again: this plan no longer matches what was checked.')
        try:response=s.graph('POST',item['id'],item['change'])
        except MetaRefused as e:raise W.Refused(e.sentence or 'Meta refused the change.','meta') from e
        if response.get('success') is not True:raise core.Unavailable('Meta write acknowledgement missing.')
        return []
    return resend

def _mlp():
    try:import meta_land_pass as MLP
    except ImportError:from portal import meta_land_pass as MLP
    return MLP

def _land_hook(name,*a,**k):
    """Round 222 (slice 3b): the watch entry the Brain's scheduled pass
    settles (meta_land_pass). Never raises into the route."""
    try:return getattr(_mlp(),name)(*a,**k)
    except Exception:  # noqa: BLE001 - the answer and its audit row stand
        return None

def _land_row(slug,nonce,item,result):
    """The idempotent row id for a land verdict (shared with the pass)."""
    if not result.get('land') or result.get('state') not in ('applied','failed'):return ''
    return _land_hook('row_id',slug,nonce,item['id'],result['state'].upper()) or ''

def swap_ready_reader(s,held):
    """Round 386 (Codex C384-1): a callable that reads both ads of a swap plan
    again and runs core.swap_replacement_ready on them. None when the plan is
    not a swap with both ads named."""
    sw=(held or {}).get('swap') if isinstance(held,dict) else None
    if not isinstance(sw,dict):return None
    try:a,b=core.ident(sw.get('pause')),core.ident(sw.get('activate'))
    except ValueError:return None
    svc=s if hasattr(s,'node') else core.Service(s.graph,s.account)
    def ready():
        return core.swap_replacement_ready(svc.node('ad',a),svc.node('ad',b))
    return ready

def land_item(db,s,c,held,item,sent_at,first_error,fresh_client=None):
    """The rule for one item whose send raised after it went out."""
    refused=first_error.sentence if isinstance(first_error,MetaRefused) else ''
    now=_now()
    read=lambda:W.check_meta_node(s.graph,s.account,item['id'],item['change'],item.get('before') or {})
    ready=swap_ready_reader(s,held) if item.get('half')=='pause' else None
    return W.land_meta(read,resend=meta_resender(s,c,item,fresh_client,ready),claim=meta_claimer(db,held.get('nonce') or '',item['id'],now),
                       now=now,sent_at=sent_at,refused=refused)

def install(app,host,shell):
    from flask import Blueprint,request,jsonify,current_app
    from itsdangerous import URLSafeTimedSerializer,BadSignature,SignatureExpired
    bp=Blueprint('meta_manage',__name__)
    def authorized(slug,write=False):
        actor=host.authorize(slug,write=write)
        if write:host.verify_csrf(request)
        c=host._client_row(slug)
        if not c:raise ValueError('Client not found.')
        if any(sh._truthy(c.get(k)) for k in ('sample','sample_mode')):raise ValueError('Use the offline preview for sample accounts.')
        # Round 130: a client that reads only some campaigns of its Meta
        # account neither lists it live (other clients' campaigns) nor changes it.
        from src import accounts
        why=accounts.write_refusal(c,'meta')
        if why:raise ValueError(why)
        return actor,c,core.Service(Graph(c),core.account(c))
    def body():
        if request.content_length and request.content_length>30000:raise ValueError('Request too large.')
        v=request.get_json(silent=True)
        if not isinstance(v,dict):raise ValueError('JSON object required.')
        return v
    def collection(slug):return sh._db().collection('clients').document(slug).collection('meta_manage_plans')
    def signer():
        if not current_app.secret_key:raise ValueError('Session signing key is not configured.')
        return URLSafeTimedSerializer(current_app.secret_key,salt='september-meta-page-v1')
    @bp.errorhandler(ValueError)
    def bad(e):return jsonify(state='unavailable',error=str(e)),503 if isinstance(e,core.Unavailable) else 400
    @bp.after_request
    def private(response):response.headers['Cache-Control']='private, no-store';return response
    @bp.get('/c/<slug>/meta/manage')
    def page(slug):
        actor=host.authorize(slug);c=host._client_row(slug) or {}
        # Round 132: opened from a follow up, the page keeps its lens and sends
        # its origin with a prepared change (checked again on the server).
        _LO,LH,_LM=_loops();where=LH.origin({'kind':request.args.get('origin_kind'),'key':request.args.get('origin_key')})
        ev=request.args.get('event') or '';ev=ev if EVENT.fullmatch(ev) else ''
        # Round 451 (Meta 5 slice H): opened from a creative fatigue follow up
        # whose replacement ad has been entered, on the Meta test account only,
        # the page opens on that ad set with the swap prepared. The pair is read
        # from the follow up itself, never from the address, and prepare checks
        # every swap rule and the TEST guard again.
        suggest=None
        if where and where.get('kind')=='fatigue' and sh._truthy(c.get(core.TEST_FLAG)):
            try:rec=_LO.get(sh._db(),slug,_LO.loop_id(slug,'fatigue',where['key']))
            except Exception:rec=None  # an unread follow up offers nothing; the page works as before
            try:sw=core.suggested_swap(rec,True)
            except Exception:sw=None  # review R453-4: a broken record offers nothing; the page opens
            if sw:suggest={'swap':{'pause':sw['pause'],'activate':sw['activate']},'campaign':sw['campaign'],'adset':sw['adset']}
        cfg=html.escape(json.dumps({'slug':slug,'actor':actor,'csrf':host.csrf_token(slug,actor),'name':c.get('client_name',slug),'event':ev or c.get('meta_primary_action') or '',**({'origin':where} if where else {}),**({'suggest':suggest} if suggest else {}),**({'mode':'leads'} if _leads(c) else {})}),quote=True)
        return shell(c.get('client_name',slug),'<div id="meta-manage" data-config="'+cfg+'"></div>',title='Manage campaigns · Meta')
    @bp.get('/c/<slug>/meta/manage/data')
    def data(slug):
        actor,c,s=authorized(slug);args=request.args
        scope={k:args.get(k,'') for k in ('level','start','end','event','campaign','adset')};scope['level']=scope['level'] or 'campaign'
        # Round 127 (Jefe: the campaigns "took a while" to show): the account
        # record is read once and handed to the listing, and the campaign
        # name catalog for the CRM columns is read while the listing runs.
        meta=None
        # Round 146: a preset of the one date control (the page's first read)
        # is dated here, in the ad account's own timezone, by the calculation
        # every page uses; the next page carries the dates it answered with.
        preset=args.get('preset','') if not args.get('cursor') else ''
        if preset or not scope['start'] or not scope['end']:
            meta=s.graph('GET','act_'+s.account,{'fields':'id,name,currency,timezone_name'})
            from zoneinfo import ZoneInfo
            today=dt.datetime.now(ZoneInfo(meta['timezone_name'])).date()
            got=_dc.preset_window(preset or '28',today)
            if got is None:raise ValueError('Unsupported date range.')
            scope.update(start=str(got[0]),end=str(got[1]))
        after=''
        if args.get('cursor'):
            try:held=signer().loads(args['cursor'],max_age=1800)
            except (BadSignature,SignatureExpired):raise ValueError('Page cursor expired or is invalid.')
            if held['scope']!=scope or held['account']!=s.account or held['actor']!=actor or held['slug']!=slug:raise ValueError('Page cursor belongs to another scope.')
            after=held['after']
        from concurrent.futures import ThreadPoolExecutor
        pool=ThreadPoolExecutor(max_workers=1)
        try:
            catalog=pool.submit(meta_catalog,c) if scope['level']=='campaign' else None
            out=s.listing(**scope,after=after,meta=meta)
            if out['next']:out['next']=signer().dumps(dict(scope=scope,account=s.account,actor=actor,slug=slug,after=out['next']))
            # Round 111: what the CRM says happened to the people each campaign
            # brought in, on the campaign level only. A failed read fills the
            # cells with its reason and never costs the listing.
            if scope['level']=='campaign':
                out['crmNote']=crm_columns(slug,actor,c,out,catalog=catalog)
        finally:
            # A listing that failed answers at once; the catalog read is not
            # waited for (the one that succeeded already waited in crm_columns).
            pool.shutdown(wait=False,cancel_futures=True)
        return jsonify(out)
    def crm_columns(slug,actor,c,out,catalog=None):
        try:
            from . import crm_join as cj
        except ImportError:
            import crm_join as cj
        feed=getattr(host,'_crm_outcomes',None)
        if feed is None:
            return cj.attach_meta(out['rows'],{'state':'unavailable','reason':'The CRM is not connected to this workspace.'})
        try:
            code,crm=feed(slug,actor,out['window']['since'],out['window']['until'])
        except Exception as e:  # noqa: BLE001 - the reason goes in the cells
            return cj.attach_meta(out['rows'],{'state':'unavailable','reason':'The CRM read failed ('+type(e).__name__+').'})
        if code!=200:
            return cj.attach_meta(out['rows'],{'state':'unavailable','reason':'The CRM read answered '+str(code)+'.'})
        pipeline=(c.get('report_config') or {}).get('pipeline') or ((host._client_doc(slug) or {}).get('report_config') or {}).get('pipeline') or {}
        model=request.args.get('crmModel') or 'first'
        # Round 112 (Codex R03): resolve names against the whole account's
        # campaign list, not the loaded page, so one CRM bucket can never be
        # given to two campaigns that share a name on different pages.
        catalog=catalog.result() if catalog is not None else meta_catalog(c)
        return cj.attach_meta(out['rows'],cj.campaign_counts(crm,pipeline,'meta',model),catalog=catalog)
    def meta_catalog(c):
        try:
            g=Graph(c);acct='act_'+core.account(c);params={'fields':'id,name','limit':500};out=[]
            for _ in range(20):
                body=g('GET',acct+'/campaigns',params)
                out+=[{'id':str(x.get('id') or ''),'name':x.get('name') or ''} for x in body.get('data') or []]
                after=((body.get('paging') or {}).get('cursors') or {}).get('after')
                if not after or not (body.get('paging') or {}).get('next'):return out
                params=dict(params,after=after)
            return None
        except Exception:  # noqa: BLE001 - the note says names were checked on this page only
            return None
    @bp.get('/c/<slug>/meta/manage/breakdown')
    def breakdown(slug):
        _,_,s=authorized(slug);a=request.args;level=a.get('level','');r=s.node(level,a.get('id'));account=s.graph('GET','act_'+s.account,{'fields':'timezone_name'})
        window,_=core.dates(a.get('start',''),a.get('end',''),account['timezone_name']);event=a.get('event','');kind=a.get('kind','placement')
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',event):raise ValueError('Choose an exact result event.')
        rows=s.insights(level,[str(r['id'])],window,event,kind)
        return jsonify(state='complete',rows=[dict(dimensions={k:v.get(k) for k in core.BREAKDOWNS[kind]},metrics=core.metrics(v,event)) for v in rows],note='One supported breakdown at a time. Meta may withhold conversion metrics. Reach is not additive.')
    @bp.get('/c/<slug>/meta/manage/events')
    def events(slug):
        _,c,s=authorized(slug)
        account=s.graph('GET','act_'+s.account,{'fields':'timezone_name'})
        from zoneinfo import ZoneInfo
        yesterday=dt.datetime.now(ZoneInfo(account['timezone_name'])).date()-dt.timedelta(days=1)
        window={'since':str(yesterday-dt.timedelta(days=27)),'until':str(yesterday)}
        rows,cursor=core.page_data(s.graph('GET','act_'+s.account+'/insights',{'level':'account','fields':'actions','time_range':window,'use_account_attribution_setting':True,'action_report_time':'impression','limit':100}))
        if cursor:raise core.Unavailable('Event discovery was incomplete. Configure the default result in account settings.')
        names={a['action_type'] for row in rows for a in row.get('actions',[]) if isinstance(a,dict) and isinstance(a.get('action_type'),str)}
        default=c.get('meta_primary_action') or ''
        if default:names.add(default)
        return jsonify(events=sorted(names),default=default,window=window,note='Events observed in the last 28 completed days plus your configured default. Aliases are separate and are never summed.')
    @bp.post('/c/<slug>/meta/manage/prepare')
    def prepare(slug):
        actor,c,s=authorized(slug,True);gate(c);v=body();level=v.get('level');ids=v.get('ids')
        if not isinstance(ids,list) or not 1<=len(ids)<=20:raise ValueError('Select 1–20 distinct objects.')
        ids=[core.ident(id) for id in ids]
        if len(set(ids))!=len(ids):raise ValueError('Select distinct objects.')
        _LO,LH,LM=_loops();lens=lens_of(v,c);where=LH.origin(v.get('origin'))
        # Round 451 (review R451-2): a fatigue follow up's scope names one ad,
        # not a list of campaigns, so the origin scope check cannot hold a
        # change to it. Under a fatigue origin only the swap that follow up
        # names is prepared, read from the follow up here.
        if where and where.get('kind')=='fatigue':fatigue_pair(slug,c,v.get('change'),where)
        if core.is_swap(v.get('change')):return prepare_swap(slug,actor,c,s,v,level,ids,lens,where)
        sched=core.is_schedule(v.get('change'));bid=core.is_bid(v.get('change'))
        # Round 381: a bid plan is held by a lost answer the way a budget plan is.
        now=_now() if sched or bid else None
        waiting=LM.uncertain_items(sh._db(),slug,ids,now=now,schedule=sched or bid)
        if waiting:raise ValueError(' '.join(waiting.values())+' Refresh after the next read, or reconcile it in Ads Manager.')
        oscope=origin_scope(sh._db(),slug,where,lens)
        items=[];camps={}
        for id in ids:
            r=s.node(level,id)
            # Round 370: a budget or end time change reads the ad set's
            # campaign (Advantage campaign budget) before the rules run.
            # Round 381: a bid change too (the campaign may carry the strategy).
            if (sched or bid) and level=='adset':change=recheck(s,level,r,v.get('change'),now,camps)
            else:change=core.compile_change(level,r,v.get('change'))
            camp=str(id) if level=='campaign' else str(r.get('campaign_id') or '');check_campaign(oscope,camp)
            test_gate(s,c,camp,level,change)   # round 395
            validation=s.graph('POST',core.ident(id),dict(change,execution_options=['validate_only']))
            if validation.get('success') is not True:raise core.Unavailable('Meta did not explicitly confirm validation. Nothing was applied.')
            items.append(dict(id=str(id),name=r.get('name'),before={k:r.get(k) for k in change},snapshot=core.digest(r),change=change,campaign_id=camp))
        try:meta=s.graph('GET','act_'+s.account,{'fields':'currency,timezone_name'}) or {}
        except (ValueError,core.Unavailable):meta={}
        nonce=secrets.token_urlsafe(24);held=dict(actor=actor,account=s.account,level=level,items=items,created=time.time(),state='validated',results=[],event=lens,origin=where,tz=str(meta.get('timezone_name') or c.get('tz') or ''),currency=str(meta.get('currency') or '').upper(),kind='schedule' if sched else 'bid' if bid else 'status_name')
        collection(slug).document(nonce).create(held)
        note='Review every change. Activating a campaign may resume its active descendants. Separate object writes are not atomic.'
        send_on=True
        if sched or bid:
            try:schedule_gate(c,v.get('change'));bid_gate(c,v.get('change'));swap_gate(c,v.get('change'))
            except ValueError as e:send_on=False;note=str(e)
        return jsonify(planId=nonce,items=items,compileOk=True,metaValidateOk=True,expiresIn=600,sendOn=send_on,note=note)
    def fatigue_pair(slug,c,change,where):
        """Round 451 (review R451-2): the swap a fatigue follow up names, or
        a ValueError. Read from the follow up, on the test client only."""
        _LO,_LH,_LM=_loops()
        try:rec=_LO.get(sh._db(),slug,_LO.loop_id(slug,'fatigue',where['key']))
        except Exception as e:raise core.Unavailable('The creative fatigue suggestion could not be read just now. Nothing was prepared.') from e
        now=dt.datetime.now(dt.timezone.utc)   # round 469: one clock for both reads of the rule
        sw=core.suggested_swap(rec,sh._truthy(c.get(core.TEST_FLAG)),now)
        if not sw:
            # Review R451-4: a replacement Meta last showed on is said plainly.
            live=core.live_replacement(rec,sh._truthy(c.get(core.TEST_FLAG)),now)
            if live:raise ValueError('Ad '+live+' was already on when Meta was last read, so there is nothing to swap. To pause the tired ad, open Meta Manage without the suggestion.')
            raise ValueError('This creative fatigue suggestion has no swap ready to prepare here. Open Meta Manage without the suggestion to make other changes.')
        ask=(change or {}).get('swap') if core.is_swap(change) else None
        if not isinstance(ask,dict) or str(ask.get('pause') or '')!=sw['pause'] or str(ask.get('activate') or '')!=sw['activate']:
            raise ValueError('This suggestion is the swap of ad '+sw['pause']+' for ad '+sw['activate']+'. Prepare that swap, or open Meta Manage without the suggestion to make other changes.')
    def prepare_swap(slug,actor,c,s,v,level,ids,lens,where):
        """Round 384 (Meta 5 G2): one swap of two ads per plan, checked by
        the round 383 rules on fresh reads, each half validated with Meta,
        stored in the rules' order (turn on first, then pause)."""
        if level!='ad':raise ValueError('A swap is prepared on ads only.')
        pause_id,activate_id=swap_ask(v.get('change'),ids)
        oscope=origin_scope(sh._db(),slug,where,lens)
        out,pa,ac,camp=swap_compile(s,sh._db(),slug,pause_id,activate_id,fatigue=(where or {}).get('kind')=='fatigue')   # review R469-1
        check_campaign(oscope,camp)
        test_gate(s,c,camp,'ad')   # round 395
        reads={pause_id:pa,activate_id:ac};items=[]
        for half in out['items']:
            r=reads[half['id']]
            validation=s.graph('POST',core.ident(half['id']),dict(half['change'],execution_options=['validate_only']))
            if validation.get('success') is not True:raise core.Unavailable('Meta did not explicitly confirm validation. Nothing was applied.')
            items.append(dict(id=half['id'],name=r.get('name'),before={'status':r.get('status')},snapshot=core.digest(r),
                              change=dict(half['change']),campaign_id=camp,half=half['half'],action=half['action']))
        try:meta=s.graph('GET','act_'+s.account,{'fields':'currency,timezone_name'}) or {}
        except (ValueError,core.Unavailable):meta={}
        nonce=secrets.token_urlsafe(24)
        held=dict(actor=actor,account=s.account,level='ad',items=items,created=time.time(),state='validated',results=[],event=lens,origin=where,
                  tz=str(meta.get('timezone_name') or c.get('tz') or ''),currency=str(meta.get('currency') or '').upper(),kind='swap',
                  swap={'pause':pause_id,'activate':activate_id},words=out['words'])
        collection(slug).document(nonce).create(held)
        note=out['words']+'. The ad is turned on first; the other is paused only after that succeeds.'
        send_on=True
        try:swap_gate(c,v.get('change'))
        except ValueError as e:send_on=False;note=str(e)
        return jsonify(planId=nonce,items=items,compileOk=True,metaValidateOk=True,expiresIn=600,sendOn=send_on,note=note)
    def swap_fresh(s,slug,held):
        """Round 384: before the first half is sent, the swap rules again on
        fresh reads of both ads and their parents; the stored halves must be
        exactly what they give now. A ValueError otherwise."""
        sw=held.get('swap') or {}
        try:
            out,_pa,_ac,_camp=swap_compile(s,sh._db(),slug,core.ident(sw.get('pause')),core.ident(sw.get('activate')))
        except core.Unavailable:raise
        except ValueError as e:raise ValueError('The checks no longer pass: '+str(e)) from e
        stored=[{k:i.get(k) for k in SWAP_HALF} for i in held.get('items') or []]
        if stored!=[{k:i.get(k) for k in SWAP_HALF} for i in out['items']]:
            raise ValueError('The checks no longer pass: this plan no longer matches the ads as Meta shows them now. Prepare a fresh plan.')
        return {i['id']:i for i in out['items']}
    @bp.post('/c/<slug>/meta/manage/apply')
    def apply(slug):
        actor,c,s=authorized(slug,True);gate(c);v=body();id=v.get('planId','')
        if not re.fullmatch(r'[A-Za-z0-9_-]{20,80}',id) or v.get('confirm') is not True:raise ValueError('Confirm the prepared plan.')
        from google.cloud import firestore
        ref=collection(slug).document(id)
        @firestore.transactional
        def claim(tx):
            snap=ref.get(transaction=tx);h=snap.to_dict() if snap.exists else None
            if not h or h['actor']!=actor or h['account']!=s.account:raise ValueError('Prepared plan not found for this person and account.')
            if h['state']!='validated':return h,False
            if time.time()-h['created']>600:raise ValueError('Prepared plan expired. Validate again.')
            # Round 370: a schedule plan is refused before it is claimed while
            # the send flag is off, so the plan stays as it was.
            # Round 381: a bid plan the same way, while meta_bid_send is off.
            # Round 384: a swap plan the same way, while the swap send setting is off.
            if is_swap_plan(h):swap_gate(c,{'swap':h.get('swap')})
            for i in h.get('items') or []:schedule_gate(c,i.get('change'));bid_gate(c,i.get('change'));swap_gate(c,i.get('change'),i)
            tx.update(ref,{'state':'applying'});return h,True
        held,claimed=claim(sh._db().transaction())
        if not claimed:return jsonify(state=held['state'],results=held.get('results',[]),note='This plan was already claimed. Refresh and reconcile; do not resend uncertain writes.')
        results=[];held=dict(held,nonce=id)
        _LO,_LH,LM=_loops();sched=any(ruled(i.get('change')) for i in held['items'])
        waiting=LM.uncertain_items(sh._db(),slug,[i['id'] for i in held['items']],now=_now() if sched else None,schedule=sched)
        swap=is_swap_plan(held);fresh=None
        for n,item in enumerate(held['items']):
            sent=False
            try:
                if item['id'] in waiting:raise ValueError(waiting[item['id']])
                # Round 370 (review R370-T1): the client row is read again
                # before each item, so switching a flag off stops the rest.
                c=host._client_row(slug) or {}
                gate(c);schedule_gate(c,item['change']);bid_gate(c,item['change']);swap_gate(c,item['change'],item)
                # Round 385 (review S2): the plan's ad account must still be
                # the client's connected ad account before each item.
                try:same_account=core.account(c)==core.ident(str(s.account or ''))
                except ValueError:same_account=False
                if not same_account:raise ValueError('The connected ad account changed since this plan was prepared. Nothing more was sent.')
                # Round 395: the Meta test account guard, on a fresh campaign read.
                test_gate(s,c,item.get('campaign_id'),held.get('level'),item.get('change'))
                if swap:
                    swap_gate(c,{'swap':held.get('swap')})
                    # Round 384: the swap rules run again on fresh reads of both
                    # ads and their parents before the first half is sent.
                    if n==0:fresh=swap_fresh(s,slug,held)
                    if held.get('level')!='ad' or fresh is None:raise ValueError('This plan no longer matches what was checked. Prepare a fresh plan.')
                    if item.get('half')=='pause':
                        # Round 386 (Codex C384-1): the ad just turned on is
                        # read again; the running ad is paused only when Meta
                        # shows the replacement can take over.
                        ready=swap_ready_reader(s,held)
                        if ready is None:raise ValueError('This plan no longer matches what was checked. Prepare a fresh plan.')
                        ready()
                current=s.node(held['level'],item['id'])
                if core.digest(current)!=item['snapshot']:raise ValueError('Object changed since validation. Prepare a fresh plan.')
                if ruled(item['change']):
                    # Round 370: the rules run again on today's reads (the
                    # campaign may have taken the budget, the end time may now
                    # be too close); anything different is refused unsent.
                    # Round 381: a bid the same way (the strategy or the
                    # campaign budget may have changed).
                    try:again=recheck(s,held['level'],current,item['change'],_now())
                    except core.Unavailable:raise  # review R370-T3: a read that failed says so
                    except ValueError as e:raise ValueError('The checks no longer pass: '+str(e)) from e
                    # A safeguard (review R370-T2): with the snapshot unchanged
                    # the rules give the prepared change or refuse; this only
                    # fires if a later rule rewrites a value.
                    if again!=item['change']:raise ValueError('The ad set or its campaign changed since validation. Prepare a fresh plan.')
                elif not same_check(held['level'],current,item['change'],*((item,(fresh or {}).get(item['id'])) if swap else ())):
                    # Round 381 (review R381-S1): a status or name item is
                    # checked again too, so a stored plan that was altered
                    # after prepare (a bid strategy, say) is never sent. A
                    # resend only repeats what passed here.
                    raise ValueError('This plan no longer matches what was checked. Prepare a fresh plan.')
                validation=s.graph('POST',item['id'],dict(item['change'],execution_options=['validate_only']))
                if validation.get('success') is not True:raise ValueError('Meta validation not confirmed.')
                ref.update({'inFlight':item['id']});sent_at=_now();sent=True
                _land_hook('sending',sh._db(),slug,id,item['id'],sent_at)
                response=s.graph('POST',item['id'],item['change'])
                if response.get('success') is not True:raise core.Unavailable('Meta write acknowledgement missing.')
                results.append(dict(id=item['id'],state='applied',change=item['change']))
            except (ValueError,core.Unavailable) as e:
                if not sent:results.append(dict(id=item['id'],state='refused',error=str(e)))
                else:
                    first_refused=(e.sentence or 'Meta refused the change.') if isinstance(e,MetaRefused) else ''
                    # Round 222: the entry exists before the rule reads (review R222-7).
                    _land_hook('start',sh._db(),slug,id,item['id'],now=sent_at,sent_at=sent_at,first_refused=first_refused)
                    try:rec=land_item(sh._db(),s,c,held,item,sent_at,e,lambda:host._client_row(slug))
                    except Exception as le:  # noqa: BLE001 - review R221-3: never a 500 after a sent write
                        rec={'state':W.PENDING,'land_error':type(le).__name__}
                        if first_refused:rec['first_refused']=first_refused[:300]  # review R222-5
                    if rec['state']==W.APPLIED:
                        results.append(dict(id=item['id'],state='applied',change=item['change'],basis=rec.get('basis') or 'read back',land=rec))
                    elif rec['state']==W.FAILED:
                        results.append(dict(id=item['id'],state='failed',error=(rec.get('why','')+' '+rec.get('fix','')).strip(),land=rec))
                        try:W.queue_alerts(sh._db(),rec,slug=slug,run_id=id,what='A Meta Ads change through Meta Manage ('+'|'.join(sorted(item['change']))+')')
                        except Exception as ae:  # noqa: BLE001 - the result still says FAILED
                            results[-1]['alert']='not queued ('+type(ae).__name__+')'
                            current_app.logger.warning('meta manage write alert not queued: %s',type(ae).__name__)
                    else:
                        results.append(dict(id=item['id'],state='unknown',error=str(e),land=rec))
            ref.update({'results':results,'inFlight':None})
            audit_item(slug,actor,held,item,results[-1]['state'],results[-1].get('error',''),land=results[-1].get('land'),row_id=_land_row(slug,id,item,results[-1]))
            if results[-1].get('land'):
                # After the row and the alert (review R222-1): the verdict on the entry.
                _land_hook('finish',sh._db(),slug,id,item['id'],results[-1]['land'],now=None,sent_at=sent_at)
            if results[-1]['state']!='applied':break
        state='complete' if len(results)==len(held['items']) and all(r['state']=='applied' for r in results) else 'needs_reconciliation'
        ref.update({'state':state,'finished':time.time()})
        for item,r in zip(held['items'],results):
            if r['state'] in ('applied','unknown'):record_item(sh._db(),slug,actor,held,item,r['state'],land=r.get('land'))
        return jsonify(state=state,results=results)
    app.register_blueprint(bp)
