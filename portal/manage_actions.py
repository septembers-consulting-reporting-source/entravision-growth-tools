"""Authorized reads, approval and atomic single-use execution for Manage."""
import hashlib
import json
import secrets
import time
from src.write import manage as writer


def _cm():
    try: import cm_host
    except ImportError: from portal import cm_host
    return cm_host


# Round 806 (survey round 6, patch 3): this module no longer imports
# studio_host, loop_hooks, msads_change or negative_review. It asks the host
# object (cm_host.HostServices) for them. A caller's host that is a
# HostServices answers: the live Manage routes pass a StudioHost, which is one
# and overrides none of these members, so it answers with the same functions as
# before. Any other host (a caller that passes the app module, a test double)
# gets the default host, built from exactly the functions this module called
# before, imported at call time so existing test patches still reach them.
# A host object is trusted server code (it supplies the account id and the
# approval store the guards read); never build one from request data.
HOST_NEEDS = ('studio', 'loop_origin', 'loop_from_manage', 'msads_change', 'find_negative', 'note_applied',
              'review_lost_why', 'close_row', 'read_back_words', 'adopt_lost', 'review_said',
              'review_next_check', 'review_absent_wait', 'manage_conversions_why')


def _services(host):
    """The host object to ask: the caller's own when it is a HostServices,
    otherwise the default host. A HostServices that lacks a member in
    HOST_NEEDS is refused with TypeError before anything is read or sent."""
    CH = _cm()
    if isinstance(host, CH.HostServices):
        missing = [name for name in HOST_NEEDS if not callable(getattr(host, name, None))]
        if missing:
            raise TypeError('the host object lacks ' + ', '.join(missing)
                            + ' (cm_host.HostServices has them all)')
        return host
    return CH.default_host()


def _host():
    """The studio services of the default host (studio_host, imported at
    call time). Kept by name: tests replace it."""
    return _cm().default_host().studio()


def _given(host):
    """The host passed on to an inner call only when the caller gave a host
    object, so a caller or test double that predates round 806 is called
    with exactly the arguments it had."""
    return {'host': host} if isinstance(host, _cm().HostServices) else {}


def _studio(host):
    """The studio services (StudioDenied, _db, _gads_search, _account_id):
    from the caller's host object when it is a HostServices, else _host()."""
    S = _services(host)
    return S.studio() if S is host else _host()


# Round 148 (T148O): the Manage actions September can read back from the
# account right after a lost answer (the negative read prepare and the
# negative review already make). Every other action stays unknown.
NEGATIVE_ACTIONS = ('add-negative', 'exclude-campaign-term', 'exclude-term')


def _denied(h, status, message, **facts):
    """StudioDenied with the outcome on it, so a caller (the negative
    review batch) records the same outcome the person is told."""
    exc = h.StudioDenied(status, message)
    for k, v in facts.items():
        setattr(exc, k, v)
    return exc


# Round 779, review R779: the portal's read wording turns an error Google
# answered into Google's own sentence. An error with no answer (a timeout, a
# broken connection, a lost store precondition) would come back as its raw
# text, which names the request address; these fixed sentences replace it.
READ_NOT_DONE = 'The account read did not complete, so nothing was changed. Try again in a minute.'
APPLY_NOT_DONE = ('The account could not be read again, or this approval changed while it was being checked, '
                  'so nothing was sent. Reload and try again.')


def _read_words(host, exc, fallback):
    """Google's own words when Google answered; otherwise `fallback`."""
    if getattr(exc, 'response', None) is not None:
        return host._read_error(exc)
    return fallback


def _utc():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc)


def details(host, slug, actor, list_id):
    h = _studio(host)
    client = host._client_row(slug)
    if not client: raise h.StudioDenied(404,'Client not found.')
    try: list_id = writer.ident(list_id)
    except ValueError as exc: raise h.StudioDenied(400, str(exc)) from exc
    try:
        lists = h._gads_search(client, f"SELECT shared_set.id, shared_set.name FROM shared_set WHERE shared_set.id = {list_id} AND shared_set.type = 'NEGATIVE_KEYWORDS' AND shared_set.status != 'REMOVED'")
        if not lists: raise ValueError('This negative list is not available in this account.')
        criteria = h._gads_search(client, f"SELECT shared_criterion.criterion_id, shared_criterion.keyword.text, shared_criterion.keyword.match_type FROM shared_criterion WHERE shared_set.id = {list_id}")
        attached = h._gads_search(client, f"SELECT campaign.id, campaign.name FROM campaign_shared_set WHERE shared_set.id = {list_id} AND campaign_shared_set.status != 'REMOVED'")
        campaigns = h._gads_search(client,"SELECT campaign.id, campaign.name FROM campaign WHERE campaign.status != 'REMOVED' ORDER BY campaign.name")
        return {'state':'complete','id':list_id,'name':lists[0]['sharedSet']['name'],
                'criteria':[r.get('sharedCriterion',{}) for r in criteria],
                'attached':[r.get('campaign',{}) for r in attached],
                'campaigns':[r.get('campaign',{}) for r in campaigns]}
    except Exception as exc:
        return {'state':'unavailable','error':host._read_error(exc),'criteria':[],'attached':[],'campaigns':[]}


# What an ad group may override, per campaign bidding strategy, using Google's
# own strategy names. An empty string means the strategy sets bids itself and
# an ad group carries none; a strategy missing from this table is one September
# does not know how to bid under, which is refused rather than guessed.
ADGROUP_BID_BY_STRATEGY = {
    'MANUAL_CPC': 'cpcBidMicros',
    'ENHANCED_CPC': 'cpcBidMicros',   # legacy campaigns created before the sunset
    'TARGET_SPEND': 'cpcBidMicros',          # maximize clicks
    'TARGET_IMPRESSION_SHARE': 'cpcBidMicros',
    'TARGET_CPA': 'targetCpaMicros',
    'TARGET_ROAS': 'targetRoas',
    'MAXIMIZE_CONVERSIONS': '',
    'MAXIMIZE_CONVERSION_VALUE': '',
    'PERCENT_CPC': '', 'COMMISSION': '', 'MANUAL_CPM': '', 'MANUAL_CPV': '',
}
ADGROUP_BID_LABELS = {
    'cpcBidMicros': 'a maximum CPC bid',
    'targetCpaMicros': 'a target CPA',
    'targetRoas': 'a target ROAS',
}


