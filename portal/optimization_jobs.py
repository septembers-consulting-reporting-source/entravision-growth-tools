"""The analysis job behind the Why column, and the copy workspace's generation.

Round 76, from Codex: "Opening the page does not require one model call per
row: offer an explicit analysis job, batch selected queries, persist results by
client/run/context version and display stored reasoning. Mark stale results
when context changes."

That is the right shape and it is what this is. Nothing runs on page load. A
person selects queries and asks, the job runs once over that batch, and the
result is stored against the client, the run and the context version it was
frozen at. Every later page load reads the stored reasoning instead of paying
for it again, and a context edit marks what is stored as stale rather than
quietly rewriting the explanation that was actually given.

Storage is per client, not per person. An agency reviewing an account needs to
see the analysis somebody else ran; a run nobody but its author can open is a
run the team cannot act on.

No Google mutation happens here. The only write is the stored result.
"""
import datetime as dt
import threading
import uuid

MAX_BATCH = 20
COLLECTION = 'optimization_analysis'


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def guard(db, slug, token):
    """Where an approval's fingerprint of the ad is kept, keyed by the token.

    Keyed by a hash of the token rather than the token, so reading this
    collection does not hand anybody an approval they could spend.
    """
    import hashlib
    key = hashlib.sha256(str(token).encode('utf-8')).hexdigest()
    return (db.collection('clients').document(slug)
            .collection('optimization_ad_guards').document(key))


def _doc(db, slug, row_id):
    import hashlib
    key = hashlib.sha256(str(row_id).encode('utf-8')).hexdigest()
    return (db.collection('clients').document(slug)
            .collection(COLLECTION).document(key))


def store(db, slug, row_id, payload):
    _doc(db, slug, row_id).set(dict(payload, rowId=str(row_id)))


def _findings():
    try:
        from . import findings as F
    except ImportError:
        import findings as F
    return F


STALE_KNOWLEDGE = 'A finding it relied on was retired or contested'


def knowledge_for(db, slug, tool, held, zone, groups=(), campaigns=()):
    """Round 132 (L24): the reviewed findings this client's analysis reads,
    scoped to the ad groups and campaigns in the batch, filtered by tenant,
    expiry, status and premises (findings.context_for). A store that cannot
    be read gives no knowledge and says so; it never stops the analysis."""
    F = _findings()
    try:
        from zoneinfo import ZoneInfo
        today = dt.datetime.now(ZoneInfo(zone)).date()
    except Exception:
        today = dt.date.today()
    scope = {}
    if groups:
        scope['ad_group_ids'] = sorted({str(g) for g in groups if g})
    if campaigns:
        scope['campaign_ids'] = sorted({str(c) for c in campaigns if c})
    return F.context_for(db, slug, tool=tool, scope=scope, today=today, premises=F.premises_of(held))


def cite(db, slug, where, results, at):
    """Every finding a stored result cited keeps the citation (never raises)."""
    F = _findings()
    for result in results or []:
        for fid in result.get('knowledge_cited') or []:
            F.record_citation(db, slug, fid, where=where, rec_id=str(result.get('id') or ''), at=at)


def copy_knowledge(db, slug, held, source, group='', campaign=''):
    """Round 542 (circles audit Oct 24, rank 29): the reviewed findings a copy
    draft reads, through Message Match's own scoping (message_match.
    knowledge_for: this client's usable findings for the ad group and
    campaign; a campaign only finding is left out when the campaign is not
    known). A store that cannot be read gives no findings and says so; it
    never stops the draft."""
    try:
        try:
            from . import message_match as MM
        except ImportError:
            import message_match as MM
        return MM.knowledge_for(db, slug, held, source,
                                {'adGroupId': str(group or ''), 'campaignId': str(campaign or '')})
    except Exception:  # noqa: BLE001 - knowledge is context; the draft runs without it and says so
        return {'items': [], 'fingerprint': 'unavailable', 'state': 'unavailable', 'tool': 'message_match'}


def knowledge_fields(result, answer):
    """What a stored result keeps about the findings its run read and cited."""
    return {'knowledgeUsed': (result or {}).get('knowledge_used') or [],
            'knowledgeCited': (result or {}).get('knowledge_cited') or [],
            'knowledgeFingerprint': (answer or {}).get('knowledge_fingerprint'),
            'inputHash': (answer or {}).get('input_hash')}


COPY_APPLIED = 'applied'


def draft_run(db, slug, group, ad) -> str:
    """The run id of the copy draft stored for this ad right now, or ""."""
    try:
        snap = _doc(db, slug, 'copy:' + f'{group}:{ad}').get()
        return str((snap.to_dict() or {}).get('runId') or '') if snap.exists else ''
    except Exception:  # noqa: BLE001 - no draft known, so none is marked later
        return ''


LIVE_COPY_NOTE = ('The live ad already carries copy a person applied from the previous draft for this ad '
                  '(on {day}). Treat the ad copy in this row as that applied copy: build on what it does well '
                  'and do not propose the same text again.')


def live_copy(db, slug, group, ad, memo=None):
    """Round 675 (circles audit Oct 31, rank 14): what the next draft for this
    ad should know about the last one. When the stored draft carries the
    applied mark (round 542's mark_applied), {"applied_at", "note"}; else
    None. A store that cannot be read gives None: the draft runs as before.

    Round 1037 (circles audit Dec 5, rank 10): since round 1015 an approved
    suggestion makes a new paused ad beside the serving ad by default, and
    that path never set the applied mark, so the next draft did not know a
    candidate ad was already waiting. When this serving ad has a candidate
    pending (candidates_pending), the answer is {"state":
    "candidate_pending", "note": CANDIDATE_NOTE, "candidates": [...]} (with
    "applied_at" too when the draft also carries the applied mark). The
    applied answer gains "state": "applied". An unreadable candidate record
    gives no candidate state here (context only); the prepare step is the
    gate and asks for a confirmation instead (second_candidate_why)."""
    applied = None
    try:
        snap = _doc(db, slug, 'copy:' + f'{group}:{ad}').get()
        mark = ((snap.to_dict() or {}).get(COPY_APPLIED) or {}) if snap.exists else {}
        at = str(mark.get('at') or '') if isinstance(mark, dict) else ''
        if at:
            applied = {'state': 'applied', 'applied_at': at[:40], 'note': LIVE_COPY_NOTE.format(day=at[:10])}
    except Exception:  # noqa: BLE001 - context only; never stops a draft
        applied = None
    try:
        waiting = candidates_pending(db, slug, group, ad, memo=memo)
    except Exception:  # noqa: BLE001 - context only; the prepare guard fails safe on its own read
        waiting = []
    if waiting:
        out = {'state': 'candidate_pending', 'note': CANDIDATE_NOTE, 'candidates': waiting}
        if applied:
            out['applied_at'] = applied['applied_at']
        return out
    return applied


def mark_applied(db, slug, group, ad, actor, at, result, draft_run_id=''):
    """Round 542: the stored copy draft for this ad learns that a reviewed
    edit from the workspace was applied to the ad (Google returned its
    receipt). Review R542-B1: only the draft that was on record when the
    edit was reviewed (its run id, kept in the review's guard) is marked; a
    draft written after the review, or no draft at all, is never marked.
    It never raises: the edit already happened."""
    try:
        if not draft_run_id:
            return False
        names = [str(n) for n in ((result or {}).get('resourceNames') or []) if n][:5]
        ref = _doc(db, slug, 'copy:' + f'{group}:{ad}')
        snap = ref.get()
        if not snap.exists or str((snap.to_dict() or {}).get('runId') or '') != str(draft_run_id):
            return False
        ref.update(
            {COPY_APPLIED: {'at': at, 'actor': str(actor or '')[:200], 'resourceNames': names}})
        return True
    except Exception as exc:  # noqa: BLE001 - review R542-N3: said, never raised
        import logging
        logging.getLogger(__name__).warning('copy draft applied mark not saved for %s: %s', slug,
                                            type(exc).__name__)
        return False


# Round 1037 (circles audit Dec 5, rank 10): the "candidate pending" mark.
#
# Why: since round 1015 approving an ad copy suggestion makes a NEW PAUSED ad
# beside the serving ad by default, and copy_apply skips mark_applied for it
# (the serving ad's copy did not change). Nothing then told the next draft,
# or the next review, that a candidate ad was already waiting to be measured
# beside the serving ad (loop_knowledge._measure_new_ad), so a second draft
# for the same serving ad could make a second paused ad.
#
# Where it lives: the same per client collection the draft lives in
# (optimization_analysis, through _doc), one document per serving ad under
# the row id "candidate:{adGroupId}:{servingAdId}". Not a field on the draft
# document itself, because every new draft for the ad replaces that document
# whole (store() is a set): the mark would be erased by exactly the second
# draft it exists to warn about, and an ad edited in the workspace without a
# stored draft would have nowhere to keep it. The row id starts with neither
# "copy:", "journey:" nor digits, so the Master Analysis table, the Message
# Match review reader and the search term producer all pass over it.
#
# When it stops being pending (candidates_pending): the side by side
# measurement of that new ad reached its end (the follow up change's
# measurement state is mature, inconclusive or cancelled; a removed or
# changed ad is refused by _measure_new_ad and so ends inconclusive), or the
# mark is older than CANDIDATE_DAYS. The measurement signal needs the new
# ad's id from the receipt; a mark without one ages out only.
CANDIDATE_PREFIX = 'candidate:'
CANDIDATE_KEPT = 10
# The default measurement's maturity: loop_knowledge.DEFAULT_SPEC's
# window_days (28) plus lag_days (7), as loops.windows counts mature_on from
# the applied day. A test keeps the two in step.
CANDIDATE_DAYS = 35
CANDIDATE_ENDED = ('mature', 'inconclusive', 'cancelled')
CANDIDATE_NOTE = 'A new paused ad from an earlier suggestion is waiting to be measured beside this ad.'
CANDIDATE_ASK = (CANDIDATE_NOTE + ' Nothing was prepared. To add a second paused ad anyway, choose Review it '
                 'as a second paused ad. Otherwise wait for the measurement.')
CANDIDATE_UNREAD = ('The record of new paused ads made for this ad could not be read, so one may already be '
                    'waiting to be measured beside it. Nothing was prepared. To add a paused ad anyway, choose '
                    'Review it as a second paused ad, or try again later.')