def verify_targets(host, client, plan):
    h = _studio(host)
    if plan.get('action') == 'set-counting':
        i = writer.ident(plan.get('id'))
        rows = h._gads_search(client, f"SELECT conversion_action.id, conversion_action.status, conversion_action.type, "
                                      f"conversion_action.counting_type FROM conversion_action WHERE conversion_action.id = {i}")
        if not rows: raise ValueError('That conversion action is not in this account.')
        act = rows[0].get('conversionAction', {})
        if act.get('status') == 'REMOVED': raise ValueError('Removed conversion actions cannot be changed.')
        if str(act.get('type') or '').startswith('GOOGLE_ANALYTICS_4'):
            raise ValueError('This action is imported from GA4, so Google Ads takes its count from the GA4 key event '
                             'and refuses the change here. Change it in GA4 from the audit.')
    if plan.get('action') in ('set-status','edit-ad'):
        entity=plan.get('entity') if plan['action']=='set-status' else 'ads'
        resource, field = {'campaigns':('campaign','campaign.id'), 'adgroups':('ad_group','ad_group.id'), 'ads':('ad_group_ad','ad_group_ad.ad.id'), 'keywords':('ad_group_criterion','ad_group_criterion.criterion_id')}[entity]
        id=writer.ident(plan.get('id'))
        where=f'{field} = {id}'
        if entity in ('ads','keywords'): where+=f" AND ad_group.id = {writer.ident(plan.get('adGroupId'))}"
        if entity=='keywords': where+=" AND ad_group_criterion.type = 'KEYWORD' AND ad_group_criterion.negative = FALSE"
        rows=h._gads_search(client,f'SELECT {field}, {resource}.status' + (', ad_group_ad.ad.type' if entity=='ads' else '') + f' FROM {resource} WHERE {where}')
        if not rows: raise ValueError('The selected resource is not in this account.')
        obj=rows[0].get({'campaigns':'campaign','adgroups':'adGroup','ads':'adGroupAd','keywords':'adGroupCriterion'}[entity],{})
        if obj.get('status')=='REMOVED': raise ValueError('Removed resources cannot be changed.')
        if plan['action']=='edit-ad' and obj.get('ad',{}).get('type')!='RESPONSIVE_SEARCH_AD': raise ValueError('This editor supports responsive search ads only.')
    # 2026-09-14 (Jefe): an asset link names an asset that must exist in this
    # account, at a level that must exist too. The campaign and ad group checks
    # below already cover the parent; this covers the asset itself, so a link
    # to an id from another account is refused here rather than at Google.
    if plan.get('action') in ('link-asset', 'unlink-asset'):
        i = writer.ident(plan['assetId'])
        if not h._gads_search(client, f"SELECT asset.id FROM asset WHERE asset.id = {i}"):
            raise ValueError('That asset is not in this account.')
        # 2026-09-14, from the audit: unlinking an asset that was never
        # linked came back as Google's own "Resource was not found", which
        # names a resource and not the situation. The asset exists, which is
        # what the check above proved; what does not exist is the link. The
        # link lives on its own resource per level, so that is what is
        # checked, and the refusal now says which level it looked at.
        if plan.get('action') == 'unlink-asset':
            level = str(plan.get('level') or '')
            field = str(plan.get('fieldType') or '')
            if field not in writer.ASSET_FIELD_TYPES:
                raise ValueError('Choose the role the asset serves in.')
            if level == 'account':
                where = (f"SELECT customer_asset.asset FROM customer_asset "
                         f"WHERE customer_asset.asset = 'customers/{h._account_id(client)}/assets/{i}' "
                         f"AND customer_asset.field_type = '{field}'")
                where_label = 'this account'
            elif level == 'campaign':
                parent = writer.ident(plan.get('id'))
                where = (f"SELECT campaign_asset.asset FROM campaign_asset "
                         f"WHERE campaign.id = {parent} "
                         f"AND campaign_asset.asset = 'customers/{h._account_id(client)}/assets/{i}' "
                         f"AND campaign_asset.field_type = '{field}'")
                where_label = 'that campaign'
            elif level == 'adgroup':
                parent = writer.ident(plan.get('id'))
                where = (f"SELECT ad_group_asset.asset FROM ad_group_asset "
                         f"WHERE ad_group.id = {parent} "
                         f"AND ad_group_asset.asset = 'customers/{h._account_id(client)}/assets/{i}' "
                         f"AND ad_group_asset.field_type = '{field}'")
                where_label = 'that ad group'
            else:
                raise ValueError('Choose the level to unlink from.')
            if not h._gads_search(client, where):
                raise ValueError(
                    f'That asset is in the account but it is not linked to '
                    f'{where_label} as a {field.replace("_", " ").lower()}, '
                    f'so there is nothing to unlink.')
    if plan.get('listId'):
        i = writer.ident(plan['listId'])
        if not h._gads_search(client,f"SELECT shared_set.id FROM shared_set WHERE shared_set.id = {i} AND shared_set.type = 'NEGATIVE_KEYWORDS' AND shared_set.status != 'REMOVED'"):
            raise ValueError('The selected list is no longer available in this account.')
    if plan.get('campaignId'):
        i = writer.ident(plan['campaignId'])
        rows = h._gads_search(client,f"SELECT campaign.id, campaign.advertising_channel_type FROM campaign WHERE campaign.id = {i} AND campaign.status != 'REMOVED'")
        if not rows:
            raise ValueError('The campaign is no longer available in this account.')
        # 2026-09-14 (Jefe): this path builds a SEARCH_STANDARD ad group, which
        # is the only kind it knows how to build. Performance Max uses asset
        # groups and Display and Video use their own ad group types, so aiming
        # this at one of those campaigns would fail at Google with an enum
        # error that explains nothing. Say which campaign kind it is instead.
        if plan.get('action') == 'create-adgroup':
            campaign = rows[0].get('campaign',{})
            channel = campaign.get('advertisingChannelType')
            if channel and channel != 'SEARCH':
                raise ValueError('New ad groups can only be added to Search campaigns here. '
                                 f'This campaign is {channel.replace("_"," ").title()}.')
            # 2026-09-14 (Jefe): an ad group can only override what its
            # campaign's strategy actually uses. Offering a CPC on a target CPA
            # campaign invites someone to type a number Google will ignore, so
            # the override is checked against the parent as the account has it
            # right now, not against whatever the browser believed.
            allowed = ADGROUP_BID_BY_STRATEGY.get(
                campaign.get('biddingStrategyType') or '', None)
            for key in ('cpcBidMicros','targetCpaMicros','targetRoas'):
                if plan.get(key) in (None,''):
                    continue
                if allowed is None:
                    raise ValueError('September cannot tell which bid this campaign uses, '
                                     'so it will not set one. Create the ad group without a bid.')
                if key != allowed:
                    raise ValueError(
                        f'This campaign bids with {str(campaign.get("biddingStrategyType")).replace("_"," ").lower()}, '
                        f'so an ad group here {"takes no bid of its own" if not allowed else "takes " + ADGROUP_BID_LABELS[allowed]}.')
    if plan.get('adGroupId'):
        i = writer.ident(plan['adGroupId'])
        if plan.get('action') == 'create-ad':
            new_ad_group(h, client, i)
        elif not h._gads_search(client,f"SELECT ad_group.id FROM ad_group WHERE ad_group.id = {i} AND ad_group.status != 'REMOVED'"):
            raise ValueError('The ad group is no longer available in this account.')
    elif plan.get('action') == 'create-ad':
        # compile_operations refuses this first; kept so this check never
        # passes a new ad with no ad group on its own.
        raise ValueError('Choose the ad group the new ad goes in.')


def new_ad_group(h, client, group):
    """Round 1014 (O6 slice A): the ad group a new paused ad (create-ad) goes
    in, read from the account first. It must be this account's own ad group
    (the read runs against this client's account, and the resource name it
    returns must be this account's), not removed, a standard Search ad
    group, in a Search campaign that is not removed. Each refusal says which."""
    account = str(h._account_id(client))
    rows = h._gads_search(client, "SELECT ad_group.resource_name, ad_group.id, ad_group.status, ad_group.type, "
                                  "campaign.id, campaign.status, campaign.advertising_channel_type "
                                  f"FROM ad_group WHERE ad_group.id = {group}")
    if not rows:
        raise ValueError('That ad group is not in this account, so no ad can be added to it.')
    row = rows[0] or {}
    ad_group = row.get('adGroup') or {}
    campaign = row.get('campaign') or {}
    if (str(ad_group.get('resourceName') or '') != f'customers/{account}/adGroups/{group}'
            or str(ad_group.get('id') or '') != str(group)):
        raise ValueError('That ad group is not in this account, so no ad can be added to it.')
    if ad_group.get('status') == 'REMOVED':
        raise ValueError('That ad group is removed, so no ad can be added to it.')
    if campaign.get('status') == 'REMOVED':
        raise ValueError('That ad group is in a removed campaign, so no ad can be added to it.')
    channel = str(campaign.get('advertisingChannelType') or '')
    if channel != 'SEARCH':
        kind = channel.replace('_', ' ').title() if channel else 'of a kind that could not be read'
        raise ValueError(f'New ads can only be added to Search campaigns here. This campaign is {kind}.')
    if ad_group.get('type') != 'SEARCH_STANDARD':
        raise ValueError('New ads can only be added to standard Search ad groups here.')


# Round 1015: said when the ad group cannot be read just before a new ad is
# sent. Nothing is sent and the approval stays usable.
FLOOR_NOT_READ = ('The ad group could not be read just before sending, so the new ad was not sent. '
                  'Nothing changed in the account. Try applying again in a moment.')


def ad_floor(h, client, plan):
    """Round 1014 review: for a new ad (create-ad), the ad group's highest ad
    id right now, keyed by the ad group's resource name, so a read back
    after a lost answer counts only ads made after it (write_land
    _check_new_ad). Removed ads count too: Google lists them, and their ids
    were taken before the send. {} for any other change. A failed read
    raises; the caller decides."""
    if (plan or {}).get('action') != 'create-ad':
        return {}
    group = writer.ident(plan.get('adGroupId'))
    rows = h._gads_search(client, "SELECT ad_group_ad.ad.id FROM ad_group_ad "
                                  f"WHERE ad_group.id = {group} ORDER BY ad_group_ad.ad.id DESC LIMIT 1")
    first = (rows[0] or {}) if rows else {}
    top = str(((first.get('adGroupAd') or {}).get('ad') or {}).get('id') or '0')
    if not (top.isascii() and top.isdigit()):
        raise ValueError('The ad group\'s newest ad could not be read, so nothing was prepared.')
    return {f'customers/{h._account_id(client)}/adGroups/{group}': top}