CONFIRM_SECOND = 'second_candidate'
# Round 1037 (lead, after review): the apply step's own words. The button the
# prepare words name appears only after a review, so at apply the person is
# sent back to review again, where it is offered.
CANDIDATE_AT_APPLY = {
    CANDIDATE_ASK: (CANDIDATE_NOTE + ' Nothing was sent. To add a second paused ad anyway, review the change '
                    'again and choose Review it as a second paused ad. Otherwise wait for the measurement.'),
    CANDIDATE_UNREAD: ('The record of new paused ads made for this ad could not be read, so one may already be '
                       'waiting to be measured beside it. Nothing was sent. Review the change again to add a '
                       'paused ad anyway, or try again later.'),
}


def _candidate_ref(db, slug, group, ad):
    return _doc(db, slug, CANDIDATE_PREFIX + f'{group}:{ad}')


def _yes(value) -> bool:
    """Round 1037: a second confirmation is only an explicit yes (true, "1",
    "true", "yes"), as round 1012's confirm_conversions."""
    return value is True or (isinstance(value, str) and value.strip().lower() in ('1', 'true', 'yes'))


def unknown_send(exc) -> bool:
    """Review of round 1037 (B2): Manage's lost answer, "Google did not
    answer ... It may still arrive" (a 502 carrying outcome "unknown"); the
    change may exist in the account."""
    if getattr(exc, 'outcome', None) == 'unknown':
        return True
    return getattr(exc, 'status', None) == 502 and 'may still arrive' in str(exc).lower()


def new_ad_from(names, group, account='') -> str:
    """Round 1037: the new ad's id from a receipt's resource names
    (customers/{account}/adGroupAds/{group}~{id}), or "" when they do not
    name exactly one in this ad group (of this account, when it is known)."""
    import re
    found = set()
    for name in names or []:
        m = re.fullmatch(r'customers/([0-9]+)/adGroupAds/([0-9]+)~([0-9]+)', str(name or ''))
        if m and m.group(2) == str(group) and (not account or m.group(1) == str(account)):
            found.add(m.group(3))
    return found.pop() if len(found) == 1 else ''


def mark_candidate(db, slug, group, ad, actor, at, result, draft_run_id='', account=''):
    """Round 1037: after copy_apply sent a new paused ad, the serving ad's
    candidate record keeps it: the new ad's id when the receipt names it,
    the serving ad, the ad group, the time, who, the answer's status and the
    draft on record at review. Earlier candidates are kept (the last
    CANDIDATE_KEPT). It never raises: the ad already exists, so a failed
    write is logged and the send is still reported as it went."""
    try:
        names = [str(n) for n in ((result or {}).get('resourceNames') or []) if n][:5]
        entry = {'newAdId': new_ad_from(names, group, account), 'servingAdId': str(ad or ''),
                 'adGroupId': str(group or ''), 'at': str(at or ''), 'actor': str(actor or '')[:200],
                 'status': str((result or {}).get('status') or '')[:40], 'resourceNames': names,
                 'draftRunId': str(draft_run_id or '')}
        ref = _candidate_ref(db, slug, group, ad)
        try:
            snap = ref.get()
            held = (snap.to_dict() or {}) if snap.exists else {}
        except Exception:  # noqa: BLE001 - this one is still kept; an older one may be lost
            held = {}
        kept = [c for c in held.get('candidates') or [] if isinstance(c, dict)]
        ref.set({'rowId': CANDIDATE_PREFIX + f'{group}:{ad}', 'kind': 'candidate_pending',
                 'adGroupId': str(group or ''), 'servingAdId': str(ad or ''), 'updatedAt': str(at or ''),
                 'candidates': (kept + [entry])[-CANDIDATE_KEPT:]})
        return True
    except Exception as exc:  # noqa: BLE001 - said, never raised: the new ad exists
        import logging
        logging.getLogger(__name__).warning('copy candidate pending mark not saved for %s: %s', slug,
                                            type(exc).__name__)
        return False


def _loops():
    try:
        from . import loops as LO
    except ImportError:
        import loops as LO
    return LO


def _ended_index(db, slug) -> dict:
    """Round 1037: {(adGroupId, servingAdId): {new ad ids}} for every
    create-ad change whose side by side measurement has ended, from one read
    of the loop store. Review of round 1037 (N2): "unavailable" is not an
    end (it can be a read that failed for now and is tried again), nor are
    waiting_readback, scheduled or provisional; only CANDIDATE_ENDED is."""
    out = {}
    for rec in _loops().list_loops(db, slug) or []:
        for c in (rec or {}).get('changes') or []:
            plan = ((c or {}).get('after') or {}).get('plan') or {}
            if plan.get('action') != 'create-ad':
                continue
            if ((c.get('measurement') or {}).get('state')) not in CANDIDATE_ENDED:
                continue
            group, serving = str(plan.get('adGroupId') or ''), str(plan.get('servingAdId') or '')
            observed = ((c.get('readback') or {}).get('observed') or {})
            new = str(observed.get('new_ad_id') or '') or new_ad_from(
                ((c.get('receipt') or {}).get('resource_names') or []), group)
            if group and serving and new:
                out.setdefault((group, serving), set()).add(new)
    return out


def candidates_measured(db, slug, group, ad, memo=None) -> set:
    """Round 1037: the new ad ids whose side by side measurement beside this
    serving ad has ended (a create-ad change naming it as servingAdId whose
    measurement is mature, inconclusive or cancelled). A loop store that
    cannot be read gives none, so every candidate stays pending until it
    ages out (the safe side). Review of round 1037 (N3): the loop store is
    read once per request; a caller handling several ads (batch drafts)
    passes one memo dict, and the index read for the first ad serves the
    rest. It is read at all only when a candidate with a known id is
    waiting (candidates_pending)."""
    memo = {} if memo is None else memo
    if 'ended' not in memo:
        try:
            memo['ended'] = _ended_index(db, slug)
        except Exception:  # noqa: BLE001
            memo['ended'] = {}
    return set(memo['ended'].get((str(group), str(ad))) or ())


def candidates_pending(db, slug, group, ad, now=None, memo=None):
    """Round 1037: the candidates still waiting beside this serving ad, newest
    last, as {"newAdId", "at", "status"}. Raises when the candidate record
    cannot be read (the caller decides: live_copy gives no state, the
    prepare guard asks for a confirmation). A mark whose time cannot be read
    stays pending until a measurement ends it."""
    snap = _candidate_ref(db, slug, group, ad).get()
    held = (snap.to_dict() or {}) if snap.exists else {}
    marks = [c for c in held.get('candidates') or [] if isinstance(c, dict)]
    if not marks:
        return []
    now = now or dt.datetime.now(dt.timezone.utc)
    ended = None
    out = []
    for c in marks:
        try:
            when = dt.datetime.fromisoformat(str(c.get('at') or '').replace('Z', '+00:00'))
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            if now - when > dt.timedelta(days=CANDIDATE_DAYS):
                continue
        except ValueError:
            pass
        new = str(c.get('newAdId') or '')
        if new:
            if ended is None:
                ended = candidates_measured(db, slug, group, ad, memo)
            if new in ended:
                continue
        out.append({'newAdId': new, 'at': str(c.get('at') or '')[:40], 'status': str(c.get('status') or '')})
    return out


def second_candidate_why(db, slug, group, ad):
    """Round 1037: before a new paused ad is prepared for this serving ad,
    (why, details): why is CANDIDATE_ASK when a candidate is pending,
    CANDIDATE_UNREAD when the record cannot be read (the safe side: ask),
    else "". Read here, on the server, never from the page."""
    try:
        waiting = candidates_pending(db, slug, group, ad)
    except Exception as exc:  # noqa: BLE001 - fail safe toward the warning
        import logging
        logging.getLogger(__name__).warning('copy candidate record not read for %s: %s', slug,
                                            type(exc).__name__)
        return CANDIDATE_UNREAD, {'note': CANDIDATE_UNREAD, 'readFailed': True, 'candidates': []}
    if waiting:
        return CANDIDATE_ASK, {'note': CANDIDATE_NOTE, 'readFailed': False, 'candidates': waiting}
    return '', None


# Codex review of round 1037 (C1037-1, round 1041): two applies of two
# different drafts for one serving ad, run at the same time, could both read
# an empty candidate record before either wrote its mark, so both sent a new
# paused ad without the second yes. Manage's own claim did not stop it: the
# two create plans have different claim keys. copy_apply now holds one send
# claim per client, ad group and serving ad from the candidate check through
# the send and the mark, and checks the candidates again inside it.
#
# The claim has two layers. A lock in this process (two requests on one
# worker), and one lease document in the store (two workers), CREATED
# atomically, so of two requests exactly one makes it. Review of round 1041:
# a lease older than SEND_LEASE_S (its worker died) is taken over only by a
# write that names the update time it read, so of two takers one wins and no
# leftover lease can block the ad for good. SEND_LEASE_S is above the
# portal's 900 second request limit, so a live send never outlives its lease.
# The owner deletes the lease only while it still holds its token. A create
# whose answer was lost but whose lease landed is recognised by the token. A
# store with no atomic create (the test fakes) gets the process lock alone,
# and one with no write precondition never takes a stale lease over.
SEND_LEASE_S = 960
SEND_BUSY = ('Another new paused ad for this ad is being sent right now, so nothing was sent and your review is '
             'kept. Try again in a few minutes. If that one went through, you will be asked for a second yes.')
SEND_UNCHECKED = ('We could not check whether another new paused ad for this ad is being sent, so nothing was '
                  'sent and your review is kept. Try again in a moment.')
_SEND_LOCKS = {}
_SEND_LOCKS_GUARD = threading.Lock()


def _send_lease_ref(db, slug, group, ad):
    import hashlib
    key = hashlib.sha256(f'{group}:{ad}'.encode('utf-8')).hexdigest()
    return (db.collection('clients').document(slug)
            .collection('optimization_ad_send_leases').document(key))


def _lease_fresh(held, now):
    try:
        when = dt.datetime.fromisoformat(str((held or {}).get('at') or '').replace('Z', '+00:00'))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return (now - when).total_seconds() <= SEND_LEASE_S


def _take_lease(db, ref, body, now):
    """True when this call now holds the lease document."""
    try:
        ref.create(body)
        return True
    except Exception as exc:  # noqa: BLE001 - an existing lease, or a store that failed
        first = exc
    snap = ref.get()
    if not getattr(snap, 'exists', False):
        raise first
    held = snap.to_dict() or {}
    if held.get('token') == body['token']:
        return True                       # our create landed; its answer was lost
    if _lease_fresh(held, now):
        return False
    option = getattr(db, 'write_option', None)
    stamp = getattr(snap, 'update_time', None)
    if option is None or stamp is None:
        return False
    try:
        ref.update(body, option=option(last_update_time=stamp))
        return True
    except Exception:  # noqa: BLE001 - another taker won, or our answer was lost
        try:
            again = ref.get()
            return bool(getattr(again, 'exists', False)) and (again.to_dict() or {}).get('token') == body['token']
        except Exception:  # noqa: BLE001 - not known to be ours
            return False