def change(host, slug, actor, value, *, negative_batch=None, send_by=None, preexisting=None):
    """`negative_batch`, `send_by` and `preexisting` come from the server
    (the negative review), never from request JSON."""
    S = _services(host)
    h = _studio(host)
    client = host._client_row(slug)
    if not client: raise h.StudioDenied(404,'Client not found.')
    # Round 234 (M2f): a Microsoft plan has its own approval, claim and land.
    if value.get('platform') == 'msads':
        return S.msads_change(host, h, slug, actor, client, value)
    token = value.get('approval')
    collection = h._db().collection('manage_change_approvals')
    if not token:
        plan = value.get('plan')
        try:
            ops = writer.compile_operations(h._account_id(client),plan)
            verify_targets(host,client,plan)
        except (ValueError, TypeError, OverflowError) as exc:
            return {'compile':{'ok':False,'error':str(exc)},'googleValidate':{'ok':False,'attempted':False}}
        except h.StudioDenied:
            raise
        except Exception as exc:
            # Round 779 (audit PORTAL33-3): the account read in verify_targets
            # failed (a timeout, a refused read). The screen gets the portal's
            # read wording in the shape it already shows, never a bare 500,
            # and no approval is kept.
            return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':False,
                                                           'error':_read_words(host, exc, READ_NOT_DONE)}}
        try: writer.execute(client,plan,actor,validate_only=True)
        except writer.guards.WriteRefused as exc:
            return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':False,'error':str(exc)}}
        except Exception as exc:
            return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':True,'error':host._read_error(exc)}}
        # Round 149 (lost answers): the same change whose earlier answer was
        # lost, and that no read has settled, is never prepared again.
        if not negative_batch:
            waiting = lost_why(h, slug, client, plan, ops, **_given(host))
            if waiting:
                return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':True,'error':waiting},
                        'outcome':'waiting'}
        # Round 1026 (circles audit Dec 5, rank 3): a Manage negative that
        # would block search terms that converted in the last 30 days needs
        # an explicit second yes (confirm_conversions), read fresh from the
        # account here. A failed read refuses; no approval is kept.
        if plan.get('action') in NEGATIVE_ACTIONS and not negative_batch:
            try:
                why = S.manage_conversions_why(h._gads_search, client, plan, value.get('confirm_conversions'))
            except ValueError as exc:
                return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':False,'error':str(exc)}}
            except Exception as exc:
                return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':False,
                                                               'error':_read_words(host, exc, READ_NOT_DONE)}}
            if why:
                return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':True,'error':why},
                        'needsConfirm':'conversions'}
        # Round 1014 review: a new ad records the ad group's newest ad id
        # before it is sent; without it no approval is kept.
        try: floor = ad_floor(h, client, plan)
        except ValueError as exc:
            return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':False,'error':str(exc)}}
        except Exception as exc:
            return {'compile':{'ok':True},'googleValidate':{'ok':False,'attempted':False,
                                                           'error':_read_words(host, exc, READ_NOT_DONE)}}
        token = secrets.token_urlsafe(32)
        # Round 132: the follow up this change came from, checked (a pointer
        # only: the scope is derived again on the server at apply).
        try: origin = S.loop_origin(value.get('origin'))
        except Exception: origin = None
        # Round 148 (T148O): whether a negative was already in the account
        # before this request, so a read back after a lost answer can tell
        # this request's result from what was there. The negative review
        # read it just now and passes it; a Manage negative reads it here.
        before = preexisting if negative_batch else None
        if plan.get('action') in NEGATIVE_ACTIONS and not negative_batch:
            try:
                found, coverage = S.find_negative(h._gads_search, client, plan)
                before = True if found else (False if coverage == 'complete' else None)
            except Exception:
                before = None
        collection.document(hashlib.sha256(token.encode()).hexdigest()).create({
            'slug':slug,'actor':actor,'customer':h._account_id(client),'plan':plan,
            'operations':ops,'expires':time.time()+600,'status':'READY','origin':origin,
            'negative_batch':negative_batch,'preexisting':before,
            # Round 1044: an approval prepared by the ad copy review is spent
            # only there (refuse_copy_review). A request can set this only to
            # lock its own approval out of the generic route, never to free one.
            'copy_review':value.get('copy_review') is True,
            **({'ad_floor':floor} if floor else {})})
        return {'compile':{'ok':True},'googleValidate':{'ok':True,'attempted':True},'approval':token,'plan':plan}
    docid = hashlib.sha256(str(token).encode()).hexdigest()
    ref = collection.document(docid)
    # Round 132: every write_log row of this approval carries its run id.
    run_id = 'ap_' + docid[:20]
    snap = ref.get(); held = snap.to_dict() if snap.exists else {}
    if held.get('slug') != slug or held.get('actor') != actor: raise h.StudioDenied(403,'Approval does not belong to this person and client.')
    if held.get('platform') == 'msads': raise h.StudioDenied(409,'Use Microsoft Manage to apply this approval.')
    # Batch approvals must pass through the impact/scope gate. This keyword
    # argument is supplied by the server wrapper, never from request JSON.
    if held.get('negative_batch') and held['negative_batch'] != negative_batch:
        raise h.StudioDenied(409,'Use the negative review batch to apply this approval.')
    if held.get('status') != 'READY'  or held.get('expires',0) < time.time(): raise h.StudioDenied(409,'Approval expired or was already used. Reload the list before preparing another change.')
    # Round 149 corrections (tech N4): the resend check and the send are one
    # step. A claim per target (the resources the operations change, or the
    # plan when it creates something) is created before the check and
    # removed once the outcome is known, so two approvals of the same change
    # sent at once cannot both go out. A negative review batch keeps its own
    # registry (negative_review.claim_operation).
    taken = []
    if not held.get('negative_batch'):
        LA = _lost()
        taken, busy = LA.claim(h._db(), slug, claim_keys(held.get('plan') or {}, held.get('operations')), run_id, actor)
        if busy:
            raise _denied(h, 409, busy, outcome='waiting')
    try:
        return _send_held(host, h, slug, actor, client, held, docid, ref, snap, run_id, negative_batch, send_by)
    finally:
        if taken:
            _lost().release(h._db(), slug, taken, run_id)