def claim_send(db, slug, group, ad, actor='', now=None):
    """Round 1041: the one send claim for new paused ads beside this serving
    ad. Returns release(), a callable that gives the claim back (call it
    once, in a finally), or None when another send holds it. Raises when the
    store cannot be read or written (the caller sends nothing)."""
    key = (str(slug), str(group), str(ad))
    with _SEND_LOCKS_GUARD:
        lock = _SEND_LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        return None
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        token = uuid.uuid4().hex
        body = {'token': token, 'at': now.isoformat(), 'actor': str(actor or '')[:200],
                'adGroupId': str(group or ''), 'servingAdId': str(ad or '')}
        mine = None
        ref = _send_lease_ref(db, slug, group, ad)
        if getattr(ref, 'create', None) is not None:
            if not _take_lease(db, ref, body, now):
                lock.release()
                return None
            mine = ref
    except BaseException:
        lock.release()
        raise
    done = []

    def release():
        if done:
            return
        done.append(1)
        try:
            if mine is not None:
                snap = mine.get()
                if getattr(snap, 'exists', False) and (snap.to_dict() or {}).get('token') == token:
                    option = getattr(db, 'write_option', None)
                    stamp = getattr(snap, 'update_time', None)
                    if option is not None and stamp is not None:
                        mine.delete(option=option(last_update_time=stamp))
                    else:
                        mine.delete()
        except Exception as exc:  # noqa: BLE001 - the lease then ages out after SEND_LEASE_S
            import logging
            logging.getLogger(__name__).warning('copy send lease not released for %s: %s', slug,
                                                type(exc).__name__)
        finally:
            lock.release()
    return release


def read_all(db, slug, version, source=None):
    """Every stored analysis for this client, each marked against the context.

    A result generated under an older context version is stale: the reasoning
    it gives was true of the context it saw, and it is not reissued as though
    it were true of the current one.
    """
    out = {}
    gone = None
    for snap in (db.collection('clients').document(slug)
                 .collection(COLLECTION).stream()):
        held = snap.to_dict() or {}
        reasons = []
        if held.get('contextVersion') != version:
            reasons.append('Business context changed')
        if held.get('knowledgeCited'):
            # Round 132: a result that cited a finding which was since
            # retired, declined or contested is stale, and says why.
            if gone is None:
                try:
                    gone = {f.get('id') for f in _findings().list_findings(db, slug)
                            if f.get('status') in ('retired', 'declined') or f.get('contested_on')}
                except Exception:
                    gone = set()
            if any(fid in gone for fid in held.get('knowledgeCited') or []):
                reasons.append(STALE_KNOWLEDGE)
        if source is not None:
            original = held.get('source') or {}
            if str(original.get('account') or '') != str(source.get('account') or ''):
                reasons.append('Connected account changed or was not recorded')
            if any(original.get(k) != source.get(k) for k in ('start', 'end')):
                reasons.append('Date window changed or was not recorded')
        held['stale'] = bool(reasons)
        held['staleReasons'] = reasons
        key = held.get('rowId') or snap.id
        # Old documents used raw row IDs. Prefer the latest when both formats
        # exist; no destructive migration or arbitrary stream-order winner.
        if key not in out or str(held.get('generatedAt') or '') > str(out[key].get('generatedAt') or ''):
            out[key] = held
    return out


AD_FIELDS = ('SELECT ad_group_ad.ad.id, ad_group_ad.ad.name, '
             'ad_group.name, campaign.id, campaign.name, ad_group_ad.status, ad_group_ad.ad.final_urls, '
             'ad_group_ad.ad.responsive_search_ad.headlines, '
             'ad_group_ad.ad.responsive_search_ad.descriptions, '
             'ad_group_ad.ad.responsive_search_ad.path1, '
             'ad_group_ad.ad.responsive_search_ad.path2 '
             'FROM ad_group_ad')


def asset_list(items):
    """Google's asset list, flattened to what a person edits.

    Order is preserved because the order submitted is the order stored, but it
    is not a serving order: Google assembles combinations itself and only a pin
    constrains where an asset can appear.
    """
    out = []
    for item in items or []:
        pin = (item or {}).get('pinnedField') or ''
        out.append({'text': str((item or {}).get('text') or ''),
                    'pinnedField': '' if pin == 'UNSPECIFIED' else pin})
    return out