# Round 1044 (found reviewing round 1041): an ad copy review approval is an
# ordinary Manage approval, so the same person could post it to the generic
# /studio/manage-change route and skip copy_apply's checks: the serving ad
# fingerprint, the second yes for another paused ad and the send claim. The
# copy review marks its approvals (copy_review) when Manage creates them, and
# the generic route refuses a marked one. copy_apply calls change() directly
# and is not refused.
COPY_REVIEW_ONLY = ('This approval came from the ad copy review, so it is applied there, where the ad is '
                    'checked again first. Nothing was sent.')
COPY_REVIEW_UNREAD = 'The approval could not be read, so nothing was sent. Try again.'


def refuse_copy_review(host, slug, value):
    """Round 1044: raise StudioDenied(409) when the generic route is asked to
    spend an approval the ad copy review prepared, or when the approval
    cannot be read to tell (the send would read it too)."""
    token = (value or {}).get('approval') if isinstance(value, dict) else None
    if not token or value.get('platform') == 'msads':
        return
    h = _studio(host)
    try:
        snap = (h._db().collection('manage_change_approvals')
                .document(hashlib.sha256(str(token).encode()).hexdigest()).get())
        held = (snap.to_dict() or {}) if snap.exists else {}
    except Exception:  # noqa: BLE001 - fail closed: nothing is sent
        raise h.StudioDenied(409, COPY_REVIEW_UNREAD)
    if held.get('copy_review'):
        raise h.StudioDenied(409, COPY_REVIEW_ONLY)


def claim_keys(plan, operations):
    """What a Manage send claims: each resource it updates or removes, or
    the plan itself when it only creates (no name until Google answers)."""
    names = target_names(operations)
    return ['res:' + n for n in names] if names else ['plan:' + _lost().plan_digest(plan)]


def _send_held(host, h, slug, actor, client, held, docid, ref, snap, run_id, negative_batch, send_by):
    """The approval's resend check and send (change), under its claim."""
    S = _services(host)
    if not held.get('negative_batch'):
        # Round 149: checked again at apply (a lost answer may have come
        # between this approval's preparation and now).
        waiting = lost_why(h, slug, client, held.get('plan') or {}, held.get('operations'), **_given(host))
        if waiting:
            raise _denied(h, 409, waiting, outcome='waiting')
    if held.get('customer') != h._account_id(client): raise h.StudioDenied(409,'The connected account changed.')
    try:
        verify_targets(host,client,held['plan'])
        if writer.compile_operations(h._account_id(client),held['plan']) != held['operations']: raise ValueError('Compiled change differs from the approval.')
        sending = {'status':'SENDING'}
        if (held.get('plan') or {}).get('action') == 'create-ad':
            # Round 1014 review: read again just before the send, so an ad
            # made between preparing and applying is not taken for this one.
            # Round 1015 (review of round 1014): a failed read refuses the
            # send instead of keeping the floor recorded at prepare, which
            # could be older than an ad made since. Nothing is sent and the
            # approval is left READY, so the person can try again.
            try:
                fresh = ad_floor(h, client, held['plan'])
            except Exception:
                fresh = None
            if not fresh:
                raise ValueError(FLOOR_NOT_READ)
            sending['ad_floor'] = fresh
            held['ad_floor'] = fresh
        ref.update(sending,option=h._db().write_option(last_update_time=snap.update_time))
    # Round 779 (audit PORTAL33-5): this module's own sentences (ValueError)
    # are shown as they are; a failed read or a lost precondition is told in
    # the portal's read wording, never as a raw request or store message.
    except ValueError as exc: raise h.StudioDenied(409,str(exc)) from exc
    except h.StudioDenied: raise
    except Exception as exc: raise h.StudioDenied(409,_read_words(host, exc, APPLY_NOT_DONE)) from exc
    try:
        # Revalidate the exact operation immediately before sending.
        writer.execute(client,held['plan'],actor,validate_only=True,run_id=run_id)
    except Exception as exc:
        ref.update({'status':'REFUSED'})
        raise h.StudioDenied(422,host._read_error(exc)) from exc
    # Round 142c, worded in round 147 (Codex C01): a negative review batch
    # write that has not gone out by its send deadline is refused here, before
    # the writer runs (negative_review.SEND_WINDOW). The check cannot cancel a
    # request already on its way; the writer's timeouts limit how long the
    # portal waits, not when Google applies what it received. An unknown
    # result is read back, never resent.
    if send_by is not None and time.time() > float(send_by):
        ref.update({'status':'REFUSED','why':'send window passed'})
        raise h.StudioDenied(409,'This change did not go out within its send window, so it was not sent. Review it again.')
    sent_at = _utc()
    try: result = writer.execute(client,held['plan'],actor,validate_only=False,run_id=run_id)
    except writer.guards.WriteRefused as exc:
        # Round 149: refused by the switches before anything was sent (the
        # writer audits it REFUSED); never a lost answer.
        ref.update({'status':'REFUSED','why':str(exc)[:300]})
        raise _denied(h, 403, f'Nothing was sent. {exc}', outcome='refused', refused_by='september') from exc
    except writer.GoogleRefused as exc:
        # Round 148 (T148O, Jefe: "if it's rejected Google says so
        # immediately, my software should as well"). Google answered and
        # refused; the request is all or nothing, so nothing was applied.
        sentence = str(exc.sentence or '').strip()[:500] or 'Google refused this change.'
        by = getattr(exc, 'by', 'google') or 'google'
        ref.update({'status':'REFUSED','why':sentence,'refused_by':by})
        # Review TR-148O-5: September's own failure before the send (the
        # sign in) is said as September's, never in Google's words.
        message = (f'Google refused this change, so nothing was applied. Google said: {sentence}' if by == 'google'
                   else sentence)
        raise _denied(h, 422, message, outcome='refused', google=sentence, refused_by=by) from exc
    except Exception as exc:
        return _unknown(host, h, slug, actor, client, held, docid, run_id, ref, negative_batch, exc, sent_at=sent_at)
    ref.update({'status':'APPLIED','result':result})
    if (held.get('plan') or {}).get('action') not in NEGATIVE_ACTIONS:
        # Round 218 corrections (review T218-4): an earlier FAILED send of the
        # same change is no longer watched for a late landing.
        try: _land().supersede(h._db(), slug, held.get('plan') or {}, target_names(held.get('operations')), docid, _utc())
        except Exception: pass
    if (held.get('plan') or {}).get('action') in NEGATIVE_ACTIONS:
        # Review TR-148O-3: a negative September applied is on record, so a
        # late landing watch on the same negative can tell this deliberate
        # addition from a lost request landing late.
        S.note_applied(h._db(), slug, h._account_id(client), held.get('plan') or {}, docid, _utc())
    # Round 132: the follow up engine hears what this approval changed. It
    # never raises: the write already happened, and a change the store could
    # not take is kept and recorded on the Brain's next pass.
    try: S.loop_from_manage(host,slug,actor,held,result,docid)
    except Exception: pass
    return result


def lost_why(h, slug, client, plan, operations=None, *, host=None):
    """Round 149: why this change may not be sent now, or ''. A negative:
    an earlier request for it whose answer was lost still waits on the
    review's release rule (negative_review.lost_why). Any other change: a
    lost one recorded on a follow up with delivery unknown that no read has
    settled, for the same plan or the same resources
    (lost_answers.pending). Round 806: `host`, when given, is the host
    object asked for the negative review's rule; otherwise the default host."""
    S = _services(host)
    db = h._db()
    customer = str(h._account_id(client))
    LA = _lost()
    # Round 149 corrections (sec S4, tech S3): the write_log fallback, for
    # the same operations sent under manage_campaign: an UNKNOWN row with no
    # settling row holds even when no follow up or batch could record it.
    log = (('manage_campaign', str(client.get('gads_customer_id') or '').replace('-', ''), operations)
           if operations else None)
    if (plan or {}).get('action') in NEGATIVE_ACTIONS:
        return S.review_lost_why(db, slug, customer, plan) or (LA.log_why(slug, log) if log else '')
    # Round 218: a lost answer the rule keeps PENDING (manage_land's watch)
    # holds the same plan or the same resources; a FAILED or APPLIED one
    # never does. An unreadable watch refuses (fail closed).
    ML = _land()
    try:
        entry, settled_runs = ML.scan(db, slug, plan, target_names(operations) if operations else [])
    except Exception as exc:
        return (f'The record of earlier changes could not be read ({type(exc).__name__}), so it is not known '
                'whether an earlier change whose answer was lost is still unsettled. Nothing was sent; try again '
                'shortly.')
    if entry:
        return ML.why_waiting(entry)
    digest = LA.plan_digest(plan)
    mine = set(target_names(operations)) if operations else set()
    ckind = 'budget' if (plan or {}).get('action') == 'set-budget' else 'manage'

    def same(c):
        after = c.get('after') or {}
        if after.get('plan_digest') and after.get('plan_digest') == digest:
            return True
        theirs = set((c.get('receipt') or {}).get('resource_names') or [])
        res = str((c.get('scope') or {}).get('resource') or '')
        if res:
            theirs.add(res)
        return bool(mine and theirs and mine & theirs)
    return LA.pending(db, slug, ckind, same, log=log, also_known=settled_runs)


def _lost():
    try: import lost_answers
    except ImportError: from portal import lost_answers
    return lost_answers


def target_names(operations):
    """The resource names a compiled change updates or removes (a create has
    none until Google answers). What an immediate read after a lost answer
    can look at."""
    out = []
    for op in operations or []:
        for body in (op or {}).values():
            if not isinstance(body, dict):
                continue
            if isinstance(body.get('update'), dict) and body['update'].get('resourceName'):
                out.append(str(body['update']['resourceName']))
            elif isinstance(body.get('remove'), str) and body['remove']:
                out.append(body['remove'])
    return out


# Round 779 (audit PORTAL33-7): _read_lost was removed; a lost answer is
# read back by the land rule (manage_land.run_land, through _unknown_change).


def _land():
    try: import manage_land
    except ImportError: from portal import manage_land
    return manage_land


NO_FLOOR_GAP = ("the ad group's newest ad before the send was not recorded, so no read can tell the new ad "
                "from an earlier one")


def floor_gap(held):
    """Round 1014 review: a new ad (create-ad) approved without the ad
    group's newest ad id (prepared before it was recorded) cannot be told
    from an earlier identical ad by any read, so a person checks it. ''
    for anything else."""
    if ((held or {}).get('plan') or {}).get('action') != 'create-ad':
        return ''
    W = _land().W
    for op in held.get('operations') or []:
        body = ((op or {}).get('adGroupAdOperation') or {}).get('create') or {}
        if W.floor_of(held.get('ad_floor'), body.get('adGroup')) is None:
            return NO_FLOOR_GAP
    return '' if held.get('operations') else NO_FLOOR_GAP