def fingerprint(headlines, descriptions, final_urls=None):
    """What the ad held when it was read, in one comparable string.

    Round 80 (Jefe, via his own review): "re-read the ad immediately before
    validation to detect stale edits." The approval already pins the operation,
    so the change that goes out is the change that was approved. What it did not
    pin was the ad the change was approved AGAINST. Somebody editing that ad in
    Google Ads between the review and the approval would have their work
    silently replaced, and the removal count the approver read would have been
    describing an ad that no longer existed.
    """
    import hashlib
    import json
    raw = json.dumps([asset_list(headlines), asset_list(descriptions), list(final_urls or [])],
                     sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def read_ad(sh, client, group, ad):
    """The one ad, or a refusal that says which of the two it was."""
    rows = sh._gads_search(
        client, AD_FIELDS + f' WHERE ad_group.id = {group} '
        f'AND ad_group_ad.ad.id = {ad}', timeout=(4, 20))
    if len(rows) != 1:
        raise ValueError('That ad was not returned for that ad group, so '
                         'nothing was read.')
    actual = rows[0]['adGroupAd']['ad']
    current = actual.get('responsiveSearchAd') or {}
    if not current:
        raise ValueError('This reads and writes a responsive search ad. Other '
                         'ad types are not edited here rather than edited '
                         'wrongly.')
    return rows[0], actual, current


# Round 1015 (O6 slice B): the two things an ad copy suggestion can do. The
# new paused ad is the default; editing the serving ad in place is only ever
# an explicit choice ("replace", exactly).
MODE_NEW = 'new'
MODE_REPLACE = 'replace'
NEW_AD_NOTE = ('This adds a new paused ad beside the serving ad, in the same ad group with the same final URL. '
               'The serving ad is not changed, and the new ad does not serve until someone turns it on.')


def approved_mode(db, token) -> str:
    """Review of round 1015: 'new' or 'replace' from the Manage approval's
    own plan (create-ad or edit-ad), or '' when it holds neither or cannot
    be read (then the guard decides, and Manage refuses an unknown token)."""
    import hashlib
    try:
        snap = (db.collection('manage_change_approvals')
                .document(hashlib.sha256(str(token).encode()).hexdigest()).get())
        held = snap.to_dict() if snap.exists else {}
    except Exception:  # noqa: BLE001
        return ''
    action = ((held or {}).get('plan') or {}).get('action')
    return {'create-ad': MODE_NEW, 'edit-ad': MODE_REPLACE}.get(action, '')


def copy_mode(value) -> str:
    """'replace' only when the request asks for exactly that; else 'new'."""
    return MODE_REPLACE if (value or {}).get('mode') == MODE_REPLACE else MODE_NEW


def serving_paths(current) -> dict:
    """The serving ad's display paths, carried to the new ad only when they
    pass the new ad's own checks (src/write/manage.rsa_paths); else none."""
    try:
        from src.write import manage as writer
    except ImportError:  # pragma: no cover - package layout
        return {}
    given = {k: (current or {}).get(k) for k in ('path1', 'path2')
             if isinstance((current or {}).get(k), str) and (current or {}).get(k).strip()}
    if not given:
        return {}
    try:
        return writer.rsa_paths(given)
    except ValueError:
        return {}


def make_blueprint(host):
    from flask import Blueprint, request, jsonify
    try:
        from . import (studio_host as sh, optimization_engine as engine,
                       optimization_context as contexts, optimization_provider,
                       manage_actions, page_capture as capture)
    except ImportError:
        import studio_host as sh, optimization_engine as engine
        import optimization_context as contexts
        import optimization_provider
        import manage_actions
        import page_capture as capture
    bp = Blueprint('optimization_jobs', __name__)

    def auth(slug, write=False):
        actor = host.authorize(slug, write=write)
        if write:
            host.verify_csrf(request)
        return actor

    @bp.errorhandler(ValueError)
    def bad(exc):
        return jsonify(error=str(exc)), 400

    def body():
        if request.content_length and request.content_length > 200000:
            raise ValueError('Request too large.')
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise ValueError('JSON object required.')
        return value

    def identifier(value):
        value = str(value or '')
        if not value.isdigit() or len(value) > 20:
            raise ValueError('A numeric Google ad group id is required for '
                             'every query. One query can run in several ad '
                             'groups, so the analysis never guesses which.')
        return value

    def window(client, chosen=None):
        """Thirty completed days in the account's own timezone, from Google."""
        try:
            rows = sh._gads_search(
                client, 'SELECT customer.time_zone FROM customer LIMIT 1',
                timeout=(4, 20))
            zone = rows[0]['customer']['timeZone']
            from zoneinfo import ZoneInfo
            end = dt.datetime.now(ZoneInfo(zone)).date() - dt.timedelta(days=1)
        except Exception as exc:
            raise ValueError('The account timezone could not be read, so no '
                             'analysis was run.') from exc
        if chosen is not None:
            try:
                first = dt.date.fromisoformat(chosen['start'])
                last = dt.date.fromisoformat(chosen['end'])
            except (KeyError, TypeError, ValueError):
                raise ValueError('Choose a valid completed date window.') from None
            if not 0 <= (last-first).days < 366 or last > end:
                raise ValueError('Analysis needs 1 to 366 completed days in the account timezone.')
            return str(first), str(last), zone
        return str(end - dt.timedelta(days=29)), str(end), zone

    @bp.get('/<slug>/optimize/analysis')
    def stored(slug):
        auth(slug)
        held = contexts.read(sh._db(), slug) or {}
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        from flask import request
        if request.args.get('start') and request.args.get('end'):
            start = str(dt.date.fromisoformat(request.args['start']))
            end = str(dt.date.fromisoformat(request.args['end']))
            if start > end:
                raise ValueError('The date window is reversed.')
        else:
            start, end, _ = window(client)
        source = {'account': sh._account_id(client), 'start': start, 'end': end}
        return jsonify(items=read_all(sh._db(), slug, held.get('version'), source),
                       contextVersion=held.get('version'))

    def linked_bundle(client, start, end, groups=None):
        try:
            from . import keyword_analysis as ka
        except ImportError:
            import keyword_analysis as ka
        return ka.read_bundle(lambda q: sh._gads_search(client, q, timeout=(4,20)), start, end, groups)

    def competition(slug, actor, client, keyword, source):
        try:
            evidence = host.reach_evidence(slug, actor, {'view':'keywords',
                'row':{'id':keyword['id'], 'adGroupId':keyword['adGroupId']},
                'dateRange':source['start']+'..'+source['end']})
        except Exception as exc:
            evidence = {'state':'unavailable', 'reason':type(exc).__name__}
        try:
            import hashlib
            key = hashlib.sha256(keyword['keywordRef'].encode()).hexdigest()
            doc = (sh._db().collection('clients').document(slug).collection('optimization_auctions').document(key).get())
            saved = doc.to_dict() if doc.exists else None
            if saved and saved.get('source') == source:
                evidence['auctionInsights'] = saved
            else:
                evidence['auctionInsights'] = {'state':'stale' if saved else 'not_imported',
                    'message':'Import a scoped Google Ads export for these exact comparison windows. No competitor spend is inferred.'}
        except Exception as exc:
            evidence['auctionInsights'] = {'state':'unavailable','message':type(exc).__name__}
        return evidence

    @bp.post('/<slug>/optimize/keyword-inspect')
    def keyword_inspect(slug):
        actor = auth(slug, True); value = body()
        client = host._client_row(slug)
        if not client: raise ValueError('Client not found.')
        group, kid = identifier(value.get('adGroupId')), identifier(value.get('keywordId'))
        start, end, zone = window(client, value.get('window'))
        source = {'account':sh._account_id(client), 'start':start,'end':end,'timezone':zone}
        bundle = linked_bundle(client, start, end, [group])
        keyword = next((k for k in bundle['keywords'] if k['id'] == kid and k['adGroupId'] == group), None)
        if keyword is None: raise ValueError('Keyword not returned in this account and group.')
        return jsonify(keyword=keyword, source=source, competition=competition(slug,actor,client,keyword,source))

    @bp.post('/<slug>/optimize/auction-import')
    def auction_import(slug):
        actor = auth(slug, True); value = body()
        if value.get('scopeConfirmed') is not True:
            raise ValueError('Confirm the export is for this keyword and both displayed windows.')
        client = host._client_row(slug)
        if not client: raise ValueError('Client not found.')
        group, kid = identifier(value.get('adGroupId')), identifier(value.get('keywordId'))
        start,end,zone = window(client, value.get('window'))
        source = {'account':sh._account_id(client),'start':start,'end':end,'timezone':zone}
        if value.get('source') != source: raise ValueError('The window changed. Inspect again before importing.')
        bundle = linked_bundle(client,start,end,[group])
        keyword = next((k for k in bundle['keywords'] if k['id'] == kid and k['adGroupId'] == group),None)
        if keyword is None: raise ValueError('Keyword not found in this account and group.')
        try:
            from .keyword_analysis import parse_auction_csv
        except ImportError:
            from keyword_analysis import parse_auction_csv
        import hashlib
        rows = parse_auction_csv(value.get('csv'))
        record = {'state':'imported', 'origin':'User-supplied scoped export; scope attested by operator',
                  'source':source,'keywordRef':keyword['keywordRef'],'rows':rows,'actor':actor,'importedAt':_now()}
        key = hashlib.sha256(keyword['keywordRef'].encode()).hexdigest()
        sh._db().collection('clients').document(slug).collection('optimization_auctions').document(key).set(record)
        return jsonify(record)

    @bp.post('/<slug>/optimize/analyze-keywords')
    def analyze_keywords(slug):
        actor = auth(slug, True); value = body(); wanted = value.get('rows')
        if not isinstance(wanted,list) or not 1 <= len(wanted) <= MAX_BATCH:
            raise ValueError('Select 1 to 20 keywords.')
        if any(not isinstance(r, dict) for r in wanted):
            raise ValueError('Every row must be an object.')
        ids = {(identifier(r.get('adGroupId')),identifier(r.get('keywordId'))) for r in wanted}
        client = host._client_row(slug)
        if not client: raise ValueError('Client not found.')
        start,end,zone = window(client, value.get('window'))
        source = {'account':sh._account_id(client),'start':start,'end':end,'timezone':zone}
        bundle = linked_bundle(client,start,end,[g for g,k in ids])
        rows = [k for k in bundle['keywords'] if (k['adGroupId'],k['id']) in ids]
        if len(rows) != len(ids): raise ValueError('Some keywords were not returned; no analysis was run.')
        held = contexts.read(sh._db(),slug) or {}; run = uuid.uuid4().hex
        for k in rows:
            k['competitiveEvidence'] = competition(slug,actor,client,k,source)
            k['id'] = 'keyword:'+k['keywordRef']
        # Round 132 (L24): the reviewed findings for these ad groups and
        # campaigns go to the model; what it cites is stored and recorded.
        knowledge = knowledge_for(sh._db(), slug, 'keywords', held, zone,
                                  [k.get('adGroupId') for k in rows], [k.get('campaignId') for k in rows])
        answer = engine.analyze('keywords',held,rows,source,optimization_provider.generate,
                                knowledge=knowledge)
        at = _now()
        for result in answer.get('results') or []:
            store(sh._db(),slug,result['id'],{'result':result,'contextVersion':held.get('version'),
                  'source':source,'actor':actor,'generatedAt':at,'runId':run,
                  'knowledgeUsed':result.get('knowledge_used') or [],
                  'knowledgeCited':result.get('knowledge_cited') or [],
                  'knowledgeFingerprint':answer.get('knowledge_fingerprint'),
                  'inputHash':answer.get('input_hash')})
        cite(sh._db(), slug, 'optimization_analysis:keywords', answer.get('results'), at)
        return jsonify(**answer,runId=run)

    @bp.post('/<slug>/optimize/analyze-batch')
    def analyze(slug):
        actor = auth(slug, True)
        value = body()
        rows = value.get('rows')
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BATCH:
            raise ValueError(f'Analyse 1 to {MAX_BATCH} queries at a time.')
        # Every row is checked before anything is read or spent. A query
        # without its ad group is refused here rather than guessed at later.
        wanted = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('Every row must be an object.')
            group = identifier(row.get('adGroupId'))
            term = str(row.get('term') or '').strip()
            if not term:
                raise ValueError('Every query needs its text.')
            wanted.append((group, term))

        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        held = contexts.read(sh._db(), slug) or {}
        start, end, zone = window(client, value.get('window'))
        source = {'account': sh._account_id(client), 'start': start,
                  'end': end, 'timezone': zone}
        run_id = uuid.uuid4().hex

        # Exact dates and keyword linkage, retaining non-keyword queries too.
        bundle = linked_bundle(client,start,end,[g for g,t in wanted])
        groups = {}
        for group, term in wanted:
            if group not in groups:
                data = {'state':'complete','capped':bundle['capped'],
                        'rows':[t for t in bundle['terms'] if t['adGroupId']==group]}
                if data.get('state') != 'complete':
                    raise ValueError('The search term report for ad group '
                                     f'{group} could not be read, so nothing '
                                     'was analysed.')
                groups[group] = data

        prepared, missing = [], []
        for group, term in wanted:
            data = groups[group]
            found = [r for r in (data.get('rows') or []) if r.get('term') == term]
            if len(found) != 1:
                missing.append({
                    'id': f'{group}:{term}', 'state': 'unavailable',
                    'reason': ('The report reached its row limit, so this query '
                               'could not be found in it. Narrow the scope.'
                               if data.get('capped') else
                               'This query is not in the returned report for '
                               'that ad group.')})
                continue
            prepared.append({**found[0], 'id': f'{group}:{term}', 'term': term,
                             'adGroupId': group,
                             'cohort': data.get('rows') or [],
                             'proposal_level': 'ad group'})

        results = list(missing)
        answer = {}
        if prepared:
            evidence_cache = {}
            by_ref = {k['keywordRef']:k for k in bundle['keywords']}
            for row in prepared:
                row['linkageLimitations'] = [bundle['coverageNote'],bundle['mappingError'],bundle['keywordError']]
                for link in row.get('keywordLinks') or []:
                    ref = link['keywordRef']
                    if ref in by_ref and ref not in evidence_cache:
                        evidence_cache[ref] = competition(slug,actor,client,by_ref[ref],source)
                    link['competitiveEvidence'] = evidence_cache.get(ref,{'state':'unavailable'})
            # Round 132 (L24): the reviewed findings for these ad groups and
            # their campaigns, beside the context and the evidence. They never
            # ground a negative: that still needs a business context quote.
            knowledge = knowledge_for(sh._db(), slug, 'search_terms', held, zone,
                                      [r.get('adGroupId') for r in prepared],
                                      [r.get('campaignId') for r in prepared])
            answer = engine.analyze('search_terms', held, prepared, source,
                                    optimization_provider.generate, knowledge=knowledge)
            results.extend(answer.get('results') or [])

        db = sh._db()
        at = _now()
        for result in results:
            store(db, slug, str(result.get('id') or uuid.uuid4().hex), {
                'result': result, 'contextVersion': held.get('version'),
                'runId': run_id, 'generatedAt': at, 'actor': actor,
                'source': source,
                'knowledgeUsed': result.get('knowledge_used') or [],
                'knowledgeCited': result.get('knowledge_cited') or [],
                'knowledgeFingerprint': answer.get('knowledge_fingerprint'),
                'inputHash': answer.get('input_hash')})
        cite(db, slug, 'optimization_analysis:search_terms', results, at)
        complete = [r for r in results if r.get('state') == 'complete']
        return jsonify(
            runId=run_id, contextVersion=held.get('version'), source=source,
            state=('complete' if len(complete) == len(results) else
                   'partial' if complete else 'failed'),
            inputHash=answer.get('input_hash'),
            knowledgeFingerprint=answer.get('knowledge_fingerprint'),
            results=results), (200 if complete else 502)

    @bp.post('/<slug>/optimize/message-review')
    def message_review(slug):
        """One bounded review. Browser batches sequentially with visible failures."""
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('Client not found.')
        try:
            from . import message_match as mm
        except ImportError:
            import message_match as mm
        group, ad = identifier(value.get('adGroupId')), identifier(value.get('adId'))
        held = contexts.read(sh._db(), slug) or {}
        start, end, zone = window(client, value.get('window'))
        source = {'account':sh._account_id(client), 'start':start, 'end':end, 'timezone':zone}
        row, actual, current = read_ad(sh, client, group, ad)
        # Labels, content and destination come from this client's account.
        urls = actual.get('finalUrls') or []
        if len(urls) != 1:
            raise ValueError('This ad needs one unambiguous final URL for a page review.')
        contexts.run_input('congruence', held, [actual], source)
        try:
            page = capture.fetch(urls[0])
            account = mm.evidence(lambda q: sh._gads_search(client,q,timeout=(4,20)), group, ad, source)
            label = {'adGroupId':group,'adId':ad,'campaign':row.get('campaign',{}).get('name',''),
                     'adGroup':row.get('adGroup',{}).get('name',''),
                     'name':actual.get('name') or (current.get('headlines') or [{}])[0].get('text',''),
                     'assets':current,'finalUrl':urls[0]}
            result = mm.build(held,source,label,page,account,optimization_provider.generate)
        except Exception as exc:
            return jsonify(state='unavailable',error=str(exc)), 502
        run_id = uuid.uuid4().hex
        payload = {'result':result,'contextVersion':held['version'],'source':source,
                   'runId':run_id,'generatedAt':_now(),'actor':actor}
        store(sh._db(),slug,'journey:'+group+':'+ad,payload)
        return jsonify(**payload)

    @bp.post('/<slug>/optimize/generate-copy')
    def generate_copy(slug):
        """Message Match, run for the copy workspace.

        The workspace shows nothing until this has run against a real ad and a
        real page snapshot. There is no fixture path and no placeholder copy.
        """
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        page_id = str(value.get('pageId') or '')
        if not page_id or '/' in page_id:
            raise ValueError('Save the landing page evidence first. A draft '
                             'cannot be written without the page the ad sends '
                             'people to.')
        snap = (sh._db().collection('optimization_page_evidence')
                .document(slug).collection('items').document(page_id).get())
        if not snap.exists:
            raise ValueError('That page evidence was not found.')
        page = snap.to_dict()
        held = contexts.read(sh._db(), slug) or {}
        start, end, zone = window(client, value.get('window'))
        source = {'account': sh._account_id(client), 'start': start,
                  'end': end, 'timezone': zone}

        if value.get('assetGroupId'):
            group = identifier(value.get('assetGroupId'))
            assets = sh._gads_search(
                client, 'SELECT asset_group.id, asset_group.name, '
                'campaign.name, asset_group.final_urls, '
                'asset_group_asset.field_type, asset.text_asset.text '
                f'FROM asset_group_asset WHERE asset_group.id = {group} LIMIT 100',
                timeout=(4, 20))
            if not assets:
                raise ValueError('That asset group returned no assets.')
            urls = (assets[0].get('assetGroup') or {}).get('finalUrls') or []
            if page['url'] not in urls:
                raise ValueError('The saved page URL is not a final URL of that '
                                 'asset group, so the draft would be about a '
                                 'different page.')
            row = {'id': 'assetgroup:' + group, 'campaign_type': 'PMAX',
                   'assets': assets, 'page': page,
                   'intent_availability': 'Search intent is not returned by the '
                                          'asset read; no query is invented.'}
            label = {'campaign': (assets[0].get('campaign') or {}).get('name'),
                     'adGroup': (assets[0].get('assetGroup') or {}).get('name'),
                     'ad': 'Asset group', 'assetGroupId': group,
                     'campaignType': 'PMAX'}
        else:
            group = identifier(value.get('adGroupId'))
            ad = identifier(value.get('adId'))
            ads = sh._gads_search(
                client, 'SELECT ad_group_ad.ad.id, ad_group.name, '
                'campaign.id, campaign.name, ad_group_ad.ad.name, '
                'ad_group_ad.ad.responsive_search_ad.headlines, '
                'ad_group_ad.ad.responsive_search_ad.descriptions, '
                'ad_group_ad.ad.final_urls FROM ad_group_ad '
                f'WHERE ad_group.id = {group} AND ad_group_ad.ad.id = {ad}',
                timeout=(4, 20))
            if len(ads) != 1:
                raise ValueError('That ad was not returned for that ad group.')
            actual = ads[0]['adGroupAd']['ad']
            if not actual.get('responsiveSearchAd'):
                raise ValueError('This generator reads a responsive search ad. '
                                 'Other ad types are not drafted here rather '
                                 'than drafted wrongly.')
            if page['url'] not in (actual.get('finalUrls') or []):
                raise ValueError('The saved page URL is not a final URL of that '
                                 'ad, so the draft would be about a different '
                                 'page.')
            terms = host.manage_view(
                slug, actor, 'searchterms',
                {'dateRange': start + '..' + end, 'scope': {'adGroupId': group},
                 'columns': ['cost', 'clicks', 'conversions']})
            if terms.get('state') != 'complete':
                raise ValueError('The search intent for that ad group could not '
                                 'be read, so no draft was written.')
            row = {'id': f'{group}:{ad}', 'campaign_type': 'SEARCH',
                   'ad': actual, 'terms': (terms.get('rows') or [])[:20],
                   'terms_capped': bool(terms.get('capped')), 'page': page}
            # Round 675: the next draft knows when the last one went live.
            _live = live_copy(sh._db(), slug, group, ad)
            if _live:
                row['live_copy'] = _live
            # Round 80 (Jefe): "why is the master analysis emty". Four of its
            # columns were reading keys nothing ever wrote. The run knew the
            # campaign, the ad group and the ad all along; it just threw them
            # away before storing, so every row rendered blank and the PMax
            # button could never appear because campaignType was never set.
            label = {'campaign': (ads[0].get('campaign') or {}).get('name'),
                     'adGroup': (ads[0].get('adGroup') or {}).get('name'),
                     'ad': actual.get('name') or ad,
                     'adGroupId': group, 'adId': ad, 'campaignType': 'SEARCH',
                     'campaignId': str((ads[0].get('campaign') or {}).get('id') or '')}

        # Round 542 (circles audit Oct 24, rank 29): the reviewed findings
        # for this ad group and campaign go to the model beside the context
        # and the evidence; what it read and cited is stored and recorded.
        # An asset group has no ad group to scope by, so a Performance Max
        # draft reads none (as before) rather than another group's findings.
        knowledge = (copy_knowledge(sh._db(), slug, held, source, label.get('adGroupId'),
                                    label.get('campaignId'))
                     if label.get('campaignType') == 'SEARCH' else None)
        answer = engine.analyze('message_match', held, [row], source,
                                optimization_provider.generate, knowledge=knowledge)
        run_id = uuid.uuid4().hex
        result = (answer.get('results') or [{}])[0]
        at = _now()
        store(sh._db(), slug, 'copy:' + str(row['id']), dict(
            label,
            result=result,
            contextVersion=held.get('version'), runId=run_id,
            generatedAt=at, actor=actor, source=source,
            **knowledge_fields(result, answer)))
        cite(sh._db(), slug, 'optimization_analysis:copy', answer.get('results'), at)
        return jsonify(runId=run_id, **answer), (
            200 if answer.get('state') == 'complete' else 502)


    @bp.post('/<slug>/optimize/ad-assets')
    def ad_assets(slug):
        """Everything the ad is carrying right now, for a person to edit.

        Round 80 (Jefe): "retrieve every existing headline and description,
        display the complete current set." The workspace used to show only what
        a run had just drafted, which meant a person editing an eleven headline
        ad was looking at three boxes and could not see the eight they were
        about to remove until the review panel told them afterwards. The set
        they edit is now the set the ad holds.

        A read, not a write: nothing here touches the account.
        """
        auth(slug)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        group = identifier(value.get('adGroupId'))
        ad = identifier(value.get('adId'))
        row, actual, current = read_ad(sh, client, group, ad)
        urls = actual.get('finalUrls') or []
        order_note = ('The order below is the order this ad stores. It is not a '
                      'serving order: Google assembles the combinations itself, and '
                      'only a pin decides where an asset can appear.')
        # Round 1037 (circles audit Dec 5, rank 10): the copy panel shows
        # this answer's note above the set (renderDrafts, adState.note), so a
        # serving ad with a new paused ad still waiting to be measured beside
        # it says so there first, from live_copy's state, with no page change.
        live = live_copy(sh._db(), slug, group, ad)
        pending = live if (live or {}).get('state') == 'candidate_pending' else None
        return jsonify(
            candidatePending=pending,
            adGroupId=group, adId=ad,
            campaign=(row.get('campaign') or {}).get('name') or '',
            adGroup=(row.get('adGroup') or {}).get('name') or '',
            name=actual.get('name') or '',
            finalUrls=urls,
            headlines=asset_list(current.get('headlines')),
            descriptions=asset_list(current.get('descriptions')),
            fingerprint=fingerprint(current.get('headlines'),
                                    current.get('descriptions'), urls),
            limits={'headlines': [3, 15], 'descriptions': [2, 4],
                    'headline': 30, 'description': 90},
            pins={'headline': ['HEADLINE_1', 'HEADLINE_2', 'HEADLINE_3'],
                  'description': ['DESCRIPTION_1', 'DESCRIPTION_2']},
            note=(pending['note'] + ' ' + order_note) if pending else order_note)

    @bp.post('/<slug>/optimize/context-scan')
    def context_scan(slug):
        """Read the company's own website and propose the business context.

        Round 84 (Jefe): "it should have something like scan website so it
        inputs that information with for them adn they can then edit the
        information as they see fit."

        Nothing here is saved. It proposes values into the form and the person
        edits them and presses save, which is the only reason a website is
        allowed anywhere near the fields every later analysis is judged
        against. Every proposed value quotes the page it came from, and a
        proposal whose quote is not on the page is dropped rather than shown.
        """
        auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        url = str(value.get('url') or '').strip()
        if not url:
            raise ValueError('Give the website to read.')
        try:
            page = capture.fetch(url)
        except capture.CaptureRefused as refused:
            raise ValueError(str(refused))
        start, end, zone = window(client)
        answer = engine.analyze(
            'context_scan', {}, [{'id': 'scan', 'page': page}],
            {'account': sh._account_id(client), 'start': start, 'end': end,
             'timezone': zone}, optimization_provider.generate)
        return jsonify(**answer), (
            200 if answer.get('state') == 'complete' else 502)

    @bp.post('/<slug>/optimize/context-numbers')
    def context_numbers(slug):
        """The account's own trailing cost per conversion, cost per click and
        conversion rate, offered as a starting point for the thresholds.

        Round 84 (Jefe): "For th enumbers element on this section not sure if
        you can fill in this information for them based on verified industry
        research or not."

        Not from industry research, and the reason is worth stating rather than
        burying. Whatever goes in these three fields becomes the threshold
        every later analysis judges this account against: a CPA above target is
        what makes a query read as expensive. A benchmark carries no
        information about THIS account's offer, margin, geography or funnel, so
        dropping one into a target field would silently steer every
        recommendation afterwards with a number nobody chose.

        What this reads instead is the account's own recorded performance over
        the trailing window. That is checkable, it is specific to them, and it
        is the honest anchor for a target. It is still not a target: a target
        is a decision about what the business is willing to pay, and only a
        person makes that. The panel says so, and nothing here is saved.
        """
        auth(slug, True)
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        # Google has no LAST_90_DAYS enum and DURING belongs in the WHERE
        # clause on segments.date, not after FROM. Verified against Google's
        # own date range documentation after writing it wrong: the supported
        # predefined ranges stop at LAST_30_DAYS, so ninety days has to be an
        # explicit BETWEEN, dated in the account's own timezone the way every
        # other window on this page is.
        days = 90
        _, end, zone = window(client)
        start = str(dt.date.fromisoformat(end) - dt.timedelta(days=days - 1))
        rows = sh._gads_search(
            client,
            'SELECT metrics.cost_micros, metrics.clicks, metrics.conversions, '
            'segments.date FROM customer '
            f"WHERE segments.date BETWEEN '{start}' AND '{end}'",
            timeout=(4, 30))
        cost = sum(float((r.get('metrics') or {}).get('costMicros') or 0)
                   for r in rows) / 1_000_000
        clicks = sum(float((r.get('metrics') or {}).get('clicks') or 0)
                     for r in rows)
        conversions = sum(float((r.get('metrics') or {}).get('conversions') or 0)
                          for r in rows)
        if not rows or not clicks:
            return jsonify(
                state='unavailable', days=days, rows=len(rows),
                reason=f'This account recorded no clicks from {start} to '
                       f'{end}, so it has no numbers of its own to offer. Fill these in from what the business is '
                       'willing to pay.')
        return jsonify(
            state='complete', days=days, rows=len(rows),
            cost=round(cost, 2), clicks=int(clicks),
            conversions=round(conversions, 2),
            # A zero here is a real answer, not a missing one: an account that
            # recorded no conversions has no cost per conversion, and saying so
            # beats dividing by zero and calling it unknown.
            target_cpa=(round(cost / conversions, 2) if conversions else None),
            max_cpc=(round(cost / clicks, 2) if clicks else None),
            min_cvr=(round(conversions / clicks, 4) if clicks else None),
            window={'start': start, 'end': end, 'timezone': zone},
            note=f'What this account actually recorded from {start} to {end} '
                 'in its own timezone, not a target and not an industry '
                 'benchmark. A target '
                 'is what the business is willing to pay, which is a decision '
                 'rather than a reading. Edit these before saving.',
            unavailable=(None if conversions else
                         'No conversion was recorded in this window, so this '
                         'account has no cost per conversion of its own. That '
                         'field is left for you.'))

    @bp.post('/<slug>/optimize/batch-copy')
    def batch_copy(slug):
        """Draft copy for a set of ads in one pass.

        Round 82 (Jefe): "it should be able to create drafts of the ad copy in
        mass nobody has time to go one by one if their is a problem."

        One ad at a time was the shape of the first build and it does not
        survive contact with an account that has forty of them. This runs the
        same per ad generation the workspace runs, in a loop, and reports every
        ad separately: the ones that produced drafts, and the ones that did not
        with the reason. A batch that hides its failures is worse than no
        batch, because the missing ad looks done.

        Each ad's page is captured from its own final URL, so nothing has to be
        pasted per ad.
        """
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        ads = value.get('ads')
        if not isinstance(ads, list) or not 1 <= len(ads) <= MAX_BATCH:
            raise ValueError(f'Draft 1 to {MAX_BATCH} ads per run.')
        held = contexts.read(sh._db(), slug) or {}
        start, end, zone = window(client, value.get('window'))
        source = {'account': sh._account_id(client), 'start': start,
                  'end': end, 'timezone': zone}
        run_id = uuid.uuid4().hex
        done, failed = [], []
        pages = {}
        # Review of round 1037 (N3): one read of the loop store for the batch.
        loop_memo = {}
        for item in ads:
            group = identifier((item or {}).get('adGroupId'))
            ad = identifier((item or {}).get('adId'))
            label = {'adGroupId': group, 'adId': ad,
                     'campaign': (item or {}).get('campaign') or '',
                     'adGroup': (item or {}).get('adGroup') or '',
                     'ad': (item or {}).get('name') or ad,
                     'campaignType': 'SEARCH'}
            try:
                row, actual, current = read_ad(sh, client, group, ad)
                urls = actual.get('finalUrls') or []
                if len(urls) != 1:
                    raise ValueError('This ad carries '
                                     + (f'{len(urls)} final URLs' if urls
                                        else 'no final URL')
                                     + ', so the page it sends people to is '
                                       'not a single page.')
                url = urls[0]
                if url not in pages:
                    # One capture per distinct page, not one per ad. Forty ads
                    # pointing at one page is one fetch.
                    page = capture.fetch(url)
                    key = uuid.uuid4().hex
                    record = dict(page, snapshot_id=key, actor=actor,
                                  observed_at=page['fetched_at'])
                    (sh._db().collection('optimization_page_evidence')
                     .document(slug).collection('items').document(key)
                     .set(record))
                    pages[url] = record
                terms = host.manage_view(
                    slug, actor, 'searchterms',
                    {'dateRange': start + '..' + end, 'scope': {'adGroupId': group},
                     'columns': ['cost', 'clicks', 'conversions']})
                if terms.get('state') != 'complete':
                    raise ValueError('The search intent for this ad group could '
                                     'not be read, so no draft was written.')
                # Round 542: the same reviewed findings a single draft reads.
                campaign_id = str((row.get('campaign') or {}).get('id') or '')
                knowledge = copy_knowledge(sh._db(), slug, held, source, group, campaign_id)
                _row = {'id': f'{group}:{ad}', 'campaign_type': 'SEARCH',
                        'ad': actual, 'terms': (terms.get('rows') or [])[:20],
                        'terms_capped': bool(terms.get('capped')),
                        'page': pages[url]}
                # Round 675: the next draft knows when the last one went live.
                _live = live_copy(sh._db(), slug, group, ad, memo=loop_memo)
                if _live:
                    _row['live_copy'] = _live
                answer = engine.analyze('message_match', held, [_row], source,
                                        optimization_provider.generate, knowledge=knowledge)
                result = (answer.get('results') or [{}])[0]
                if result.get('state') != 'complete':
                    raise ValueError(result.get('error') or result.get('reason')
                                     or 'No draft was produced.')
                store(sh._db(), slug, 'copy:' + f'{group}:{ad}', dict(
                    label, result=result, contextVersion=held.get('version'),
                    runId=run_id, generatedAt=_now(), actor=actor,
                    source=source,
                    campaignId=campaign_id, **knowledge_fields(result, answer)))
                cite(sh._db(), slug, 'optimization_analysis:copy', answer.get('results'), _now())
                done.append(dict(label, drafts=len(result.get('drafts') or []),
                                 finding=result.get('finding') or ''))
            except capture.CaptureRefused as refused:
                failed.append(dict(label, error=str(refused)))
            except Exception as exc:                 # noqa: BLE001
                failed.append(dict(label, error=host._read_error(exc)
                                   if hasattr(host, '_read_error') else str(exc)))
        return jsonify(
            runId=run_id, contextVersion=held.get('version'),
            done=done, failed=failed,
            pagesCaptured=len(pages),
            state=('complete' if done and not failed else
                   'partial' if done else 'failed'),
            note='Every ad is reported. An ad that produced nothing says why '
                 'rather than being left out.'), 200

    @bp.post('/<slug>/optimize/ad-index')
    def ad_index(slug):
        """Every search ad in the account, as campaign then ad group then ad.

        Round 82 (Jefe): "making them search by the id is inconvenient nobody
        does that it should be by enabled paused, campaign, ad group, then ad."

        Right, and the id boxes were a placeholder that outstayed their welcome.
        Nobody knows an ad id. One read returns the tree, the page filters it,
        and the ids go back to being what they are: something the machine needs
        and the person never types.

        Removed ads are not offered. An ad that no longer exists is not a thing
        anybody wants to edit.
        """
        auth(slug)
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        status = str(body().get('status') or 'ENABLED,PAUSED').upper()
        wanted = [s for s in status.split(',')
                  if s in ('ENABLED', 'PAUSED')] or ['ENABLED', 'PAUSED']
        quoted = ', '.join("'%s'" % s for s in wanted)
        rows = sh._gads_search(
            client,
            'SELECT campaign.id, campaign.name, campaign.status, '
            'ad_group.id, ad_group.name, ad_group.status, '
            'ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.status, '
            'ad_group_ad.ad.final_urls, '
            'ad_group_ad.ad.responsive_search_ad.headlines '
            'FROM ad_group_ad '
            'WHERE ad_group_ad.ad.type = RESPONSIVE_SEARCH_AD '
            f'AND ad_group_ad.status IN ({quoted}) '
            'AND ad_group.status != REMOVED '
            'AND campaign.status != REMOVED '
            'ORDER BY campaign.name LIMIT 2000', timeout=(4, 30))
        campaigns = {}
        for row in rows:
            campaign = row.get('campaign') or {}
            group = row.get('adGroup') or {}
            ad = (row.get('adGroupAd') or {}).get('ad') or {}
            urls = ad.get('finalUrls') or []
            heads = [(h or {}).get('text') or '' for h in
                     (ad.get('responsiveSearchAd') or {}).get('headlines') or []]
            entry = campaigns.setdefault(str(campaign.get('id')), {
                'id': str(campaign.get('id')), 'name': campaign.get('name') or '',
                'status': campaign.get('status') or '', 'adGroups': {}})
            held = entry['adGroups'].setdefault(str(group.get('id')), {
                'id': str(group.get('id')), 'name': group.get('name') or '',
                'status': group.get('status') or '', 'ads': []})
            held['ads'].append({
                'id': str(ad.get('id')),
                # Most responsive search ads have no name. The first headline is
                # what a person actually recognises the ad by.
                'name': ad.get('name') or (heads[0] if heads else 'Untitled ad'),
                'status': (row.get('adGroupAd') or {}).get('status') or '',
                'finalUrl': urls[0] if len(urls) == 1 else '',
                'urlCount': len(urls),
                'headlineCount': len(heads)})
        out = []
        for campaign in campaigns.values():
            campaign['adGroups'] = sorted(campaign['adGroups'].values(),
                                          key=lambda g: g['name'].lower())
            for group in campaign['adGroups']:
                group['ads'].sort(key=lambda a: a['name'].lower())
            out.append(campaign)
        out.sort(key=lambda c: c['name'].lower())
        return jsonify(campaigns=out, statuses=wanted,
                       adCount=sum(len(g['ads']) for c in out
                                   for g in c['adGroups']),
                       capped=len(rows) >= 2000,
                       note='Responsive search ads only, because those are the '
                            'ones this can read and write.')

    @bp.post('/<slug>/optimize/capture-page')
    def capture_page(slug):
        """Fetch the page the ad points at, rather than asking someone to paste it.

        Round 82 (Jefe): "it should already know the final url based on what the
        ad is pointing to as well why do i need to put that and that includes
        the landing page text."

        The paste route still exists and still carries its old label. This one
        records what actually happened: the URL asked for, the URL it ended on,
        the status a visitor would have got, the bytes and a hash. That is more
        checkable than a paste, not less, which is why it is worth doing.
        """
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        url = str(value.get('url') or '').strip()
        if not url and value.get('adId'):
            _, actual, _ = read_ad(sh, client,
                                   identifier(value.get('adGroupId')),
                                   identifier(value.get('adId')))
            urls = actual.get('finalUrls') or []
            if len(urls) != 1:
                raise ValueError('That ad carries '
                                 + (str(len(urls)) + ' final URLs'
                                    if urls else 'no final URL')
                                 + ', so there is no single page to read. Give '
                                   'the URL instead.')
            url = urls[0]
        if not url:
            raise ValueError('Give a URL, or an ad to take it from.')
        try:
            page = capture.fetch(url)
        except capture.CaptureRefused as refused:
            raise ValueError(str(refused))
        key = uuid.uuid4().hex
        record = dict(page, snapshot_id=key, actor=actor,
                      observed_at=page['fetched_at'])
        (sh._db().collection('optimization_page_evidence').document(slug)
         .collection('items').document(key).set(record))
        # The HTML travels back so the audit can run without a second fetch;
        # the stored copy keeps it too, because an audit nobody can reproduce
        # is not evidence.
        return jsonify(id=key, **record)

    @bp.post('/<slug>/optimize/page-evidence')
    def page_evidence(slug):
        """"Save pasted text": the paste fallback beside capture-page.

        Round 523 (circles audit Oct 24, rank 12): this lived in
        optimization_api, whose blueprint is never registered, so the button
        answered 404. It is the same write as before, now under the same
        checks as its siblings: a signed in person with access (authorize)
        and their own session token (verify_csrf, the mark_sign value). What
        is stored says it is text a person supplied, never a capture.
        """
        actor = auth(slug, True)
        value = body()
        from urllib.parse import urlsplit
        url = engine.text(value.get('url'), 2048)
        if urlsplit(url).scheme not in ('https', 'http'):
            raise ValueError('Give the page address, starting with http or https.')
        record = {'url': url, 'text': engine.text(value.get('text'), 20000),
                  'observed_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                  'source': 'User supplied page text; not a verified browser capture',
                  'actor': actor}
        key = uuid.uuid4().hex
        record['snapshot_id'] = key
        record['hash'] = engine.digest(record)
        (sh._db().collection('optimization_page_evidence').document(slug)
         .collection('items').document(key).set(record))
        return jsonify(id=key, **record), 201

    @bp.post('/<slug>/optimize/audit-page')
    def audit_page(slug):
        """The forensic breakdown, before anybody writes new copy for the page."""
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        page_id = str(value.get('pageId') or '')
        if not page_id or '/' in page_id:
            raise ValueError('Capture the page first. An audit of header tags, '
                             'alt text and DOM order needs the page itself.')
        snap = (sh._db().collection('optimization_page_evidence')
                .document(slug).collection('items').document(page_id).get())
        if not snap.exists:
            raise ValueError('That page evidence was not found.')
        page = snap.to_dict()
        if page.get('truncated'):
            raise ValueError('The captured page was truncated. Capture a complete page before running the audit.')
        if not page.get('html'):
            raise ValueError('That snapshot is pasted text, not a captured '
                             'page. The audit reads the HTML, so capture the '
                             'page instead of pasting it.')
        held = contexts.read(sh._db(), slug) or {}
        start, end, zone = window(client, value.get('window'))
        answer = engine.analyze(
            'page_audit', held,
            [{'id': 'page:' + page_id, 'page': page}],
            {'account': sh._account_id(client), 'start': start, 'end': end,
             'timezone': zone}, optimization_provider.generate)
        run_id = uuid.uuid4().hex
        store(sh._db(), slug, 'audit:' + page_id, {
            'result': (answer.get('results') or [{}])[0],
            'url': page.get('final_url') or page.get('url'),
            'contextVersion': held.get('version'), 'runId': run_id,
            'generatedAt': _now(), 'actor': actor})
        return jsonify(runId=run_id, **answer), (
            200 if answer.get('state') == 'complete' else 502)

    @bp.post('/<slug>/optimize/copy-prepare')
    def copy_prepare(slug):
        """Put an edited asset set into a responsive search ad, through the gate.

        Round 79 (Jefe): "i click read/edit pmax draft then the draft below
        creates copy that goes in that asset/ad?" It did not. The workspace
        wrote drafts and a person copied them into Google Ads by hand.

        Round 80: the set submitted is now the complete set the person edited,
        pins included, and the ad is fingerprinted as it was read so the
        approval can be refused later if somebody else edits the ad in between.

        Round 1015 (O6 slice B; Jefe, Nov 30: "An ad copy suggestion makes a
        new paused ad beside the serving ad by default, instead of
        overwriting it, so the measurement has a comparison"). By default the
        set becomes a NEW PAUSED ad (Manage create-ad) in the serving ad's ad
        group, with its final URL, and the serving ad is left as it is. Only
        a request carrying mode "replace", exactly, edits the serving ad in
        place as below; any other value, or none, is the new paused ad.

        The thing that has to stay visible when the ad is edited in place,
        because it is how Google works: an ad update REPLACES the whole
        headline and description set.
        Applying three headlines to an ad carrying eleven removes eight. So the
        ad is read first, what would be removed is counted, and that count
        travels back with the plan. Nothing is applied here; this only compiles
        the change and asks Google to validate it, exactly as the negative
        editor does, and the approval that comes back is single use.

        Asset group text is not written here. The writer has no operation for
        it, and a button that silently does nothing is worse than no button.
        """
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        group = identifier(value.get('adGroupId'))
        ad = identifier(value.get('adId'))
        headlines = value.get('headlines')
        descriptions = value.get('descriptions')
        if not isinstance(headlines, list) or not 3 <= len(headlines) <= 15:
            raise ValueError('A responsive search ad takes 3 to 15 headlines.')
        if not isinstance(descriptions, list) or not 2 <= len(descriptions) <= 4:
            raise ValueError('A responsive search ad takes 2 to 4 descriptions.')

        row, actual, current = read_ad(sh, client, group, ad)
        urls = actual.get('finalUrls') or []
        if len(urls) != 1:
            if copy_mode(value) == MODE_REPLACE:
                raise ValueError('This ad does not carry exactly one final URL, so '
                                 'the update would change where it sends people. '
                                 'Edit it in Google Ads instead.')
            raise ValueError('This ad does not carry exactly one final URL, so a new '
                             'ad beside it could send people somewhere else. Add the '
                             'new ad in Google Ads instead.')
        loaded = value.get('fingerprint')
        if not loaded or loaded != fingerprint(current.get('headlines'), current.get('descriptions'), urls):
            raise ValueError('The ad changed since it was loaded, or its original fingerprint is missing. Reload it before reviewing.')

        def clean(items, limit, pins):
            out = []
            seen = set()
            taken = set()
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError('Every row must be an object.')
                text = str((item or {}).get('text') or '').strip()
                if not text or len(text) > limit:
                    raise ValueError(f'Every entry must be 1 to {limit} '
                                     'characters. Trim the one over the limit.')
                if text.lower() in seen:
                    raise ValueError('Google refuses an ad carrying the same '
                                     f'text twice: "{text}" appears more than '
                                     'once.')
                seen.add(text.lower())
                entry = {'text': text}
                pin = (item or {}).get('pinnedField')
                if pin and pin != 'UNSPECIFIED':
                    if pin not in pins:
                        raise ValueError('That pin position is not one Google '
                                         'offers.')
                    taken.add(pin)
                    entry['pinnedField'] = pin
                out.append(entry)
            return out

        headlines_clean = clean(headlines, 30, ('HEADLINE_1', 'HEADLINE_2', 'HEADLINE_3'))
        descriptions_clean = clean(descriptions, 90, ('DESCRIPTION_1', 'DESCRIPTION_2'))
        held_headlines = current.get('headlines') or []
        held_descriptions = current.get('descriptions') or []
        seen = fingerprint(held_headlines, held_descriptions, urls)
        mode = copy_mode(value)
        if mode == MODE_REPLACE:
            plan = {'action': 'edit-ad', 'id': ad, 'adGroupId': group,
                    'finalUrls': urls,
                    'headlines': headlines_clean,
                    'descriptions': descriptions_clean}
            kept_h = {x['text'] for x in plan['headlines']}
            kept_d = {x['text'] for x in plan['descriptions']}
            pinned_after = [x['text'] for x in plan['headlines'] + plan['descriptions']
                            if x.get('pinnedField')]
            replaced = {
                'headlinesNow': len(held_headlines),
                'descriptionsNow': len(held_descriptions),
                'headlinesAfter': len(plan['headlines']),
                'descriptionsAfter': len(plan['descriptions']),
                'headlinesRemoved': [h.get('text') for h in held_headlines
                                     if h.get('text') not in kept_h],
                'descriptionsRemoved': [d.get('text') for d in held_descriptions
                                        if d.get('text') not in kept_d],
                'pinnedNow': [h.get('pinnedField') for h in
                              held_headlines + held_descriptions
                              if h.get('pinnedField')
                              and h.get('pinnedField') != 'UNSPECIFIED'],
                'pinnedAfter': pinned_after,
                'note': 'Google replaces the whole set rather than adding to it, so '
                        'anything not in this list is removed from the ad.'}
            adds = None
        else:
            # Round 1015 (O6 slice B): the default. A new paused ad in the
            # serving ad's ad group, with the serving ad's final URL and its
            # display paths when they pass the new ad's own checks. The
            # serving ad is not touched. Its id is kept on the plan as
            # servingAdId for the later comparison; the writer checks it is
            # an id and never sends it (src/write/manage.py create-ad).
            plan = {'action': 'create-ad', 'adGroupId': group, 'status': 'PAUSED',
                    'finalUrls': urls,
                    'headlines': headlines_clean,
                    'descriptions': descriptions_clean,
                    'servingAdId': ad}
            plan.update(serving_paths(current))
            replaced = None
            adds = {
                'servingAdId': ad,
                'headlines': len(plan['headlines']),
                'descriptions': len(plan['descriptions']),
                'pinned': [x['text'] for x in plan['headlines'] + plan['descriptions']
                           if x.get('pinnedField')],
                'path1': plan.get('path1', ''), 'path2': plan.get('path2', ''),
                'note': NEW_AD_NOTE}
        # Round 1037 (circles audit Dec 5, rank 10): a second new paused ad
        # for a serving ad whose earlier one is still waiting to be measured
        # beside it needs an explicit second yes (confirm_second), the way
        # round 1012 asks for confirm_conversions. The candidate record is
        # read here, never taken from the page, and a record that cannot be
        # read asks too. Nothing is compiled, validated or approved before
        # the yes. An edit in place (mode "replace") is not asked.
        second = False
        if mode == MODE_NEW:
            second = _yes(value.get('confirm_second'))
            why, waiting = ('', None) if second else second_candidate_why(sh._db(), slug, group, ad)
            if why:
                return jsonify(plan=plan, mode=mode, replaces=None, adds=None, servingAdId=ad,
                               adFingerprint=seen,
                               # Review of round 1037 (N1): nothing was compiled.
                               compile={'ok': False, 'attempted': False},
                               googleValidate={'ok': False, 'attempted': False, 'error': why},
                               needsConfirm=CONFIRM_SECOND, candidatePending=waiting)
        try:
            # Round 1044: the approval is marked as this review's, so the
            # generic manage-change route refuses to spend it.
            result = manage_actions.change(host, slug, actor, {'plan': plan, 'copy_review': True})
        except Exception as exc:
            result = {'error': host._read_error(exc)}
        token = result.get('approval')
        if token:
            # The approval is single use and pins the operation. This pins what
            # the operation was approved against, server side, so the check at
            # apply cannot be talked out of by the page.
            guard(sh._db(), slug, token).set(
                {'fingerprint': seen, 'adGroupId': group, 'adId': ad,
                 'actor': actor, 'recordedAt': _now(),
                 # Round 1015: which of the two this approval is, and the
                 # serving ad the new paused ad is compared with later.
                 'mode': mode, 'servingAdId': ad,
                 # Round 542: the draft on record as this edit is reviewed.
                 'draftRunId': draft_run(sh._db(), slug, group, ad),
                 # Round 1037: the person gave the second yes for this one.
                 'confirmedSecond': second})
        result.pop('plan', None)
        return jsonify(plan=plan, mode=mode, replaces=replaced, adds=adds,
                       servingAdId=ad, adFingerprint=seen, **result)

    @bp.post('/<slug>/optimize/copy-apply')
    def copy_apply(slug):
        """The approved ad copy (a new paused ad by default, or an edit in
        place when that was chosen), after checking the serving ad has not
        moved under it. A guard written before round 1015 has no mode and is
        an edit in place, as every one was then."""
        actor = auth(slug, True)
        token = body().get('approval')
        if not token:
            raise ValueError('An approval from the review step is required.')
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        ref = guard(sh._db(), slug, token)
        snap = ref.get()
        held = snap.to_dict() if snap.exists else {}
        # Round 84, found by testing rounds 70 to 83: this used to spend ANY
        # approval the person was holding and report it as applied to the ad.
        # The writer still checked that the approval belonged to this client
        # and this person, so nothing unapproved could go out, but an approval
        # issued by the negative keyword editor would have been sent from here
        # and reported as an ad copy change, and the stale ad check that round
        # 80 added would have been skipped in silence because no fingerprint
        # was recorded for it.
        if not snap.exists:
            raise ValueError('That approval did not come from the ad copy '
                             'review, so it is not spent here. Review the '
                             'change again.')
        if held.get('actor') != actor:
            raise ValueError('That approval belongs to someone else.')
        if not held.get('fingerprint'):
            raise ValueError('The review has no original ad fingerprint. Review the change again.')
        # Review of round 1015: what the approval will send decides the mode,
        # read from the Manage approval's own plan (create-ad or edit-ad). The
        # guard's mode is used only for a record without that plan, and the
        # two must agree when both are known.
        mode = approved_mode(sh._db(), token)
        guarded = held.get('mode') if held.get('mode') in (MODE_NEW, MODE_REPLACE) else None
        if mode and guarded and mode != guarded:
            ref.delete()
            raise ValueError('This approval does not match the review it came from, so '
                             'nothing was applied. Review the change again.')
        mode = mode or guarded or MODE_REPLACE
        if held.get('fingerprint'):
            _, actual, current = read_ad(sh, client, held['adGroupId'], held['adId'])
            now = fingerprint(current.get('headlines'),
                              current.get('descriptions'), actual.get('finalUrls'))
            if now != held['fingerprint']:
                ref.delete()
                if mode == MODE_REPLACE:
                    raise ValueError(
                        'This ad changed in Google Ads after you reviewed the '
                        'change, so what you approved would have replaced somebody '
                        'else\u2019s edit. Nothing was applied. Load the ad again '
                        'to see what it holds now.')
                # Round 1015: the new paused ad is compared with the serving
                # ad as it was reviewed, so a serving ad edited since is said.
                raise ValueError(
                    'The serving ad changed in Google Ads after you reviewed '
                    'this, so the new paused ad would be compared with a '
                    'different ad. Nothing was applied. Load the ad again and '
                    'review the new ad once more.')
        serving = held.get('servingAdId') or held.get('adId')
        # Round 1041 (Codex C1037-1): a new paused ad is sent under the one
        # send claim for this serving ad, held from the candidate check
        # through the send and the mark. A claim another send holds keeps
        # this review and asks the person to try again; the retry checks the
        # candidates again, so a second ad still needs the second yes.
        release = None
        if mode == MODE_NEW:
            try:
                release = claim_send(sh._db(), slug, held.get('adGroupId'), serving, actor)
            except Exception as exc:  # noqa: BLE001 - nothing was sent; the review is kept
                import logging
                logging.getLogger(__name__).warning('copy send claim not read for %s: %s', slug,
                                                    type(exc).__name__)
                return jsonify(error=SEND_UNCHECKED, retry=True, mode=mode, servingAdId=serving), 409
            if release is None:
                return jsonify(error=SEND_BUSY, retry=True, mode=mode, servingAdId=serving), 409
        try:
            return _apply_claimed(slug, actor, token, client, ref, held, mode, serving)
        finally:
            if release is not None:
                release()

    def _apply_claimed(slug, actor, token, client, ref, held, mode, serving):
        """copy_apply's send, run inside the send claim for a new paused ad
        (round 1041). The body is round 1037's, unchanged."""
        # Review of round 1037 (B1): two reviews prepared before either was
        # applied both passed the prepare gate, so the gate is read again
        # here, on the server, just before the send. An approval reviewed
        # with the second yes (confirmedSecond on its guard) is not asked
        # again. A reason voids this review: nothing is sent, and the person
        # reviews again (and can give the yes there).
        if mode == MODE_NEW and not held.get('confirmedSecond'):
            why, waiting = second_candidate_why(sh._db(), slug, held.get('adGroupId'), serving)
            if why:
                ref.delete()
                return jsonify(error=CANDIDATE_AT_APPLY.get(why, why), needsConfirm=CONFIRM_SECOND,
                               candidatePending=waiting,
                               mode=mode, servingAdId=serving), 409

        def account_digits():
            try:
                return ''.join(ch for ch in str((client or {}).get('gads_customer_id')
                                                or sh._account_id(client) or '') if ch.isdigit())
            except Exception:  # noqa: BLE001 - the id is then read without the account check
                return ''
        try:
            result = manage_actions.change(host, slug, actor, {'approval': token})
        except Exception as exc:
            # Review of round 1015: the ad group could not be read just before
            # the send. Nothing was sent and the approval is still good, so
            # the page keeps it and offers the same approval again.
            if str(exc) == getattr(manage_actions, 'FLOOR_NOT_READ', None):
                return jsonify(error=str(exc), retry=True), 409
            # Review of round 1037 (B2): Google did not answer and the change
            # "may still arrive" (Manage's 502 with outcome "unknown"). The
            # new paused ad may exist, so the candidate is kept with status
            # UNKNOWN before the same error goes to the person. mark_candidate
            # never raises, so the error raised is the one Manage gave.
            if mode == MODE_NEW and unknown_send(exc):
                mark_candidate(sh._db(), slug, held.get('adGroupId'), serving, actor, _now(),
                               {'status': 'UNKNOWN', 'resourceNames': []}, held.get('draftRunId'),
                               account_digits())
            raise
        ref.delete()
        # Round 542 (circles audit Oct 24, rank 29): the draft reviewed with
        # this edit learns it was applied to its ad when the answer says
        # APPLIED (Google's receipt, or a lost answer read back as applied at
        # once). A lost answer settled later by the Brain's read back is not
        # carried to the draft (review R542-N1).
        # Round 1015: only an edit in place puts the draft's copy on the
        # serving ad. A new paused ad leaves the serving ad as it was, so its
        # draft is not marked as live copy (live_copy would say otherwise).
        if mode == MODE_REPLACE and str((result or {}).get('status') or '') == 'APPLIED':
            mark_applied(sh._db(), slug, held.get('adGroupId'), held.get('adId'), actor, _now(), result,
                         held.get('draftRunId'))
        # Round 1037 (circles audit Dec 5, rank 10): a new paused ad was sent,
        # so the serving ad's candidate record keeps it until its side by
        # side measurement ends (candidates_pending), and the next draft and
        # the next review know it is waiting. Any answer that came back
        # counts (an unknown one may still have made the ad: the safe side
        # is to warn). mark_candidate never raises, so a failed write is
        # logged and this still reports what was sent.
        if mode == MODE_NEW:
            mark_candidate(sh._db(), slug, held.get('adGroupId'), serving, actor, _now(), result,
                           held.get('draftRunId'), account_digits())
        return jsonify(state='APPLIED', result=result, mode=mode, servingAdId=serving)

    return bp