def _unknown_change(host, h, slug, actor, client, held, docid, run_id, ref, exc, sent_at=None):
    """Round 218 (every write must land, slice 2; Jefe, Oct 9): a change
    that is not a negative whose answer was lost. The rule (write_land) runs
    at once through manage_land: read the exact object it changed; there:
    APPLIED, its closing row and the same follow up hook as a normal apply;
    proven absent: sent once more, only after that read and under an atomic
    claim, then read again; still absent or refused: FAILED, its closing row
    and one alert with the fix; a read that cannot tell: PENDING (status
    UNKNOWN), watched, and the Brain's pass settles it (round 219). The
    person's "I checked the account" is no longer created on this path.
    Round 149's person check stays only for an operation shape with no read
    back at all (write_land.gap), which no Manage action compiles to today."""
    S = _services(host)
    ML = _land()
    names = target_names(held.get('operations'))
    customer = str(h._account_id(client))
    try:
        gap = ML.W.gap(customer, held.get('operations'))
    except Exception:
        gap = 'the change could not be read back'
    gap = gap or floor_gap(held)
    if gap:
        return _unknown_person(host, h, slug, actor, client, held, docid, run_id, ref, exc, names, gap)
    db = h._db()
    now = _utc()
    try:
        # Review T218-1, S218-5: watched before the first read, so a crash
        # after this point still leaves the change for the pass to settle.
        ML.pending_first(db, slug=slug, approval_id=docid, run_id=run_id, held=held, sent_at=sent_at, now=now)
    except Exception:
        pass
    try:
        rec = ML.run_land(db=db, search=h._gads_search, writer=writer, client=client, held=held,
                          approval_id=docid, run_id=run_id, actor=actor, now=now, sent_at=sent_at)
    except Exception as err:  # noqa: BLE001 - the rule itself failed: PENDING, the pass reads again
        rec = {'state': ML.W.PENDING, 'resent': False, 'names': names, 'sent_at': ML._iso(sent_at or now),
               'fail_after': ML._iso(now + ML.W.FAIL_AFTER),
               'reads': [{'at': ML._iso(now), 'label': 'first', 'state': 'unreadable',
                          'why': f'{type(err).__name__}'}]}
    try:
        ML.record(db, slug=slug, client=client, actor=actor, held=held, approval_id=docid, run_id=run_id, ref=ref,
                  rec=rec, now=now, close_row=S.close_row)
    except Exception:
        # The record could not be kept in full. Never a downgrade (review
        # T218-1): the approval keeps what record() wrote; one that still
        # says SENDING says UNKNOWN. The watch entry written first (or the
        # write_log row UNKNOWN) holds the same change until the pass settles it.
        try:
            snap = ref.get()
            if ((snap.to_dict() or {}) if getattr(snap, 'exists', False) else {}).get('status') == 'SENDING':
                ref.update({'status': 'UNKNOWN', 'land': rec})
        except Exception:
            pass
    state = rec.get('state')
    stamp = now.isoformat(timespec='seconds')
    last = (rec.get('reads') or [{}])[-1]
    first = {'at': stamp, 'state': last.get('state'), 'why': str(last.get('why') or '')[:300]}
    if state == ML.W.APPLIED:
        got = [str(n) for n in rec.get('names') or []] or names
        result = {'status': 'APPLIED', 'resourceNames': got, 'basis': rec.get('basis') or 'read back',
                  'readAt': stamp, 'resent': bool(rec.get('resent')),
                  'confirmed': 'Applied, confirmed by reading the account.'}
        try:
            ref.update({'result': result, 'first_read': first,
                        'reconciled': {'basis': result['basis'], 'at': stamp, 'immediate': True,
                                       'resource_names': got}})
        except Exception:
            pass
        try:
            outcome = {}
            saved = S.loop_from_manage(host, slug, actor, held, result, docid, db=db, now=now, outcome=outcome)
            if outcome.get('state') in ('saved', 'kept', 'refused') or saved is not None:
                ML.acknowledge_effect(db, slug, docid, 'hook', ML.W.APPLIED)
        except Exception: pass  # the watch retries a hook the store did not keep
        try: ML.supersede(db, slug, held.get('plan') or {}, names, docid, now)
        except Exception: pass
        return result
    if state == ML.W.FAILED:
        why = str(rec.get('why') or 'The change is not in the account.')
        fix = str(rec.get('fix') or ML.W.FIX['absent'])
        raise _denied(h, 422, f'Failed. {why} {fix}', outcome='failed', fix=fix, first_read=first,
                      resent=bool(rec.get('resent'))) from exc
    raise _denied(h, 502, 'Google did not answer, and the account could not confirm the change yet. It may still '
                          'arrive, so do not send it again: the scheduled pass reads the account again, sends it once '
                          'more only if a read proves it absent, and marks it Failed with an alert if '
                          'it has not landed within six hours. The same change is refused until then.',
                  outcome='unknown', first_read=first) from exc


def _unknown_person(host, h, slug, actor, client, held, docid, run_id, ref, exc, names, gap):
    """A lost answer on a change no read can confirm: recorded with delivery
    unknown, readback unverified (lost_answers.mark person), its UNVERIFIED
    closing row written, and the person told where to answer once they have
    checked the account."""
    S = _services(host)
    LA = _lost()
    stamp = _utc().isoformat(timespec='seconds')
    ref.update({'first_read': {'at': stamp, 'state': 'unverified', 'why': gap[:300]}})
    outcome = {}
    rec = None
    try:
        rec = S.loop_from_manage(host, slug, actor, held, {'status': 'UNKNOWN', 'resourceNames': names}, docid,
                                 outcome=outcome, lost=True, person=gap)
    except Exception:
        outcome['state'] = 'lost'
    if outcome.get('state') == 'saved' and rec and rec.get('id'):
        try: LA.flush(h._db(), slug, rec['id'], rec)
        except Exception: pass
    where = LA.where_to_answer(slug, run_id)
    raise _denied(h, 502, f'Google did not answer, and {gap}. It may still arrive, so do not send it again: check the '
                          f'account in Google Ads, then answer at {where} ("I checked the account"). The same change '
                          'is refused until then.',
                  outcome='unknown', first_read={'at': stamp, 'state': 'unverified'}, check=where) from exc


def _unknown(host, h, slug, actor, client, held, docid, run_id, ref, negative_batch, exc, sent_at=None):
    """Round 148 (T148O, Jefe: "check if it worked immediately"). Google's
    answer was lost: the approval is UNKNOWN and, in the same request, the
    account is read for exactly what the plan changes. There: APPLIED,
    confirmed by reading the account, with the resource read, and the same
    follow up hook as a normal apply (for a negative review item the batch
    runs it, through reconcile_readback, so it runs once). Not there: still
    UNKNOWN, the read kept with its time, and the person told when
    September reads again. Nothing is sent again from this function; a
    change that is not a negative is sent once more by manage_land, only
    after a read proves it absent (round 218, _unknown_change).

    Round 149: any other action is read back at once too (_unknown_change),
    and a plain Manage negative that was not found joins the review's
    reread and release rule as a batch of one (negative_review.adopt_lost)."""
    S = _services(host)
    ref.update({'status':'UNKNOWN','why':str(exc)[:300]})
    plan = held.get('plan') or {}
    if plan.get('action') not in NEGATIVE_ACTIONS:
        return _unknown_change(host, h, slug, actor, client, held, docid, run_id, ref, exc, sent_at=sent_at)
    try:
        found, coverage = S.find_negative(h._gads_search, client, plan)
    except Exception:
        found, coverage = None, 'failed'
    now = _utc()
    stamp = now.isoformat(timespec='seconds')
    first = {'at': stamp, 'found': bool(found), 'coverage': coverage}
    if found:
        names = [found['resourceName']] if found.get('resourceName') else []
        before = held.get('preexisting')
        reconciled = {'basis': 'read back', 'at': stamp, 'immediate': True, 'preexisting': before,
                      'resource_names': names}
        ours = before is False
        result = {'status': 'APPLIED' if ours else 'OBSERVED', 'resourceNames': names, 'basis': 'read back',
                  'readAt': stamp, 'preexisting': before, 'confirmed': S.read_back_words(before)}
        ref.update({'status': 'APPLIED', 'reconciled': reconciled, 'result': result, 'first_read': first})
        # Review SR-148O-4: the write log never ends at UNKNOWN once the
        # approval is settled. APPLIED only when the negative was proven
        # absent before the send (TR-148O-6); otherwise OBSERVED.
        S.close_row(run_id, client.get('client_slug', '') or slug, str(h._account_id(client)), actor,
                     'APPLIED' if ours else 'OBSERVED', docid, names, before, held.get('operations'))
        if ours:
            S.note_applied(h._db(), slug, h._account_id(client), plan, docid, now)
            if not negative_batch:
                try: S.loop_from_manage(host, slug, actor, held, result, docid)
                except Exception: pass
        return result
    ref.update({'first_read': first})
    # A negative review item is told by the batch (negative_review.apply),
    # which knows when it was sent and so when September reads it again.
    seen = ('the account does not show the change yet' if coverage == 'complete' else
            'the account could not be read in full just now')
    wait = int(S.review_absent_wait().total_seconds() // 60)
    if not negative_batch:
        # Round 149: a plain Manage negative joins the review's own reread and
        # release rule (a batch of one), so the Brain reads it again and the
        # same negative is refused until two clean reads or a found one
        # settle it.
        try:
            bid, digest = S.adopt_lost(h._db(), slug, held, docid, actor, str(h._account_id(client)),
                                        sent_at or now, first, now=now)
        except Exception:
            bid = digest = ''
        if bid:
            item = {'state': 'unknown', 'sending_at': (sent_at or now).isoformat(timespec='seconds'),
                    'absent_reads': []}
            when = S.review_said(S.review_next_check(item, now))
            raise _denied(h, 502, f'Google did not answer, and {seen}. It may still arrive, so do not send it again: '
                                  'the scheduled pass reads the account again'
                                  + (f' at about {when}' if when else '') + ', and this negative can be prepared again '
                                  'only after two clean reads at least ten minutes apart, the first '
                                  f'{wait} minutes after the send.',
                          outcome='unknown', first_read=first, batch=bid, item=digest) from exc
    if not negative_batch:
        # Round 149 corrections: the reread could not be recorded, so only
        # the write log holds this negative (lost_answers.log_why blocks the
        # same operations); a person's check is the way out.
        raise _denied(h, 502, f'Google did not answer, and {seen}. It may still arrive, so do not send it again: '
                              'it could not be recorded for a reread, so no scheduled read will settle it. Check the '
                              f'account in Google Ads, then answer at {_lost().where_to_answer(slug, run_id)}. The '
                              'same negative is refused until then.',
                      outcome='unknown', first_read=first) from exc
    raise _denied(h, 502, f'Google did not answer, and {seen}. It may still arrive, so do not send it again. '
                          f'Read the account again in {wait} minutes before preparing another change.',
                  outcome='unknown', first_read=first) from exc


def review_queue(host, slug, actor, value=None):
    """Per-person investigation notes, separate from campaign drafts and ad writes."""
    h = _studio(host)
    if not host._client_row(slug): raise h.StudioDenied(404, 'Client not found.')
    ref = h._db().collection('clients').document(slug).collection('manage_review_queue').document(hashlib.sha256(actor.encode()).hexdigest())
    snap = ref.get()
    held = (snap.to_dict() or {}) if snap.exists else {}
    if value is None:
        if not snap.exists:
            legacy = host.load_draft(slug, actor) or {}
            held = {'queue': legacy.get('queue', []), 'version': 0}
        return {'queue': held.get('queue', []), 'version': held.get('version', 0)}
    if type(value.get('ifVersion')) is not int or value['ifVersion'] != held.get('version', 0):
        raise h.StudioDenied(409, 'Review queue changed. Reload before saving.')
    queue = value.get('queue')
    if not isinstance(queue, list) or len(queue) > 100 or len(json.dumps(queue).encode()) > 200000 or any(not isinstance(q, dict) or not isinstance(q.get('finding'), dict) or not isinstance(q.get('id'), str) for q in queue):
        raise h.StudioDenied(400, 'Review queue format or size is invalid.')
    result = {'queue': queue, 'version': value['ifVersion'] + 1, 'actor': actor}
    try:
        if snap.exists: ref.update(result, option=h._db().write_option(last_update_time=snap.update_time))
        else: ref.create(result)
    except Exception as exc: raise h.StudioDenied(409, 'Review queue changed or could not be saved. Reload before retrying.') from exc
    return result
